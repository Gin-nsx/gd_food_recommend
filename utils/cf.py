# utils/cf.py
# 协同过滤推荐算法（User-CF / Item-CF）+ 基线模型 + 离线评估
#
# 相比初版的三点改进（也是论文实验要讲清楚的三个点）：
#   1. 相似度改为「共现项去均值后的皮尔逊相关」，而不是直接对原始评分做余弦。
#      原因：有人习惯全打 5 分、有人习惯全打 3 分，原始余弦会把「打分宽」误判为「口味像」。
#   2. 引入偏置项 b_ui = μ + b_u + b_i，先解释「用户宽严」和「菜品本身好坏」，
#      协同过滤只负责解释剩余的口味差异，预测值不再挤在同一档。
#   3. 相似度按共现数量做收缩（n / (n + λ)），避免「只共同评过 1 道菜就判定高度相似」。
import math
import random

import numpy as np

from utils.db import get_db_connection
from utils.prefs import CUISINES, TASTE_TAGS, food_tastes

# 评分 >= 4 视为「喜欢」，用于 Top-N 评估的相关性判定（学术界常用阈值）
MIN_RELEVANT = 4
# 相似度收缩系数：共同评分数越少，相似度被压得越低
SHRINK_LAMBDA = 20.0
# 偏置项 L2 正则强度
BIAS_REG = 8.0
BIAS_ITERS = 15

# 混合推荐默认参数（来自 run_experiments 的调参结果）：
#   User-CF 权重 alpha=0.2（1-alpha 为 Item-CF 权重）；收缩系数 SHRINK_LAMBDA=20；
#   内容相似度补充权重 content_beta=0（稠密数据上协同过滤已足够，内容分支仅作可选）
HYBRID_ALPHA = 0.2
CONTENT_BETA = 0.0

METHOD_NAMES = {
    'random': '随机推荐',
    'popular': '热门推荐',
    'user_cf': 'User-CF（用户协同）',
    'item_cf': 'Item-CF（物品协同）',
    'hybrid': 'Hybrid（User+Item 融合）',
    'content': 'Content（内容相似）',
}

# 内容特征矩阵缓存：{tuple(item_ids): (n_items × n_items) 相似度矩阵}
_CONTENT_SIM_CACHE = {}

# 离线评估结果缓存：{(函数, 参数...): (时间戳, 结果)}，TTL 120 秒
_EVAL_CACHE = {}
_EVAL_TTL = 120.0


def _cached(key, builder, ttl=None):
    import time
    now = time.time()
    limit = _EVAL_TTL if ttl is None else float(ttl)
    hit = _EVAL_CACHE.get(key)
    if hit and now - hit[0] < limit:
        return hit[1]
    val = builder()
    _EVAL_CACHE[key] = (now, val)
    return val


def content_similarity_matrix(item_ids):
    """菜品内容相似度矩阵：分类（菜系）+ 口味标签的余弦相似度

    稀疏场景下协同过滤没有共同评分可用，内容特征能补上「同一菜系、相近口味」
    这类先验。对角线置 0，避免自己和自己算相似。
    """
    key = tuple(int(x) for x in item_ids)
    if key in _CONTENT_SIM_CACHE:
        return _CONTENT_SIM_CACHE[key]

    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        placeholders = ','.join(['%s'] * len(key))
        cursor.execute(f"""
            SELECT f.id, f.name, COALESCE(c.name, ''), f.ingredients, f.description
            FROM foods f LEFT JOIN categories c ON f.category_id = c.id
            WHERE f.id IN ({placeholders})
        """, key)
        feat = {}
        for fid, name, cat, ingredients, desc in cursor.fetchall():
            tags = food_tastes(name, cat, ingredients, desc)
            vec = np.zeros(len(CUISINES) + len(TASTE_TAGS))
            if cat in CUISINES:
                vec[CUISINES.index(cat)] = 1.0
            for t in tags:
                if t in TASTE_TAGS:
                    vec[len(CUISINES) + TASTE_TAGS.index(t)] = 1.0
            norm = np.linalg.norm(vec)
            feat[int(fid)] = vec / norm if norm > 0 else vec
    finally:
        cursor.close()
        conn.close()

    F = np.vstack([feat.get(fid, np.zeros(len(CUISINES) + len(TASTE_TAGS))) for fid in key])
    sim = F @ F.T
    np.fill_diagonal(sim, 0.0)
    _CONTENT_SIM_CACHE[key] = sim
    return sim


# --------------------------------------------------------------------------
# 数据读取
# --------------------------------------------------------------------------

def load_ratings():
    """从数据库读取全部评分，返回 [(user_id, food_id, score), ...]"""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT user_id, food_id, score FROM ratings")
    rows = [(int(u), int(f), float(s)) for u, f, s in cursor.fetchall()]
    cursor.close()
    conn.close()
    return rows


def build_rating_matrix():
    """兼容旧接口：返回 {user_id: {food_id: score}}"""
    matrix = {}
    for user_id, food_id, score in load_ratings():
        matrix.setdefault(user_id, {})[food_id] = score
    return matrix


# --------------------------------------------------------------------------
# 数据集：用稠密矩阵存一份，200 用户 × 74 菜品完全放得下
# --------------------------------------------------------------------------

class RatingDataset:
    """
    评分矩阵容器。
        R: n_users × n_items 的评分矩阵，未评分为 0
        M: 同形状的布尔矩阵，True 表示有评分
        B: 偏置模型预测 μ + b_u + b_i
    """

    def __init__(self, user_ids, item_ids, R, M):
        self.user_ids = list(user_ids)
        self.item_ids = list(item_ids)
        self.user_index = {u: i for i, u in enumerate(self.user_ids)}
        self.item_index = {f: i for i, f in enumerate(self.item_ids)}
        self.R = R.astype(float)
        self.M = M.astype(bool)
        self.mu = float(self.R[self.M].mean()) if self.M.any() else 3.0
        self.bu = np.zeros(len(self.user_ids))
        self.bi = np.zeros(len(self.item_ids))
        self._user_sim = {}
        self._item_sim = {}
        self._fit_bias()

    # ---- 构造 ----
    @classmethod
    def from_triples(cls, triples):
        user_ids = sorted({u for u, _, _ in triples})
        item_ids = sorted({f for _, f, _ in triples})
        ui = {u: i for i, u in enumerate(user_ids)}
        fi = {f: i for i, f in enumerate(item_ids)}
        R = np.zeros((len(user_ids), len(item_ids)))
        M = np.zeros((len(user_ids), len(item_ids)), dtype=bool)
        for u, f, s in triples:
            R[ui[u], fi[f]] = s
            M[ui[u], fi[f]] = True
        return cls(user_ids, item_ids, R, M)

    def subset(self, mask):
        """按掩码取训练子集（保持用户/菜品维度不变）"""
        return RatingDataset(self.user_ids, self.item_ids,
                             np.where(mask, self.R, 0.0), mask)

    # ---- 偏置项 b_u、b_i：交替最小二乘，交替更新到收敛 ----
    def _fit_bias(self):
        n_u = self.M.sum(axis=1)
        n_i = self.M.sum(axis=0)
        for _ in range(BIAS_ITERS):
            err = (self.R - self.mu - self.bu[:, None] - self.bi[None, :]) * self.M
            self.bu = err.sum(axis=1) / (BIAS_REG + n_u)
            err = (self.R - self.mu - self.bu[:, None] - self.bi[None, :]) * self.M
            self.bi = err.sum(axis=0) / (BIAS_REG + n_i)

    @property
    def B(self):
        """偏置模型的预测矩阵 μ + b_u + b_i"""
        return self.mu + self.bu[:, None] + self.bi[None, :]

    # ---- 相似度矩阵 ----
    def _centered(self):
        """(R - 用户均值) * M：只在共同评分项上参与相关计算"""
        n_u = self.M.sum(axis=1, keepdims=True).astype(float)
        user_mean = np.divide(self.R.sum(axis=1, keepdims=True), n_u,
                              out=np.zeros_like(n_u), where=n_u > 0)
        return (self.R - user_mean) * self.M

    def user_similarity(self, shrink=None):
        """用户-用户皮尔逊相关，按共现数收缩；shrink 可按实验取值不同而分别缓存"""
        sh = SHRINK_LAMBDA if shrink is None else float(shrink)
        if sh in self._user_sim:
            return self._user_sim[sh]

        C = self._centered()
        dot = C @ C.T
        norm = np.sqrt((C ** 2).sum(axis=1))
        denom = np.outer(norm, norm)
        common = self.M.astype(float) @ self.M.astype(float).T

        sim = np.divide(dot, denom, out=np.zeros_like(dot), where=denom > 0)
        sim *= common / (common + sh)                 # 共现收缩
        np.fill_diagonal(sim, 0.0)
        self._user_sim[sh] = sim
        return sim

    def item_similarity(self, shrink=None):
        """物品-物品皮尔逊相关（列方向），按共现数收缩；shrink 可调"""
        sh = SHRINK_LAMBDA if shrink is None else float(shrink)
        if sh in self._item_sim:
            return self._item_sim[sh]

        # 物品向量的中心化：减掉该物品的平均分
        n_i = self.M.sum(axis=0, keepdims=True).astype(float)
        item_mean = np.divide(self.R.sum(axis=0, keepdims=True), n_i,
                              out=np.zeros_like(n_i), where=n_i > 0)
        C = (self.R - item_mean) * self.M

        dot = C.T @ C
        norm = np.sqrt((C ** 2).sum(axis=0))
        denom = np.outer(norm, norm)
        common = self.M.astype(float).T @ self.M.astype(float)

        sim = np.divide(dot, denom, out=np.zeros_like(dot), where=denom > 0)
        sim *= common / (common + sh)
        np.fill_diagonal(sim, 0.0)
        self._item_sim[sh] = sim
        return sim

    @staticmethod
    def _keep_top_k(sim, k):
        """只保留每行相似度最高的 k 个，其余置 0"""
        if k is None or k >= sim.shape[1]:
            return sim
        thresh = np.partition(sim, -k, axis=1)[:, -k][:, None]
        return np.where(sim >= thresh, sim, 0.0)

    # ---- 各算法的打分矩阵（返回 n_users × n_items）----
    def score_popular(self):
        """热门推荐：贝叶斯平均，避免只有 1 条 5 分就冲上第一"""
        n = self.M.sum(axis=0)
        positive = (self.R * (self.R >= MIN_RELEVANT)).sum(axis=0)
        prior = 5.0
        score = (positive + prior * 0.5) / (n + prior)
        return np.tile(score, (len(self.user_ids), 1))

    def score_random(self, rng_seed=42):
        rng = np.random.default_rng(rng_seed)
        return rng.random((len(self.user_ids), len(self.item_ids)))

    def score_user_cf(self, k_neighbors=20, shrink=None):
        """
        预测 b_ui + 加权偏差：邻居对该菜的「超出自身偏置的部分」按相似度加权
        """
        sim = self._keep_top_k(self.user_similarity(shrink), k_neighbors)
        D = (self.R - self.B) * self.M            # 残差：评分减去偏置预测
        num = sim @ D
        den = np.abs(sim) @ self.M.astype(float)
        return self.B + np.divide(num, den, out=np.zeros_like(num), where=den > 0)

    def score_item_cf(self, k_neighbors=20, shrink=None):
        """
        预测 b_ui + 该用户已评分菜品的偏差，按物品相似度加权
        """
        sim = self._keep_top_k(self.item_similarity(shrink), k_neighbors)
        D = (self.R - self.B) * self.M
        num = D @ sim
        den = self.M.astype(float) @ np.abs(sim)
        return self.B + np.divide(num, den, out=np.zeros_like(num), where=den > 0)

    def score_content(self):
        """
        基于内容的预测：用「菜系 + 口味标签」算菜品相似度，按相似度加权用户已评分菜品的残差。
        不依赖共同评分，专补稀疏场景（新菜、评分很少的菜）。
        """
        sim = content_similarity_matrix(self.item_ids)
        D = (self.R - self.B) * self.M
        num = D @ sim
        den = self.M.astype(float) @ np.abs(sim)
        return self.B + np.divide(num, den, out=np.zeros_like(num), where=den > 0)

    def score_hybrid(self, k_neighbors=20, alpha=None, shrink=None, content_beta=None):
        """
        混合推荐：alpha·User-CF + (1-alpha)·Item-CF，
        再按 content_beta 混入内容相似分支 (1-β)·CF + β·Content。
        """
        a = HYBRID_ALPHA if alpha is None else float(alpha)
        b = CONTENT_BETA if content_beta is None else float(content_beta)
        base = (a * self.score_user_cf(k_neighbors, shrink)
                + (1.0 - a) * self.score_item_cf(k_neighbors, shrink))
        if b > 0:
            base = (1.0 - b) * base + b * self.score_content()
        return base

    def score_matrix(self, method, k_neighbors=20, shrink=None, alpha=None, content_beta=None):
        if method == 'random':
            return self.score_random()
        if method == 'popular':
            return self.score_popular()
        if method == 'user_cf':
            return self.score_user_cf(k_neighbors, shrink)
        if method == 'item_cf':
            return self.score_item_cf(k_neighbors, shrink)
        if method == 'hybrid':
            return self.score_hybrid(k_neighbors, alpha, shrink, content_beta)
        if method == 'content':
            return self.score_content()
        raise ValueError(f'未知算法: {method}')


# --------------------------------------------------------------------------
# 训练/测试集划分：按用户分层留出法
# --------------------------------------------------------------------------

def split_per_user(R, M, test_ratio=0.2, seed=42, min_ratings=5):
    """
    每个用户留出 test_ratio 比例的评分作为测试集。
    好处：每个用户都有测试样本，不会出现「某个用户全在测试集里」的情况。
    """
    rng = np.random.default_rng(seed)
    train_mask = M.copy()
    test_pairs = []

    for u in range(R.shape[0]):
        idx = np.flatnonzero(M[u])
        if len(idx) < min_ratings:
            continue
        n_test = max(1, int(round(len(idx) * test_ratio)))
        chosen = rng.choice(idx, size=n_test, replace=False)
        train_mask[u, chosen] = False
        for i in chosen:
            test_pairs.append((u, int(i), float(R[u, i])))

    return train_mask, test_pairs


def split_train_test(matrix, test_ratio=0.2, seed=42):
    """兼容旧接口：全局随机留出法（返回 dict 形式）"""
    random.seed(seed)
    all_ratings = [(u, f, s) for u, fs in matrix.items() for f, s in fs.items()]
    random.shuffle(all_ratings)

    test_size = int(len(all_ratings) * test_ratio)
    test_set = all_ratings[:test_size]
    train_matrix = {}
    for user_id, food_id, score in all_ratings[test_size:]:
        train_matrix.setdefault(user_id, {})[food_id] = score
    return train_matrix, test_set


# --------------------------------------------------------------------------
# 在线推荐
# --------------------------------------------------------------------------

def recommend_by_cf(target_user_id, top_n=10, k_neighbors=5, method='user_cf'):
    """
    推荐主入口，返回 [(food_id, predicted_score), ...] 按预测分降序。
    target_user_id 不在矩阵中或评分太少时返回空列表，由调用方走热门兜底。
    """
    triples = load_ratings()
    if not triples:
        return []

    ds = RatingDataset.from_triples(triples)
    if target_user_id not in ds.user_index:
        return []

    u = ds.user_index[target_user_id]
    if ds.M[u].sum() < 2:
        return []

    scores = ds.score_matrix(method, k_neighbors)[u]
    scores = np.where(ds.M[u], -np.inf, scores)          # 已评过的不再推荐

    order = np.argsort(-scores)[:top_n]
    return [(ds.item_ids[i], round(float(np.clip(scores[i], 1.0, 5.0)), 2))
            for i in order if np.isfinite(scores[i])]


# --------------------------------------------------------------------------
# 推荐解释：告诉用户「为什么给你推这道菜」
# --------------------------------------------------------------------------
#
# 思路：排名的分数没法直接给用户看，但 Item-CF 的分数本来就是
#   b_ui + Σ(相似菜品偏差 × 相似度) / Σ|相似度|
# 也就是说「哪几道你评过分的菜把它顶上来」是可以逐项追溯的。
# 这里把每个候选菜最相似的 2 道已评分菜品拎出来，作为推荐理由；
# 同时附上平台口碑（评分人数 / 平均分）作为补充理由。

# 相似度低于这个值就不作为理由展示，避免「因为一道毫不相干的菜」这种废话
MIN_REASON_SIM = 0.05

# 展示层翻译：相似度是算法内部指标（收缩后的皮尔逊相关系数，0.3 已经算相当接近），
# 直接把 0.42 摆给用户，用户只会觉得「怎么才零点几」，所以统一换成口头描述 + 星级。
SIM_LEVELS = [
    (0.30, '口味非常接近', 5, '非常接近'),
    (0.20, '口味很接近', 4, '很接近'),
    (0.12, '口味比较接近', 3, '比较接近'),
    (0.06, '口味有点接近', 2, '有点接近'),
]
_SIM_DEFAULT = ('口味略有相似', 1, '略有相似')


def similarity_label(sim):
    """把 0~1 的相似度翻译成用户看得懂的说法

    返回 {'label': 完整说法（详情页用）, 'short': 短标签（卡片角标用）, 'stars': 1~5}
    """
    if sim is None:
        return {'label': _SIM_DEFAULT[0], 'short': _SIM_DEFAULT[2], 'stars': _SIM_DEFAULT[1]}
    for threshold, label, stars, short in SIM_LEVELS:
        if sim >= threshold:
            return {'label': label, 'short': short, 'stars': stars}
    return {'label': _SIM_DEFAULT[0], 'short': _SIM_DEFAULT[2], 'stars': _SIM_DEFAULT[1]}


def _item_stats(ds):
    """每道菜的评分人数与平均分"""
    n = ds.M.sum(axis=0).astype(float)
    avg = np.divide(ds.R.sum(axis=0), n, out=np.zeros_like(n), where=n > 0)
    return n, avg


def explain_candidates(target_user_id, top_n=20, k_neighbors=5,
                       method='hybrid', like_threshold=4.0, max_reasons=2):
    """
    带解释的推荐列表。

    返回 (items, profile)：
        items: [{
            'food_id', 'score', 'rating_count', 'avg',
            'reasons': [{'type': 'liked'|'neutral', 'ref_food_id',
                         'ref_score', 'sim'}, ...]
        }, ...]
        profile: 用户口味画像 {'rated', 'liked', 'avg', 'top_refs'}，冷启动时为空 dict

    菜名由调用方（路由）补上，算法层不依赖数据库里的菜名。
    """
    triples = load_ratings()
    if not triples:
        return [], {}

    ds = RatingDataset.from_triples(triples)
    if target_user_id not in ds.user_index:
        return [], {}

    u = ds.user_index[target_user_id]
    n_rated = int(ds.M[u].sum())
    if n_rated < 2:
        return [], {'rated': n_rated}

    scores = ds.score_matrix(method, k_neighbors)[u]
    scores = np.where(ds.M[u], -np.inf, scores)      # 已评过的不再推荐
    order = np.argsort(-scores)[:top_n]

    sim = ds.item_similarity()
    n_item, avg_item = _item_stats(ds)
    rated_idx = np.flatnonzero(ds.M[u])
    rated_scores = ds.R[u, rated_idx]

    items = []
    for i in order:
        if not np.isfinite(scores[i]):
            continue
        # 打分为 0 说明这道菜和用户评过的菜没有任何相似度支撑（典型是刚上架、
        # 还没人评分的新菜），硬推上去只会显示"预测 1 分"，不如不推。
        if scores[i] <= 0:
            continue

        # 该候选菜与本用户已评分菜品的相似度，只保留正相关；
        # 排序时优先「喜欢过的菜」（4 分以上），同类里再按相似度排
        pairs = [(float(sim[i, j]), int(rated_idx[j]), float(rated_scores[j]))
                 for j in range(len(rated_idx)) if sim[i, j] > MIN_REASON_SIM]
        pairs.sort(key=lambda x: (x[2] >= like_threshold, x[0]), reverse=True)

        reasons = [{
            'type': 'liked' if fs >= like_threshold else 'neutral',
            'ref_food_id': fid,
            'ref_score': round(fs, 1),
            'sim': round(sim_val, 2),
        } for sim_val, fid, fs in pairs[:max_reasons]]

        items.append({
            'food_id': ds.item_ids[i],
            'score': round(float(np.clip(scores[i], 1.0, 5.0)), 2),
            'rating_count': int(n_item[i]),
            'avg': round(float(avg_item[i]), 2) if n_item[i] else 0.0,
            'reasons': reasons,
        })

    profile = {
        'rated': n_rated,
        'liked': int((rated_scores >= like_threshold).sum()),
        'avg': round(float(rated_scores.mean()), 2),
        'method': method,
        'k': k_neighbors,
    }
    return items, profile


def similar_foods(food_id, top_n=4, min_sim=0.01):
    """
    相似菜品（Item-CF 视角）：和这道菜被同一批人一起打高分的菜。
    详情页「相似口味推荐」用它，返回 [{'food_id', 'sim'}, ...]
    """
    triples = load_ratings()
    if not triples:
        return []

    ds = RatingDataset.from_triples(triples)
    if food_id not in ds.item_index:
        return []

    i = ds.item_index[food_id]
    sim = ds.item_similarity()[i]
    order = np.argsort(-sim)[:top_n + 1]

    out = []
    for j in order:
        if j == i or sim[j] < min_sim:
            continue
        out.append({'food_id': ds.item_ids[j], 'sim': round(float(sim[j]), 2)})
        if len(out) >= top_n:
            break
    return out


# --------------------------------------------------------------------------
# 离线评估
# --------------------------------------------------------------------------

def _ndcg_at_n(recommended, relevant, n):
    """二值相关性的 NDCG@N"""
    dcg = 0.0
    for rank, item in enumerate(recommended[:n], start=1):
        if item in relevant:
            dcg += 1.0 / math.log2(rank + 1)
    idcg = sum(1.0 / math.log2(r + 1) for r in range(1, min(len(relevant), n) + 1))
    return dcg / idcg if idcg > 0 else 0.0


def evaluate_topn(train_ds, test_pairs, method, k_neighbors=20,
                  top_n=10, all_item_count=None,
                  shrink=None, alpha=None, content_beta=None):
    """
    Top-N 推荐效果评估。
    指标：Precision@N、Recall@N、NDCG@N、覆盖率
    对训练集中有评分、测试集中有「喜欢」样本的用户逐一出评。
    """
    scores_all = train_ds.score_matrix(method, k_neighbors, shrink=shrink,
                                       alpha=alpha, content_beta=content_beta)
    fallback = train_ds.score_popular()

    precisions, recalls, ndcgs = [], [], []
    recommended_items = set()

    # 把测试集按用户聚合
    by_user = {}
    for u, i, score in test_pairs:
        by_user.setdefault(u, []).append((i, score))

    for u, pairs in by_user.items():
        relevant = {i for i, s in pairs if s >= MIN_RELEVANT}
        if not relevant:
            continue

        row = scores_all[u]
        # 训练集里已评分的菜品不参与推荐
        row = np.where(train_ds.M[u], -np.inf, row)

        if np.all(~np.isfinite(row)):
            row = fallback[u]

        top_idx = np.argsort(-row)[:top_n]
        top_idx = [i for i in top_idx if np.isfinite(row[i])]

        hits = sum(1 for i in top_idx if i in relevant)
        precisions.append(hits / top_n)
        recalls.append(hits / len(relevant))
        ndcgs.append(_ndcg_at_n(top_idx, relevant, top_n))
        recommended_items.update(top_idx)

    total_items = all_item_count or train_ds.R.shape[1]
    results = {
        'method': method,
        'method_name': METHOD_NAMES.get(method, method),
        'k': k_neighbors,
        'top_n': top_n,
        'precision': round(float(np.mean(precisions)), 4) if precisions else 0.0,
        'recall': round(float(np.mean(recalls)), 4) if recalls else 0.0,
        'ndcg': round(float(np.mean(ndcgs)), 4) if ndcgs else 0.0,
        'coverage': round(len(recommended_items) / total_items, 4) if total_items else 0.0,
        'user_count': len(precisions),
    }
    return results


def safe_div(a, b):
    return a / b if b else 0.0


def evaluate_all(test_ratio=0.2, top_n=10, seed=42,
                 k_list=(5, 10, 20, 40),
                 methods=('random', 'popular', 'user_cf', 'item_cf', 'hybrid')):
    """
    一次性跑完全部算法 × 全部 K 值，只读一次数据库、相似度矩阵只算一次。
    评估页调用这个函数，避免逐个 K 值重复加载数据导致页面卡死。
    """
    key = ('all', test_ratio, top_n, seed, tuple(k_list), tuple(methods))
    return _cached(key, lambda: _evaluate_all_impl(test_ratio, top_n, seed, k_list, methods))


def _evaluate_all_impl(test_ratio, top_n, seed, k_list, methods):
    triples = load_ratings()
    if not triples:
        return {'rows': [], 'msg': '暂无评分数据'}

    full = RatingDataset.from_triples(triples)
    train_mask, test_pairs = split_per_user(full.R, full.M, test_ratio, seed)
    train_ds = full.subset(train_mask)

    if not test_pairs:
        return {'rows': [], 'msg': '评分数据太少，无法划分测试集'}

    rows = []
    for method in methods:
        if method in ('popular', 'random'):
            rows.append(evaluate_topn(train_ds, test_pairs, method, k_neighbors=None,
                                      top_n=top_n, all_item_count=len(full.item_ids)))
            continue
        for k in k_list:
            rows.append(evaluate_topn(train_ds, test_pairs, method, k_neighbors=k,
                                      top_n=top_n, all_item_count=len(full.item_ids)))

    return {
        'rows': rows,
        'msg': None,
        'user_total': len(full.user_ids),
        'item_total': len(full.item_ids),
        'rating_total': len(triples),
        'test_total': len(test_pairs),
        'train_total': len(triples) - len(test_pairs),
        'density': round(len(triples) / (len(full.user_ids) * len(full.item_ids)) * 100, 1),
        'k_list': list(k_list),
    }


def run_experiments(test_ratio=0.2, top_n=10, seed=42):
    """
    参数对比实验（评估页与论文「混合推荐与参数选择」章节使用）：
      1. 近邻数 K：User-CF / Item-CF / Hybrid 各自在 K∈{5,10,20,40} 上的表现；
      2. 收缩系数 λ：固定 K 与 α，λ∈{2,4,6,10,20}；
      3. 融合权重 α：固定 K 与 λ，α∈{0,0.2,0.4,0.5,0.6,0.8,1.0}（1=纯 User-CF，0=纯 Item-CF）；
      4. 内容分支权重 β：固定 K/λ/α，β∈{0,0.1,0.2,0.3}。
    每步都以上一步的最优值为起点，按 (NDCG, Precision) 字典序选优；
    全部复用同一次留出划分，保证可比。
    """
    key = ('exp', test_ratio, top_n, seed)
    return _cached(key, lambda: _run_experiments_impl(test_ratio, top_n, seed))


def _run_experiments_impl(test_ratio, top_n, seed):
    triples = load_ratings()
    empty = {'ok': False, 'msg': '评分数据不足'}
    if len(triples) < 10:
        return empty
    full = RatingDataset.from_triples(triples)
    train_mask, test_pairs = split_per_user(full.R, full.M, test_ratio, seed)
    if not test_pairs:
        return {'ok': False, 'msg': '评分数据太少，无法划分测试集'}
    train_ds = full.subset(train_mask)
    n_items = len(full.item_ids)

    def ev(method, **kw):
        return evaluate_topn(train_ds, test_pairs, method, top_n=top_n,
                             all_item_count=n_items, **kw)

    def pick(rows):
        # 以排序质量 NDCG 为主、Precision 为辅：推荐位次越靠前越重要
        return max(rows, key=lambda r: (r['ndcg'], r['precision']))

    k_list = (5, 10, 20, 40)
    shrink_list = (2.0, 4.0, 6.0, 10.0, 20.0)
    alpha_list = (0.0, 0.2, 0.4, 0.5, 0.6, 0.8, 1.0)
    content_list = (0.0, 0.1, 0.2, 0.3)

    # 1. K 对比
    k_rows = []
    for m in ('user_cf', 'item_cf', 'hybrid'):
        for k in k_list:
            r = ev(m, k_neighbors=k, alpha=HYBRID_ALPHA)
            r.update({'k': k, 'alpha': HYBRID_ALPHA, 'shrink': SHRINK_LAMBDA,
                      'content_beta': 0.0})
            k_rows.append(r)
    best_k = pick([r for r in k_rows if r['method'] == 'hybrid'])['k']
    best_user_cf = pick([r for r in k_rows if r['method'] == 'user_cf'])
    best_item_cf = pick([r for r in k_rows if r['method'] == 'item_cf'])

    # 2. 收缩系数 λ
    shrink_rows = []
    for s in shrink_list:
        r = ev('hybrid', k_neighbors=best_k, alpha=HYBRID_ALPHA, shrink=s)
        r.update({'k': best_k, 'alpha': HYBRID_ALPHA, 'shrink': s, 'content_beta': 0.0})
        shrink_rows.append(r)
    best_shrink = pick(shrink_rows)['shrink']

    # 3. 融合权重 α
    alpha_rows = []
    for a in alpha_list:
        r = ev('hybrid', k_neighbors=best_k, alpha=a, shrink=best_shrink)
        r.update({'k': best_k, 'alpha': a, 'shrink': best_shrink, 'content_beta': 0.0})
        alpha_rows.append(r)
    best_alpha = pick(alpha_rows)['alpha']

    # 4. 内容分支权重 β
    content_rows = []
    for b in content_list:
        r = ev('hybrid', k_neighbors=best_k, alpha=best_alpha, shrink=best_shrink,
               content_beta=b)
        r.update({'k': best_k, 'alpha': best_alpha, 'shrink': best_shrink,
                  'content_beta': b})
        content_rows.append(r)
    best_row = pick(content_rows)
    best_beta = best_row['content_beta']

    baseline = {
        'random': ev('random', k_neighbors=None),
        'popular': ev('popular', k_neighbors=None),
    }
    # 内容相似度单独作为一路推荐策略（稀疏场景的补充对照）
    content_only = ev('content', k_neighbors=None)

    return {
        'ok': True,
        'top_n': top_n,
        'k_list': list(k_list),
        'k_rows': k_rows,
        'shrink_list': list(shrink_list),
        'shrink_rows': shrink_rows,
        'alpha_list': list(alpha_list),
        'alpha_rows': alpha_rows,
        'content_list': list(content_list),
        'content_rows': content_rows,
        'best': best_row,
        'best_k': best_k,
        'best_shrink': best_shrink,
        'best_alpha': best_alpha,
        'best_beta': best_beta,
        'best_user_cf': best_user_cf,
        'best_item_cf': best_item_cf,
        'baseline': baseline,
        'content_only': content_only,
        'train_total': len(triples) - len(test_pairs),
        'test_total': len(test_pairs),
    }


# --------------------------------------------------------------------------
# 交叉验证与稳定性实验（论文「实验设计与结果分析」章节使用）
# --------------------------------------------------------------------------

# 交叉验证默认折数、以及参与稳定性检验的留出随机种子
CV_FOLDS = 5
STABILITY_SEEDS = (42, 7, 13, 2024, 99)
_LONG_TTL = 600.0


def _fixed_params(shrink, alpha, content_beta):
    """把 None 解析成当前默认参数，便于页面与论文表格直接展示"""
    return {
        'shrink': SHRINK_LAMBDA if shrink is None else float(shrink),
        'alpha': HYBRID_ALPHA if alpha is None else float(alpha),
        'content_beta': CONTENT_BETA if content_beta is None else float(content_beta),
    }


def _agg_metrics(fold_rows):
    """对多折 / 多种子结果按指标求均值与总体标准差"""
    keys = ('precision', 'recall', 'ndcg', 'coverage')
    out = {}
    for k in keys:
        vals = [float(r[k] or 0.0) for r in fold_rows]
        out[k] = round(float(np.mean(vals)), 4) if vals else 0.0
        out[k + '_std'] = round(float(np.std(vals)), 4) if vals else 0.0
    return out


def cross_validate(n_folds=CV_FOLDS, top_n=10, k_neighbors=5, shrink=None,
                   alpha=None, content_beta=None, seed=42,
                   methods=('random', 'popular', 'user_cf', 'item_cf', 'hybrid'),
                   min_ratings=5):
    """
    按用户分层的 K 折交叉验证：
      每个评分 >= min_ratings 的用户，其评分随机均匀分到 K 折里；
      第 f 折作测试集、其余 K-1 折作训练集，轮流出评后汇总各折的
      Precision@N / Recall@N / NDCG@N / 覆盖率（均值 ± 标准差）。

    与单次留出法相比，每个样本都恰好被预测一次，结果更稳定；
    参数取留出法选出的最优值（K=5、λ=20、α=0.2、β=0）。
    """
    key = ('cv', n_folds, top_n, k_neighbors, shrink, alpha, content_beta, seed,
           tuple(methods), min_ratings)
    return _cached(key, lambda: _cross_validate_impl(
        n_folds, top_n, k_neighbors, shrink, alpha, content_beta, seed,
        methods, min_ratings), ttl=_LONG_TTL)


def _cross_validate_impl(n_folds, top_n, k_neighbors, shrink, alpha,
                         content_beta, seed, methods, min_ratings):
    triples = load_ratings()
    if len(triples) < 10:
        return {'ok': False, 'msg': '评分数据不足'}
    full = RatingDataset.from_triples(triples)
    n_users, n_items = full.R.shape

    rng = np.random.default_rng(seed)
    fold_of = np.full((n_users, n_items), -1, dtype=int)
    for u in range(n_users):
        idx = np.flatnonzero(full.M[u])
        if len(idx) < min_ratings:
            continue
        perm = rng.permutation(idx)
        fold_of[u, perm] = np.arange(len(perm)) % n_folds

    fold_pairs = []
    for fold in range(n_folds):
        test_mask = fold_of == fold
        if not test_mask.any():
            continue
        test_pairs = [(int(u), int(i), float(full.R[u, i]))
                      for u, i in zip(*np.nonzero(test_mask))]
        train_mask = full.M & ~test_mask
        fold_pairs.append((train_mask, test_pairs))

    if not fold_pairs:
        return {'ok': False, 'msg': '评分数据太少，无法划分交叉验证折'}

    rows = []
    for method in methods:
        fold_rows = []
        for train_mask, test_pairs in fold_pairs:
            train_ds = full.subset(train_mask)
            r = evaluate_topn(train_ds, test_pairs, method, k_neighbors=k_neighbors,
                              top_n=top_n, all_item_count=n_items, shrink=shrink,
                              alpha=alpha, content_beta=content_beta)
            fold_rows.append(r)
        agg = _agg_metrics(fold_rows)
        row = {
            'method': method,
            'method_name': METHOD_NAMES.get(method, method),
            'folds': len(fold_rows),
            'fold_precision': [r['precision'] for r in fold_rows],
            'fold_ndcg': [r['ndcg'] for r in fold_rows],
        }
        row.update(agg)
        rows.append(row)

    params = _fixed_params(shrink, alpha, content_beta)
    params.update({'k': k_neighbors, 'top_n': top_n, 'folds': len(fold_pairs)})
    return {
        'ok': True,
        'folds': len(fold_pairs),
        'top_n': top_n,
        'params': params,
        'rows': rows,
        'user_total': n_users,
        'item_total': n_items,
        'rating_total': len(triples),
    }


def stability_experiment(seeds=STABILITY_SEEDS, test_ratio=0.2, top_n=10,
                         k_neighbors=5, shrink=None, alpha=None,
                         content_beta=None,
                         methods=('popular', 'user_cf', 'item_cf', 'hybrid')):
    """
    多随机种子稳定性实验：
      同一条按用户分层留出 20% 的评估流程，换用 seeds 中的多个随机种子
      重复执行，观察各指标的均值与标准差，检验参数与结论是否依赖某次巧合划分。
    """
    key = ('stab', tuple(seeds), test_ratio, top_n, k_neighbors, shrink,
           alpha, content_beta, tuple(methods))
    return _cached(key, lambda: _stability_impl(
        tuple(seeds), test_ratio, top_n, k_neighbors, shrink, alpha,
        content_beta, tuple(methods)), ttl=_LONG_TTL)


def _stability_impl(seeds, test_ratio, top_n, k_neighbors, shrink, alpha,
                    content_beta, methods):
    triples = load_ratings()
    if len(triples) < 10:
        return {'ok': False, 'msg': '评分数据不足'}
    full = RatingDataset.from_triples(triples)
    n_items = len(full.item_ids)

    per_method = {m: [] for m in methods}
    valid_seeds = []
    for sd in seeds:
        train_mask, test_pairs = split_per_user(full.R, full.M, test_ratio, sd)
        if not test_pairs:
            continue
        valid_seeds.append(sd)
        train_ds = full.subset(train_mask)
        for m in methods:
            r = evaluate_topn(train_ds, test_pairs, m, k_neighbors=k_neighbors,
                              top_n=top_n, all_item_count=n_items, shrink=shrink,
                              alpha=alpha, content_beta=content_beta)
            per_method[m].append(r)

    if not valid_seeds:
        return {'ok': False, 'msg': '评分数据太少，无法划分测试集'}

    rows = []
    for m in methods:
        got = per_method[m]
        if not got:
            continue
        agg = _agg_metrics(got)
        row = {
            'method': m,
            'method_name': METHOD_NAMES.get(m, m),
            'seed_count': len(got),
            'seed_precision': [r['precision'] for r in got],
            'seed_ndcg': [r['ndcg'] for r in got],
        }
        row.update(agg)
        rows.append(row)

    params = _fixed_params(shrink, alpha, content_beta)
    params.update({'k': k_neighbors, 'top_n': top_n, 'test_ratio': test_ratio})
    return {
        'ok': True,
        'seeds': valid_seeds,
        'seed_count': len(valid_seeds),
        'top_n': top_n,
        'params': params,
        'rows': rows,
        'rating_total': len(triples),
    }


def evaluate_mae_rmse(test_ratio=0.2, k_neighbors=5, seed=42, method='user_cf'):
    """
    评分预测准确度：MAE / RMSE（兼容旧接口，供论文的「评分回归」实验使用）
    """
    key = ('mae', test_ratio, k_neighbors, seed, method)
    return _cached(key, lambda: _evaluate_mae_impl(test_ratio, k_neighbors, seed, method))


def _evaluate_mae_impl(test_ratio, k_neighbors, seed, method):
    triples = load_ratings()
    if len(triples) < 10:
        return {'mae': None, 'rmse': None, 'count': 0,
                'test_ratio': test_ratio, 'k': k_neighbors,
                'msg': '评分数据太少，无法评估'}

    full = RatingDataset.from_triples(triples)
    train_mask, test_pairs = split_per_user(full.R, full.M, test_ratio, seed)
    train_ds = full.subset(train_mask)

    if not test_pairs:
        return {'mae': None, 'rmse': None, 'count': 0,
                'test_ratio': test_ratio, 'k': k_neighbors, 'msg': '测试集为空'}

    scores = train_ds.score_matrix(method, k_neighbors)

    errors = []
    for u, i, real in test_pairs:
        pred = scores[u, i]
        if not np.isfinite(pred):
            continue
        errors.append(float(np.clip(pred, 1.0, 5.0)) - real)

    if not errors:
        return {'mae': None, 'rmse': None, 'count': 0,
                'test_ratio': test_ratio, 'k': k_neighbors, 'msg': '无有效预测'}

    err = np.array(errors)
    return {
        'mae': round(float(np.abs(err).mean()), 4),
        'rmse': round(float(np.sqrt((err ** 2).mean())), 4),
        'count': len(errors),
        'test_ratio': test_ratio,
        'k': k_neighbors,
        'method': method,
    }
