# routes/recommend.py
# 推荐系统路由：协同过滤 + 安全过滤 + 冷启动兜底 + 推荐理由
import time

from flask import (Blueprint, render_template, session, redirect, url_for,
                   request, abort, flash)
from utils.db import get_db_connection
from utils.cf import (MIN_RELEVANT, explain_candidates, similarity_label,
                      content_similarity_matrix)
from utils.prefs import (CUISINES, TASTE_TAGS, parse_csv, food_tastes,
                         taste_match, normalize_cuisines, normalize_tastes)

recommend_bp = Blueprint('recommend', __name__)

# 推荐列表规模：
#   一次最多算 REC_MAX 条（再往后推，菜品之间的差异已经很弱，排序信噪比低，
#   硬凑数量反而会推出「跟你口味没关系」的菜）；
#   页面首屏显示 REC_PAGE_SIZE 条，剩下的点「加载更多」再展开。
REC_PAGE_SIZE = 12
REC_MAX = 48

METHOD_LABELS = {
    'random': '随机推荐',
    'popular': '热门推荐',
    'user_cf': 'User-CF',
    'item_cf': 'Item-CF',
    'hybrid': '混合推荐',
}

# 偏好加分：冷启动按倍数放大口碑分；已有评分在预测分上小步加分
COLD_CUISINE_BOOST = 0.35
COLD_TASTE_BOOST = 0.12
WARM_CUISINE_BOOST = 0.25
WARM_TASTE_BOOST = 0.10

# 偏好来源的影响力度：
#   explicit 用户主动设置 —— 全额生效；
#   inferred 由评分/收藏/点赞/评论/浏览推断 —— 温启动只补半档、冷启动打六折；
#   default  全站默认画像 —— 只用于冷启动轻度排序，不干预协同过滤结果。
COLD_PREF_SCALE = {'explicit': 1.0, 'inferred': 0.6, 'default': 0.35}
WARM_PREF_SCALE = {'explicit': 1.0, 'inferred': 0.5, 'default': 0.0}

# 新菜冷启动：内容特征召回 + 少量曝光位
NEW_ITEM_MAX_RATINGS = 3      # 评分人数少于此值视为「新上架」
NEW_ITEM_SLOTS = 4            # 推荐列表最多给新菜留几个曝光位
NEW_ITEM_MIN_SIM = 0.35       # 新菜与用户喜欢菜品的最低内容相似度
DEFAULT_PROFILE_TTL = 300     # 全站默认画像缓存时间（秒）
BEHAVIOR_MIN_WEIGHT = 1.2     # 行为证据不足时不推断，避免过度解读一次浏览

_DEFAULT_PROFILE_CACHE = {'at': 0.0, 'value': {'cuisines': [], 'tastes': []}}


def _top_two(weights, order, ratio=0.35):
    """从权重字典里取前 2 个（按权重降序，并列时按词表顺序）"""
    if not weights:
        return []
    peak = max(weights.values())
    picked = [k for k, v in weights.items()
              if k in order and v >= peak * ratio]
    picked.sort(key=lambda k: (-weights[k], order.index(k)))
    return picked[:2]


def _infer_prefs_from_behavior(cursor, user_id):
    """隐式兴趣：无显式偏好时，从高分、收藏、点赞、评论、近期浏览推断口味"""
    cursor.execute("""
        SELECT f.name, COALESCE(c.name, ''), f.ingredients, f.description, SUM(t.w) AS w
        FROM (
            SELECT food_id, CASE WHEN score >= 4.5 THEN 1.3 ELSE 1.0 END AS w
              FROM ratings WHERE user_id = %s AND score >= 4
            UNION ALL
            SELECT food_id, 0.9 FROM favorites WHERE user_id = %s
            UNION ALL
            SELECT food_id, 0.7 FROM likes WHERE user_id = %s
            UNION ALL
            SELECT food_id, 0.4 FROM comments WHERE user_id = %s
            UNION ALL
            SELECT food_id, 0.15 FROM histories
              WHERE user_id = %s AND last_view_time >= DATE_SUB(NOW(), INTERVAL 90 DAY)
        ) t
        JOIN foods f ON f.id = t.food_id AND f.status = 'approved'
        LEFT JOIN categories c ON c.id = f.category_id
        GROUP BY f.id, f.name, c.name, f.ingredients, f.description
    """, (user_id,) * 5)
    cuisine_w, taste_w, total = {}, {}, 0.0
    for name, cat, ingredients, description, w in cursor.fetchall():
        w = float(w or 0)
        if w <= 0:
            continue
        total += w
        if cat:
            cuisine_w[cat] = cuisine_w.get(cat, 0.0) + w
        for tag in food_tastes(name, cat or '', ingredients or '', description or ''):
            taste_w[tag] = taste_w.get(tag, 0.0) + w
    if total < BEHAVIOR_MIN_WEIGHT:
        return {'cuisines': [], 'tastes': []}
    return {
        'cuisines': _top_two(cuisine_w, CUISINES),
        'tastes': _top_two(taste_w, TASTE_TAGS),
    }


def _default_profile():
    """全站默认画像：全站高分菜品里占比最高的菜系与口味（无行为新用户兜底）"""
    now = time.time()
    cached = _DEFAULT_PROFILE_CACHE
    if now - cached['at'] < DEFAULT_PROFILE_TTL and (
            cached['value']['cuisines'] or cached['value']['tastes']):
        return cached['value']

    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT c.name, COUNT(*) AS cnt
            FROM ratings r
            JOIN foods f ON f.id = r.food_id
            JOIN categories c ON c.id = f.category_id
            WHERE r.score >= %s AND f.status = 'approved'
            GROUP BY c.name
            ORDER BY cnt DESC, c.name
        """, (MIN_RELEVANT,))
        cuisine_names = [r[0] for r in cursor.fetchall() if r[0] in CUISINES][:2]

        cursor.execute("""
            SELECT f.name, COALESCE(c.name, ''), f.ingredients, f.description, COUNT(*) AS cnt
            FROM ratings r
            JOIN foods f ON f.id = r.food_id
            LEFT JOIN categories c ON c.id = f.category_id
            WHERE r.score >= %s AND f.status = 'approved'
            GROUP BY f.id, f.name, c.name, f.ingredients, f.description
        """, (MIN_RELEVANT,))
        taste_w = {}
        for name, cat, ingredients, description, cnt in cursor.fetchall():
            cnt = float(cnt or 0)
            for tag in food_tastes(name, cat or '', ingredients or '', description or ''):
                if tag in TASTE_TAGS:
                    taste_w[tag] = taste_w.get(tag, 0.0) + cnt
    finally:
        cursor.close()
        conn.close()

    value = {
        'cuisines': cuisine_names,
        'tastes': _top_two(taste_w, TASTE_TAGS),
    }
    cached['at'] = now
    cached['value'] = value
    return value


def get_user_prefs(user_id):
    """读取用户口味画像：显式偏好 → 行为推断 → 全站默认画像

    返回 {'cuisines', 'tastes', 'source', 'onboarded'}：
      explicit  注册或个人中心主动设置
      inferred  未设置时从高分/收藏/点赞/评论/近期浏览推断
      default   无设置也无足够行为时的全站默认画像
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT pref_cuisines, pref_tastes, pref_onboarded FROM users WHERE id = %s",
            (user_id,))
        row = cursor.fetchone()
        if not row:
            return {'cuisines': [], 'tastes': [], 'source': 'none', 'onboarded': True}
        cuisines = parse_csv(row[0])
        tastes = parse_csv(row[1])
        onboarded = bool(row[2])
        if cuisines or tastes:
            return {'cuisines': cuisines, 'tastes': tastes,
                    'source': 'explicit', 'onboarded': True}
        inferred = _infer_prefs_from_behavior(cursor, user_id)
    finally:
        cursor.close()
        conn.close()

    if inferred['cuisines'] or inferred['tastes']:
        return {'cuisines': inferred['cuisines'], 'tastes': inferred['tastes'],
                'source': 'inferred', 'onboarded': onboarded}
    default = _default_profile()
    return {'cuisines': default['cuisines'], 'tastes': default['tastes'],
            'source': 'default', 'onboarded': onboarded}


# ========== 冷启动参数 ==========
# 新用户还没有评分，只能靠"全站口碑"推荐。不能简单按评分人数排序：
# 那样 88 人打 2.8 分的菜会排在 30 人打 4.8 分的前面，等于把差评菜推给新用户。
#
# 打分公式与评估页「热门」基线（utils/cf.py: score_popular）完全一致：
#     score = (Σ 好评分 + prior × 先验均值) / (票数 + prior)
# 好评 = 4 分及以上（MIN_RELEVANT）；低分不进分子但计入分母，等于被稀释。
COLD_PRIOR = 5.0          # 先验票数：票数越少，分数越接近先验均值，防少数票冲榜
COLD_PRIOR_MEAN = 0.5     # 先验均值
COLD_MIN_AVG = 3.5        # 口碑红线：评分人数够了还低于这个分，不推给新用户
COLD_MIN_VOTES = 5        # 超过这个票数才算"口碑已形成"，红线才生效
COLD_MIN_FOR_LIST = 3     # 进热门榜至少要有 3 条评分，0 评价的新菜不占位


def _bayes_popularity(pos_sum, votes, prior=COLD_PRIOR, prior_mean=COLD_PRIOR_MEAN):
    """贝叶斯加权好评分，与评估页的热门基线同源，保证线上线下口径一致"""
    return (pos_sum + prior * prior_mean) / (votes + prior)


def get_hot_foods(limit=12, exclude_ids=None, prefs=None):
    """冷启动兜底：按「贝叶斯加权好评分」推荐，而不是单纯按评价人数

    1. 打分：好评（≥4 分）总分向先验收缩，票少的高分菜不会虚高，
       票多的差评菜也会被大量低分稀释；
    2. 门槛：评价人数 ≥5 且平均分 <3.5 的菜直接剔除，不推给新用户；
    3. 保底：达标菜不足时从剩余里补，但只补平均分 ≥3.5 的。
    """
    exclude_ids = exclude_ids or []
    conn = get_db_connection()
    cursor = conn.cursor()

    sql = """
        SELECT f.id, f.name, f.price, f.avg_rating, f.like_count, f.image_url,
               COALESCE(u.merchant_name, u.username) AS merchant_name,
               c.name AS category_name,
               COUNT(r.id) AS rating_count,
               COALESCE(SUM(CASE WHEN r.score >= %s THEN r.score ELSE 0 END), 0) AS pos_sum,
               f.ingredients, f.description
        FROM foods f
        LEFT JOIN users u ON f.merchant_id = u.id
        LEFT JOIN categories c ON f.category_id = c.id
        LEFT JOIN ratings r ON f.id = r.food_id
        WHERE f.status = 'approved'
    """
    from utils.cf import MIN_RELEVANT
    params = [MIN_RELEVANT]
    if exclude_ids:
        placeholders = ','.join(['%s'] * len(exclude_ids))
        sql += f" AND f.id NOT IN ({placeholders})"
        params.extend(exclude_ids)

    # 先按票数粗筛候选（菜品量级在千以内，前 500 足够），精确排序在 Python 里做
    sql += """
        GROUP BY f.id
        ORDER BY rating_count DESC
        LIMIT 500
    """

    cursor.execute(sql, params)
    rows = cursor.fetchall()
    cursor.close()
    conn.close()

    candidates = []
    for row in rows:
        votes = int(row[8] or 0)
        pos_sum = float(row[9] or 0)
        cold_score = round(_bayes_popularity(pos_sum, votes), 4)
        tags = food_tastes(row[1], row[7] or '', row[10] or '', row[11] or '')
        candidates.append({
            'id': row[0], 'name': row[1], 'price': float(row[2]),
            'avg_rating': float(row[3]) if row[3] else 0.0,
            'like_count': row[4], 'image_url': row[5],
            'merchant_name': row[6], 'category_name': row[7],
            'rating_count': votes,
            'cold_score': cold_score,
            'tastes': tags,
        })

    # 偏好加权：有偏好的新用户，符合菜系 / 口味的菜在口碑分上获得适度放大；
    # 没有偏好时 boost 恒为 1，排序与原来的纯口碑榜完全一致。
    pref_cuisines = (prefs or {}).get('cuisines') or []
    pref_tastes = (prefs or {}).get('tastes') or []
    scale = COLD_PREF_SCALE.get((prefs or {}).get('source', 'explicit'), 1.0)
    for c in candidates:
        c_match = bool(pref_cuisines) and c['category_name'] in pref_cuisines
        t_match = taste_match(c['tastes'], pref_tastes)
        c['pref_match'] = ([c['category_name']] if c_match else []) + t_match
        boost = 1.0
        if c_match:
            boost += COLD_CUISINE_BOOST * scale
        boost += COLD_TASTE_BOOST * scale * min(2, len(t_match))
        c['rank_score'] = c['cold_score'] * boost

    def _is_bad(c):
        """票数够多、分数却明显偏低 —— 说明是真的不受欢迎，不进榜"""
        return (c['rating_count'] >= COLD_MIN_VOTES
                and c['avg_rating'] and c['avg_rating'] < COLD_MIN_AVG)

    sort_key = lambda c: (-c['rank_score'], -c['rating_count'], c['id'])

    good = [c for c in candidates
            if c['rating_count'] >= COLD_MIN_FOR_LIST and not _is_bad(c)]
    good.sort(key=sort_key)
    picked = good[:limit]

    # 达标菜不够时，从剩余里挑平均分及格的补位（不补差评菜）
    if len(picked) < limit:
        picked_ids = {c['id'] for c in picked}
        spare = [c for c in candidates
                 if c['id'] not in picked_ids
                 and not _is_bad(c)
                 and (c['avg_rating'] or 0) >= COLD_MIN_AVG]
        spare.sort(key=sort_key)
        picked.extend(spare[:limit - len(picked)])

    return picked


def get_user_safety_info(user_id):
    """
    获取用户的过敏、忌口、黑名单信息
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        "SELECT allergy, taboo, hide_risk, hide_allergy, hide_taboo FROM users WHERE id = %s",
        (user_id,)
    )
    row = cursor.fetchone()
    allergy = row[0] if row and row[0] else ''
    taboo = row[1] if row and row[1] else ''
    # 过敏/忌口隐藏开关已拆分：hide_allergy 管首页、hide_taboo 管首页+推荐；
    # 推荐结果里的过敏原无论开关如何都强制过滤（健康安全优先）。
    hide_risk = bool(row[2]) if row else False
    hide_allergy = bool(row[3]) if row else False
    hide_taboo = bool(row[4]) if row else False

    cursor.execute(
        "SELECT food_id, merchant_id FROM blacklists WHERE user_id = %s",
        (user_id,)
    )
    blacklist_rows = cursor.fetchall()
    black_food_ids = set()
    black_merchant_ids = set()
    for food_id, merchant_id in blacklist_rows:
        if food_id:
            black_food_ids.add(food_id)
        if merchant_id:
            black_merchant_ids.add(merchant_id)

    cursor.close()
    conn.close()

    return {
        'allergy': [x.strip() for x in allergy.split(',') if x.strip()],
        'taboo': [x.strip() for x in taboo.split(',') if x.strip()],
        'black_food_ids': black_food_ids,
        'black_merchant_ids': black_merchant_ids,
        'hide_risk': hide_risk,
        'hide_allergy': hide_allergy,
        'hide_taboo': hide_taboo,
    }


def apply_safety_filter(food_ids, safety_info):
    """
    对推荐结果做安全过滤：
    1. 过敏食材 → 强制过滤（完全隐藏）
    2. 忌口食材 → 默认保留但标注；用户在个人中心开启「隐藏」后一并过滤
    3. 黑名单美食/商家 → 过滤
    """
    if not food_ids:
        return [], set()

    conn = get_db_connection()
    cursor = conn.cursor()

    placeholders = ','.join(['%s'] * len(food_ids))
    cursor.execute(f"""
        SELECT id, name, ingredients, merchant_id
        FROM foods
        WHERE id IN ({placeholders})
    """, food_ids)

    rows = cursor.fetchall()
    cursor.close()
    conn.close()

    allergy_list = safety_info['allergy']
    taboo_list = safety_info['taboo']
    black_food_ids = safety_info['black_food_ids']
    black_merchant_ids = safety_info['black_merchant_ids']
    # 忌口隐藏以新字段 hide_taboo 为准；旧调用方只传 hide_risk 时沿用旧值
    hide_taboo = safety_info.get('hide_taboo', safety_info.get('hide_risk', False))

    safe_ids = []
    taboo_tagged = set()

    for food_id, name, ingredients, merchant_id in rows:
        ingredients = ingredients or ''
        name = name or ''
        haystack = ingredients + ' ' + name

        # 黑名单过滤（美食 + 商家）
        if food_id in black_food_ids:
            continue
        if merchant_id in black_merchant_ids:
            continue

        # 过敏强制过滤
        if any(a and a in haystack for a in allergy_list):
            continue

        # 忌口：默认打标签保留，开启 hide_taboo 后直接过滤
        if any(t and t in haystack for t in taboo_list):
            if hide_taboo:
                continue
            taboo_tagged.add(food_id)

        safe_ids.append(food_id)

    return safe_ids, taboo_tagged


def get_foods_by_ids(food_ids, taboo_tagged=None):
    """
    根据ID列表查询美食详情，保持原推荐顺序
    """
    if not food_ids:
        return []

    taboo_tagged = taboo_tagged or set()
    conn = get_db_connection()
    cursor = conn.cursor()

    placeholders = ','.join(['%s'] * len(food_ids))
    cursor.execute(f"""
        SELECT f.id, f.name, f.price, f.avg_rating, f.like_count, f.image_url,
               COALESCE(u.merchant_name, u.username) AS merchant_name,
               c.name AS category_name,
               f.ingredients, f.description
        FROM foods f
        LEFT JOIN users u ON f.merchant_id = u.id
        LEFT JOIN categories c ON f.category_id = c.id
        WHERE f.id IN ({placeholders}) AND f.status = 'approved'
    """, food_ids)

    rows = cursor.fetchall()
    cursor.close()
    conn.close()

    food_map = {}
    for row in rows:
        food_map[row[0]] = {
            'id': row[0], 'name': row[1], 'price': float(row[2]),
            'avg_rating': float(row[3]) if row[3] else 0,
            'like_count': row[4], 'image_url': row[5],
            'merchant_name': row[6], 'category_name': row[7],
            'ingredients': row[8], 'taste_desc': row[9],
            'is_taboo': row[0] in taboo_tagged,
            'tastes': food_tastes(row[1], row[7] or '', row[8] or '', row[9] or ''),
        }

    return [food_map[fid] for fid in food_ids if fid in food_map]


def get_food_names(food_ids):
    """批量取菜名：推荐理由里要显示「你给『XX』打了几分」"""
    if not food_ids:
        return {}
    conn = get_db_connection()
    cursor = conn.cursor()
    placeholders = ','.join(['%s'] * len(food_ids))
    cursor.execute(f"SELECT id, name FROM foods WHERE id IN ({placeholders})",
                   list(food_ids))
    names = {row[0]: row[1] for row in cursor.fetchall()}
    cursor.close()
    conn.close()
    return names


def get_taste_profile(user_id, limit=3):
    """
    口味画像：用户评了多少道菜、其中多少道算喜欢、高分集中在哪几个分类
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT COUNT(*) AS total,
               SUM(CASE WHEN score >= 4 THEN 1 ELSE 0 END) AS liked,
               ROUND(AVG(score), 2) AS avg_score
        FROM ratings WHERE user_id = %s
    """, (user_id,))
    row = cursor.fetchone()
    total = int(row[0] or 0)
    liked = int(row[1] or 0)
    avg_score = float(row[2]) if row[2] is not None else 0.0

    cursor.execute("""
        SELECT c.name, COUNT(*) AS cnt
        FROM ratings r
        JOIN foods f ON r.food_id = f.id
        JOIN categories c ON f.category_id = c.id
        WHERE r.user_id = %s AND r.score >= 4
        GROUP BY c.name
        ORDER BY cnt DESC
        LIMIT %s
    """, (user_id, limit))
    top_categories = [{'name': r[0], 'count': int(r[1])} for r in cursor.fetchall()]

    # 最爱（唯一一道/几道 5 分菜，用于文案）
    cursor.execute("""
        SELECT f.name FROM ratings r JOIN foods f ON r.food_id = f.id
        WHERE r.user_id = %s AND r.score = 5
        ORDER BY r.updated_at DESC, r.id DESC LIMIT 1
    """, (user_id,))
    top_row = cursor.fetchone()

    cursor.close()
    conn.close()

    return {
        'total': total,
        'liked': liked,
        'avg_score': avg_score,
        'top_categories': top_categories,
        'latest_favorite': top_row[0] if top_row else None,
    }


def attach_reasons(foods, items, names):
    """
    把 explain_candidates() 的结果贴到菜品字典上，理由里的菜名补全后做成
    模板直接可渲染的中文句子；找不到菜名的理由（菜品已下架/删除）直接丢掉。
    """
    by_id = {it['food_id']: it for it in items}

    for food in foods:
        info = by_id.get(food['id'], {})
        food['pred_score'] = info.get('score')
        food['rating_count'] = info.get('rating_count', 0)

        reasons = []
        for r in info.get('reasons', []):
            ref_name = names.get(r['ref_food_id'])
            if not ref_name:
                continue
            if r['type'] == 'liked':
                text = f"你给「{ref_name}」打了 {r['ref_score']:.0f} 分"
            else:
                text = f"跟「{ref_name}」很像"
            level = similarity_label(r['sim'])
            reasons.append({
                'text': text,
                'sim': r['sim'],
                'level': level['label'],
                'short': level['short'],
                'stars': level['stars'],
                'type': r['type'],
            })

        food['reasons'] = reasons[:2]
        # 平台口碑：评分人数够多才拿出来说，避免「3 个人评 5 分」这种噪声
        if info.get('rating_count', 0) >= 5 and info.get('avg'):
            food['support'] = f"🔥 {info['rating_count']} 人平均 {info['avg']:.1f} 分"
        else:
            food['support'] = None

    return foods


def _fetch_new_dishes(limit=40):
    """取「新上架」候选：评分人数少于 NEW_ITEM_MAX_RATINGS 的已上架菜品"""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT f.id, f.name, f.price, f.avg_rating, f.like_count, f.image_url,
                   COALESCE(u.merchant_name, u.username) AS merchant_name,
                   COALESCE(c.name, '') AS category_name,
                   (SELECT COUNT(*) FROM ratings r WHERE r.food_id = f.id) AS rating_count,
                   f.ingredients, f.description
            FROM foods f
            LEFT JOIN users u ON f.merchant_id = u.id
            LEFT JOIN categories c ON f.category_id = c.id
            WHERE f.status = 'approved'
            HAVING rating_count < %s
            ORDER BY f.id DESC
            LIMIT %s
        """, (NEW_ITEM_MAX_RATINGS, limit))
        rows = cursor.fetchall()
    finally:
        cursor.close()
        conn.close()

    return [{
        'id': row[0], 'name': row[1], 'price': float(row[2]),
        'avg_rating': float(row[3]) if row[3] else 0.0,
        'like_count': row[4], 'image_url': row[5],
        'merchant_name': row[6], 'category_name': row[7],
        'rating_count': int(row[8] or 0),
        'ingredients': row[9],
        'tastes': food_tastes(row[1], row[7] or '', row[9] or '', row[10] or ''),
    } for row in rows]


def _make_new_food(d, is_taboo, match, reason):
    """把新菜整理成模板可直接渲染的卡片字段"""
    return {
        'id': d['id'], 'name': d['name'], 'price': d['price'],
        'avg_rating': d['avg_rating'], 'like_count': d['like_count'],
        'image_url': d['image_url'], 'merchant_name': d['merchant_name'],
        'category_name': d['category_name'], 'ingredients': d.get('ingredients'),
        'rating_count': d['rating_count'], 'tastes': d['tastes'],
        'is_taboo': is_taboo, 'reasons': [], 'pred_score': None,
        'pref_note': None, 'pref_match': match, 'is_new': True,
        'support': '🌱 新上架，暂无评价', 'new_reason': reason,
    }


def _new_dishes_for_cold(prefs, safety_info, limit=NEW_ITEM_SLOTS):
    """冷启动新菜召回：按偏好菜系 + 口味标签匹配新上架菜品"""
    cuisines = set((prefs or {}).get('cuisines') or [])
    tastes = (prefs or {}).get('tastes') or []
    if not cuisines and not tastes:
        return []
    dishes = _fetch_new_dishes()
    if not dishes:
        return []

    matched = []
    for d in dishes:
        c_hit = d['category_name'] in cuisines
        t_hit = taste_match(d['tastes'], tastes)
        if not c_hit and not t_hit:
            continue
        score = (1.0 if c_hit else 0.0) + 0.6 * len(t_hit)
        match = ([d['category_name']] if c_hit else []) + t_hit
        matched.append((score, d['id'], d, match))
    if not matched:
        return []
    matched.sort(key=lambda x: (-x[0], x[1]))
    matched = matched[:limit]

    safe_ids, taboo_tagged = apply_safety_filter([x[2]['id'] for x in matched], safety_info)
    safe_set = set(safe_ids)
    out = []
    for _, _, d, match in matched:
        if d['id'] not in safe_set:
            continue
        out.append(_make_new_food(
            d, d['id'] in taboo_tagged, match,
            '新上架 · 符合你的偏好：' + ' · '.join(match)))
    return out


def _new_dishes_for_warm(user_id, safety_info, limit=NEW_ITEM_SLOTS):
    """温启动新菜召回：用内容相似度把新菜和用户喜欢过的菜做匹配"""
    dishes = _fetch_new_dishes()
    if not dishes:
        return []

    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT r.food_id, f.name
            FROM ratings r JOIN foods f ON f.id = r.food_id
            WHERE r.user_id = %s AND r.score >= 4 AND f.status = 'approved'
            ORDER BY r.updated_at DESC, r.id DESC
            LIMIT 24
        """, (user_id,))
        liked = [(int(r[0]), r[1]) for r in cursor.fetchall()]
        cursor.execute("SELECT food_id FROM ratings WHERE user_id = %s", (user_id,))
        rated_ids = {int(r[0]) for r in cursor.fetchall()}
    finally:
        cursor.close()
        conn.close()

    dishes = [d for d in dishes if d['id'] not in rated_ids]
    if not dishes or not liked:
        return []

    liked_ids = [fid for fid, _ in liked]
    liked_names = {fid: name for fid, name in liked}
    ids = liked_ids + [d['id'] for d in dishes]
    sim = content_similarity_matrix(ids)
    n_l = len(liked_ids)

    picked = []
    for k, d in enumerate(dishes):
        row = sim[n_l + k]
        best_j = max(range(n_l), key=lambda j: row[j])
        best_sim = float(row[best_j])
        if best_sim < NEW_ITEM_MIN_SIM:
            continue
        reason = f"新上架 · 和你喜欢的「{liked_names[liked_ids[best_j]]}」口味接近"
        picked.append((best_sim, d['id'], d, reason))
    if not picked:
        return []
    picked.sort(key=lambda x: (-x[0], x[1]))
    picked = picked[:limit]

    safe_ids, taboo_tagged = apply_safety_filter([x[2]['id'] for x in picked], safety_info)
    safe_set = set(safe_ids)
    out = []
    for _, _, d, reason in picked:
        if d['id'] not in safe_set:
            continue
        out.append(_make_new_food(d, d['id'] in taboo_tagged, [], reason))
    return out


@recommend_bp.route('/recommend')
def recommend_page():
    """
    猜你喜欢页面
    """
    user_id = session.get('user_id')
    if not user_id:
        return redirect(url_for('auth.login_page', next=request.path))

    safety_info = get_user_safety_info(user_id)
    taste = get_taste_profile(user_id)
    prefs = get_user_prefs(user_id)

    # 带推荐理由的候选列表：在线默认用混合推荐（User-CF + Item-CF 加权融合）
    items, cf_profile = explain_candidates(user_id, top_n=REC_MAX, k_neighbors=5)

    is_cold_start = not items

    # 首次使用引导：只给「真正的冷启动用户」看——
    # 已经有评分、能算出个性化推荐的老用户（含 mock 用户与演示账号）不再被打扰
    show_onboarding = (session.get('role') == 'user'
                       and is_cold_start
                       and prefs.get('source') != 'explicit'
                       and not prefs.get('onboarded'))
    if items:
        food_ids = [it['food_id'] for it in items]
        safe_ids, taboo_tagged = apply_safety_filter(food_ids, safety_info)
        foods = get_foods_by_ids(safe_ids, taboo_tagged)

        ref_ids = {r['ref_food_id'] for it in items for r in it['reasons']}
        names = get_food_names(set(food_ids) | ref_ids)
        foods = attach_reasons(foods, items, names)
        foods = foods[:REC_MAX]
        _apply_warm_preference(foods, prefs)

        # 新上架菜品没有评分可算，用内容相似度补充召回并留出少量曝光位
        new_foods = _new_dishes_for_warm(user_id, safety_info)
        foods = foods[:REC_MAX - len(new_foods)] + new_foods
    else:
        new_foods = _new_dishes_for_cold(prefs, safety_info)
        # 多取一些再过滤：过敏/黑名单可能剔掉几条，避免过滤后只剩一小撮
        foods = get_hot_foods(limit=REC_MAX + 12, prefs=prefs)
        hot_ids = [f['id'] for f in foods]
        safe_ids, taboo_tagged = apply_safety_filter(hot_ids, safety_info)
        foods = [f for f in foods if f['id'] in safe_ids][:REC_MAX - len(new_foods)]
        for f in foods:
            f['is_taboo'] = f['id'] in taboo_tagged
            f['reasons'] = []
            f['pred_score'] = None
            f['pref_note'] = None
            if f.get('pref_match'):
                f['pref_note'] = '符合你的偏好：' + ' · '.join(f['pref_match'])
            if f.get('rating_count'):
                f['support'] = f"🔥 {f['avg_rating']:.1f} 分 · {f['rating_count']} 人评价"
            else:
                f['support'] = '🌱 新上架，暂无评价'
        foods = foods + new_foods

    return render_template(
        'recommend.html',
        foods=foods,
        is_cold_start=is_cold_start,
        taste=taste,
        prefs=prefs,
        cf_profile=cf_profile,
        page_size=REC_PAGE_SIZE,
        cuisines=CUISINES,
        taste_tags=TASTE_TAGS,
        show_onboarding=show_onboarding,
    )


def _apply_warm_preference(foods, prefs):
    """已有评分用户：在模型预测分上叠加少量偏好加分并重排，同时生成偏好理由

    加分幅度刻意小于模型分差（0.25 / 0.10），只用于把「口味对口」的菜往前挪半步，
    不会让协同过滤的结果完全被偏好覆盖。推断来源只按半档生效，默认画像不参与。
    """
    source = (prefs or {}).get('source', 'explicit')
    scale = WARM_PREF_SCALE.get(source, 1.0)
    cuisines = set(prefs.get('cuisines') or [])
    tastes = prefs.get('tastes') or []
    label = '符合你的偏好：' if source == 'explicit' else '符合你的口味：'
    for f in foods:
        f['pref_note'] = None
        f['pref_match'] = []
        if scale <= 0 or (not cuisines and not tastes):
            continue
        c_match = bool(cuisines) and f.get('category_name') in cuisines
        t_match = taste_match(f.get('tastes') or [], tastes)
        matched = ([f['category_name']] if c_match else []) + t_match
        f['pref_match'] = matched
        if not matched:
            continue
        f['pref_note'] = label + ' · '.join(matched)
        bonus = scale * ((WARM_CUISINE_BOOST if c_match else 0.0)
                         + WARM_TASTE_BOOST * min(2, len(t_match)))
        if f.get('pred_score') is not None:
            f['pred_score'] = round(min(5.0, float(f['pred_score']) + bonus), 2)
    foods.sort(key=lambda x: -(x.get('pred_score') or 0))


@recommend_bp.route('/recommend/onboarding', methods=['POST'])
def onboarding():
    """首次使用偏好引导：保存偏好，或跳过（之后用推断画像/默认画像）"""
    user_id = session.get('user_id')
    if not user_id:
        return redirect(url_for('auth.login_page', next=request.path))
    if session.get('role') != 'user':
        return redirect(url_for('recommend.recommend_page'))

    action = request.form.get('action', 'save')
    cuisines = ''
    tastes = ''
    if action != 'skip':
        cuisines = normalize_cuisines(request.form.getlist('pref_cuisines'))
        tastes = normalize_tastes(request.form.getlist('pref_tastes'))

    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        if cuisines or tastes:
            cursor.execute("""
                UPDATE users
                SET pref_cuisines = %s, pref_tastes = %s, pref_onboarded = 1
                WHERE id = %s
            """, (cuisines, tastes, user_id))
            flash('✅ 已保存口味偏好，推荐已按你的口味调整')
        else:
            cursor.execute(
                "UPDATE users SET pref_onboarded = 1 WHERE id = %s", (user_id,))
            flash('已跳过偏好设置，后续会用行为推断或默认口味画像为你推荐')
        conn.commit()
    except Exception:
        conn.rollback()
        flash('❌ 保存失败，请稍后重试')
    finally:
        cursor.close()
        conn.close()
    return redirect(url_for('recommend.recommend_page'))


@recommend_bp.route('/recommend/evaluate')
def evaluate_page():
    """
    推荐效果评估页面（管理员可访问）
    展示 4 种算法（随机 / 热门 / User-CF / Item-CF）在 Top-N 推荐下的对比，
    以及 User-CF 评分预测的 MAE / RMSE。
    """
    user_id = session.get('user_id')
    if not user_id:
        return redirect(url_for('auth.login_page', next=request.path))

    # 只有管理员能看评估报告
    if session.get('role') != 'admin':
        abort(403)

    from utils.cf import (evaluate_all, evaluate_mae_rmse, run_experiments,
                          cross_validate, stability_experiment)

    top_n = request.args.get('top_n', default=10, type=int)
    if top_n not in (5, 10, 20):
        top_n = 10

    k_list = [5, 10, 20, 40]
    report = evaluate_all(top_n=top_n, k_list=k_list)
    exp = run_experiments(test_ratio=0.2, top_n=top_n)

    # 交叉验证 + 多随机种子稳定性：固定留出法选出的最优参数，检验结论是否稳定
    cv_params = {}
    if exp.get('ok'):
        cv_params = {'k_neighbors': exp['best_k'], 'shrink': exp['best_shrink'],
                     'alpha': exp['best_alpha'], 'content_beta': exp['best_beta']}
    else:
        cv_params = {'k_neighbors': 5, 'shrink': 20.0, 'alpha': 0.2, 'content_beta': 0.0}
    cv = cross_validate(top_n=top_n, **cv_params)
    stab = stability_experiment(top_n=top_n, **cv_params)

    # 评分预测（回归）指标，用于和 Top-N 指标互相印证
    mae_rows = []
    for k in k_list:
        row = evaluate_mae_rmse(test_ratio=0.2, k_neighbors=k)
        row['k'] = k
        mae_rows.append(row)

    rows = report.get('rows', [])
    best = max(rows, key=lambda r: r['precision']) if rows else None

    # 给模板用的图表数据：按算法聚合
    chart = {'k_list': k_list, 'user_cf': {}, 'item_cf': {}, 'hybrid': {}}
    for m in ('user_cf', 'item_cf', 'hybrid'):
        for key in ('precision', 'ndcg'):
            chart[m][key] = [
                next((r[key] for r in rows if r['method'] == m and r['k'] == k), 0)
                for k in k_list
            ]
    chart['bar'] = {
        'names': [],
        'precision': [],
        'ndcg': [],
    }
    for r in rows:
        if r['method'] in ('user_cf', 'item_cf', 'hybrid') and r['k'] != k_list[0]:
            continue
        chart['bar']['names'].append(METHOD_LABELS.get(r['method'], r['method']))
        chart['bar']['precision'].append(r['precision'])
        chart['bar']['ndcg'].append(r['ndcg'])

    return render_template(
        'recommend_eval.html',
        report=report,
        rows=rows,
        best=best,
        mae_rows=mae_rows,
        chart=chart,
        exp=exp,
        cv=cv,
        stab=stab,
        top_n=top_n,
    )