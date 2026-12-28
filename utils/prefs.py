# utils/prefs.py
# 正向口味偏好：菜系（分类）+ 口味标签
#
# 背景：此前用户只能设置过敏/忌口这类「负向」约束，冷启动时没有任何依据，
# 只能按全站口碑推；现在允许用户选择偏好的菜系与口味，用于：
#   1. 注册 / 个人中心收集，写入 users.pref_cuisines / users.pref_tastes；
#   2. 冷启动用户按偏好加权热门榜；
#   3. 已有评分用户的推荐结果叠加少量偏好加分；
#   4. 离线评估里的「内容相似度」也复用这里的标签。
from catalog import CATEGORIES

# 菜系 = 现有 12 个美食分类
CUISINES = list(CATEGORIES)

# 口味标签词表（正面、易懂，最多让用户选 3 个）
TASTE_TAGS = ['清淡', '鲜香', '浓郁', '香辣', '酸甜', '甜润', '酥脆']

MAX_PICK = 3  # 菜系 / 口味各自最多选 3 个


def parse_csv(value):
    """把 '清淡,鲜香' / '清淡，鲜香' 统一解析成去重后的列表，保留词表顺序外的原顺序"""
    if not value:
        return []
    if isinstance(value, (list, tuple, set)):
        raw = [str(x).strip() for x in value]
    else:
        text = str(value).replace('，', ',').replace('、', ',').replace(' ', ',')
        raw = [x.strip() for x in text.split(',')]
    out = []
    for x in raw:
        if x and x not in out:
            out.append(x)
    return out


def normalize_cuisines(value):
    """过滤非法菜系（只接受 12 个分类名），去重并最多保留 MAX_PICK 个"""
    valid = set(CUISINES)
    out = [c for c in parse_csv(value) if c in valid][:MAX_PICK]
    return ','.join(out)


def normalize_tastes(value):
    """过滤非法口味标签，去重并最多保留 MAX_PICK 个"""
    valid = set(TASTE_TAGS)
    out = [t for t in parse_csv(value) if t in valid][:MAX_PICK]
    return ','.join(out)


def food_tastes(name, category, ingredients='', description=''):
    """根据菜名 / 分类 / 食材 / 描述推导口味标签（规则式，返回列表）

    规则分两层：先给分类一个基础口味，再用菜名关键词微调，
    基本能覆盖目录里的 74 道菜；新增菜品只要符合关键词也会自动归类。
    """
    name = name or ''
    category = category or ''
    ingredients = ingredients or ''
    description = description or ''
    text = name + ingredients + description
    tags = []

    def add(tag):
        if tag and tag not in tags:
            tags.append(tag)

    if category == '肠粉':
        add('鲜香')
        if any(k in name for k in ('斋', '鸡蛋', '罗汉斋')):
            add('清淡')
        if '牛肉' in name or '叉烧' in name:
            add('浓郁')
    elif category == '烧腊':
        add('鲜香')
        add('浓郁')
        if any(k in name for k in ('烧鹅', '烧肉', '烧腩', '烧排骨', '脆皮')):
            add('酥脆')
        if any(k in name for k in ('蜜汁', '叉烧')):
            add('甜润')
    elif category == '早茶点心':
        add('鲜香')
        if any(k in name for k in ('流沙', '蛋挞', '叉烧包', '马蹄糕')):
            add('甜润')
        if any(k in name for k in ('腐皮卷', '萝卜糕', '蛋挞')):
            add('酥脆')
        if '凤爪' in name:
            add('香辣')
    elif category == '粥品':
        add('清淡')
        if any(k in name for k in ('及第', '艇仔', '砂锅', '鱼片')):
            add('鲜香')
    elif category == '粉面':
        add('鲜香')
        if any(k in name for k in ('捞面', '牛河', '牛腩')):
            add('浓郁')
        if '云吞' in name:
            add('清淡')
    elif category == '煲仔饭':
        add('浓郁')
        add('鲜香')
        if '腊味' in name:
            add('甜润')
    elif category == '糖水甜品':
        add('甜润')
        if any(k in name for k in ('甘露', '西米露')):
            add('酸甜')
        if '姜撞奶' in name:
            add('香辣')  # 姜味辛辣
    elif category == '广府菜':
        add('鲜香')
        if any(k in name for k in ('白切鸡', '清蒸', '老火')):
            add('清淡')
        if '咕噜肉' in name:
            add('酸甜')
        if '蒜香骨' in name:
            add('酥脆')
        if '蒸排骨' in name or '霸王花' in name:
            add('浓郁')
    elif category == '潮汕菜':
        add('鲜香')
        if any(k in name for k in ('卤水', '卤鹅肝', '牛肉火锅')):
            add('浓郁')
        if any(k in name for k in ('蚝烙', '豆干')):
            add('酥脆')
        if '牛' in name:
            add('浓郁')
    elif category == '客家菜':
        add('鲜香')
        add('浓郁')
        if '盐焗' in name:
            add('酥脆')
    elif category == '海鲜':
        add('鲜香')
        if any(k in name for k in ('白灼', '清蒸')):
            add('清淡')
        if any(k in name for k in ('椒盐', '濑尿虾')):
            add('酥脆')
        if '豉椒' in name:
            add('香辣')
        if any(k in name for k in ('蒜蓉', '姜葱')):
            add('浓郁')
    elif category == '饮品':
        if '柠茶' in name:
            add('酸甜')
        if '蔗汁' in name:
            add('甜润')
        if '凉茶' in name:
            add('清淡')

    # 通用关键词兜底（新增菜品没有命中分类规则时也能归类）
    if '酸' in text and category not in ('糖水甜品', '饮品'):
        add('酸甜')
    if ('辣' in text or '椒' in name) and category not in ('早茶点心',):
        if not any(k in name for k in ('胡椒',)):
            add('香辣')
    if any(k in text for k in ('炸', '酥', '脆')) and category not in ('糖水甜品',):
        add('酥脆')
    if any(k in name for k in ('蜜汁', '糖', '甜')) and category not in ('粥品',):
        add('甜润')
    return tags[:3]


def taste_match(food_tag_list, pref_list):
    """返回命中的口味标签列表（保持偏好顺序）"""
    if not food_tag_list or not pref_list:
        return []
    fs = set(food_tag_list)
    return [t for t in pref_list if t in fs]
