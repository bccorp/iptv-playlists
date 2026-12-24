#!/usr/bin/env python3
"""国内频道命名与分组规则。

设计原则（这是本模块存在的理由）：
  1. 先判断「是什么台」——央视 / 卫视 / 港澳台 / 教育台 / 数字付费；
  2. 再判断「在哪」——省台 / 市台（真实的省市两级行政区划）；
  3. 最后才退到「播什么」——类型频道（体育/影视/少儿/纪录/戏曲/音乐）；
  4. 认不出来的进 `中国/其他`，绝不冒充「中央」。

旧实现把上游 group-title（电影/游戏频道/MTV/国际台/地方频道…）直接拼成
`中国/中央/<group>`，导致 CCTV、CNN、凤凰、市县级台、轮播剧集全挤在
`中国/中央/*` 下（实测 738 个频道里 90.5% 不是央视也不是卫视）。
"""

import re

from geo import PROVINCE_ORDER, HMT_KEYWORDS, resolve_cn

# ---------------------------------------------------------------- 频道规范名

TRAD_TO_SIMP = {"頻": "频", "華": "华", "劇": "剧", "視": "视", "東": "东", "衛": "卫",
                "體": "体", "國": "国", "興": "兴", "灣": "湾", "臺": "台", "廣": "广",
                "電": "电", "紀": "纪", "龍": "龙"}

QUALITY_WORDS = ("uhd", "fhd", "hd", "sd", "4k", "8k", "hevc", "h265", "h.265",
                 "超清", "高清", "标清", "蓝光", "流畅", "高清版")

# 上游常见的台名笔误 / 变体 -> 标准名
NAME_FIX = {
    "黑龙卫视": "黑龙江卫视",
    "福建海峡卫视": "海峡卫视",
    "东方卫视4K": "东方卫视",
    "东方卫视超高清": "东方卫视",
    "CCTV5PLUS": "CCTV-5+",
    "CCTV-5PLUS": "CCTV-5+",
}

CCTV_RE = re.compile(r"^CCTV[-_ ]?(\d{1,2})\s*(\+|PLUS)?", re.I)

# 31 家省级卫视 + 副省级/特色卫视（用于区分「省级卫视」与「其他卫视」）
PROV_SAT = {
    "北京卫视", "东方卫视", "天津卫视", "重庆卫视", "河北卫视", "山西卫视",
    "内蒙古卫视", "辽宁卫视", "吉林卫视", "黑龙江卫视", "江苏卫视", "浙江卫视",
    "安徽卫视", "东南卫视", "江西卫视", "山东卫视", "河南卫视", "湖北卫视",
    "湖南卫视", "广东卫视", "广西卫视", "海南卫视", "四川卫视", "贵州卫视",
    "云南卫视", "西藏卫视", "陕西卫视", "甘肃卫视", "青海卫视", "宁夏卫视",
    "新疆卫视", "深圳卫视", "兵团卫视", "延边卫视", "三沙卫视", "南方卫视",
    "大湾区卫视", "农林卫视", "康巴卫视", "安多卫视", "内蒙古蒙语卫视",
}

# 数字付费 / 主题付费频道（不属于任何省份，也不该进「中央」）
PAID_KEYWORDS = (
    "chc", "风云", "第一剧场", "怀旧剧场", "世界地理", "兵器科技", "女性时尚",
    "卫生健康", "电视指南", "老故事", "高尔夫网球", "央视文化精品", "央视台球",
    "淘电影", "天元围棋", "快乐垂钓", "茶频道", "先锋乒羽", "梨园", "睛彩",
    "劲爆体育", "魅力足球", "求索", "发现之旅", "优漫", "新动漫", "动漫秀场",
    "欢笑剧场", "都市剧场", "极速汽车", "游戏风云", "全纪实", "金色学堂",
    "法治天地", "生活时尚", "东方财经", "乐游", "央视精品", "快乐垂钓",
)

# 无地域属性的全国性专业频道：按类型归档，不再冒充「中央」
KIND_KEYWORDS = [
    ("少儿卡通", ("卡通", "少儿", "动漫", "动画", "kaku", "哈哈炫动", "金鹰卡通",
                  "嘉佳", "优漫", "炫动", "黑莓动画", "宝宝", "亲子")),
    ("体育", ("体育", "足球", "篮球", "竞技", "赛事", "高尔夫", "网球", "freesports")),
    ("影视剧", ("电影", "影院", "剧场", "影视", "电视剧", "片场", "映画", "洋片",
                "戏剧", "港剧", "韩剧", "美剧", "影院")),
    ("纪录", ("纪录", "纪实", "地理", "探索", "discovery")),
    ("戏曲", ("戏曲", "梨园", "评书", "相声", "曲艺")),
    ("音乐", ("音乐", "mtv", "dj", "演唱会", "歌曲", "车载")),
]

# 明确的境外台标：命中后交给 KEYWORD_COUNTRY 重新归属，不再默认算「中国」
FOREIGN_KEYWORDS = ("cnn", "bbc", "cna", "france 24", "dw", "nhk", "kbs", "arirang",
                    "al jazeera", "discovery", "bloomberg", "world of freesports",
                    "graham", "intravel", "amc", "hbo", "fox", "sky news", "euronews",
                    "abc", "nbc", "cbs", "abc news", "trt", "rai", "ard", "zdf")

# 上游会把「时间戳」「求关注」当成频道名塞进来
JUNK_RE = re.compile(r"^\s*(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{8,14}|\d{2}:\d{2})")
JUNK_NAMES = {"支持作者", "关注公众号", "广告", "测试", "test", "unknown"}


def strip_quality(name):
    """去掉画质/备注标记，保留台名主体。"""
    s = str(name or "")
    for k, v in TRAD_TO_SIMP.items():
        s = s.replace(k, v)
    s = re.sub(r"\[[^\]]*\]", " ", s)          # [Not 24/7] [Geo-blocked]
    s = re.sub(r"[\(（][^\)）]*[\)）]", " ", s)  # (1080p) (720p)
    s = re.sub(r"[\u274c\u2705\u2714\ufe0f]", " ", s)
    for w in QUALITY_WORDS:
        s = re.sub(rf"(?i)(?<![a-z]){re.escape(w)}(?![a-z])", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def canonical(name):
    """台名规范化：CCTV1 / CCTV-1 (720p) / 央视一套 -> CCTV-1。

    统一后同一频道的不同画质线路会合并成一个频道，互为备份；
    否则 CCTV1、CCTV-1 (720p)、CCTV1 HD 会变成三个各自只有一条线路的频道。
    """
    # 4K/8K 是独立频道，必须在 strip_quality 之前认出来：去掉 "4K" 之后
    # "CCTV-4K" 会变成 "CCTV-"，既丢了频道身份又会掉进「中国/其他」
    raw = str(name or "").upper().replace(" ", "").replace("_", "-")
    if re.match(r"^CCTV-?4K", raw):
        return "CCTV-4K"
    if re.match(r"^CCTV-?8K", raw):
        return "CCTV-8K"
    n = strip_quality(name)
    up = n.upper().replace(" ", "").replace("_", "-")
    if up in ("CCTV-4K", "CCTV4K", "CCTV8K", "CCTV-8K"):
        return "CCTV-" + up[-2:]
    m = CCTV_RE.match(up)
    if m:
        num, plus = int(m.group(1)), bool(m.group(2))
        if num == 5 and plus:
            return "CCTV-5+"
        if num == 5 and "CCTV5PLUS" in up:
            return "CCTV-5+"
        return f"CCTV-{num}"
    if "卫视" in n:
        n = re.sub(r"^[A-Za-z]+\s*", "", n)    # BRTV 北京卫视 -> 北京卫视
        n = n.replace(" ", "")
    return NAME_FIX.get(n, n)


def canonical_upper(name):
    return canonical(name).upper()


def is_junk(name):
    s = str(name or "").strip()
    if not s:
        return True
    if JUNK_RE.match(s):
        return True
    # 只有台系前缀没有编号（"CCTV-"、"CCTV"、"央视"）：无法归属任何频道，且会
    # 在排序里挤进央视区块最前面，直接丢掉
    if re.match(r"^(cctv|央视|中央电视台)[-\s]*$", s, re.I):
        return True
    return s.lower() in JUNK_NAMES


def is_foreign(name):
    low = str(name or "").lower()
    for k in FOREIGN_KEYWORDS:
        if " " in k or len(k) <= 3:
            if re.search(rf"(?<![a-z]){re.escape(k)}(?![a-z])", low):
                return True
        elif k in low:
            return True
    return False


# 连写台标（TVBPearl / CTi News），用前缀匹配补足词边界匹配的盲区
HMT_PREFIX = {
    "香港": ("tvb", "viutv", "hoy", "hks", "rthk", "nowjelli", "now tv", "phoenix", "viusix"),
    "台湾": ("mnews", "ettoday", "set inews", "ctitv", "ebc", "ftv", "ttv"),
}


def hmt_area(name, group="", code=None):
    """返回 香港 / 澳门 / 台湾 / 其他 / None。"""
    if code in ("hk", "mo", "tw"):
        return {"hk": "香港", "mo": "澳门", "tw": "台湾"}[code]
    text = f"{name} {group}".lower()
    for area, kws in HMT_KEYWORDS.items():
        for k in kws:
            if k.isascii():
                hit = re.search(rf"(?<![a-z]){re.escape(k)}(?![a-z])", text)
            else:
                hit = k in text
            if hit:
                return area
    low_name = str(name or "").lower().replace(" ", "")
    for area, prefixes in HMT_PREFIX.items():
        if any(low_name.startswith(p.replace(" ", "")) for p in prefixes):
            return area
    if "港澳台" in group:
        return "其他"
    return None


def satellite_group(canon_name):
    """卫视目录：省级卫视按行政区划顺序，其余归「其他卫视」。"""
    if canon_name in PROV_SAT:
        return "中国/卫视/省级"
    return "中国/卫视/其他"


def is_paid(name, group=""):
    hay = f"{name} {group}".lower()
    return any(k in hay for k in PAID_KEYWORDS)


def kind_of(name, group=""):
    hay = f"{name} {group}".lower()
    for kind, kws in KIND_KEYWORDS:
        if any(k in hay for k in kws):
            return kind
    return None


def satellite_sort_key(canon_name):
    """省级卫视按「北京、天津、上海…」的行政区划序排，其余排后面。"""
    if canon_name in PROV_SAT:
        prov, _ = resolve_cn(canon_name)
        idx = PROVINCE_ORDER.index(prov) if prov in PROVINCE_ORDER else 99
        return (0, idx, canon_name)
    return (1, 99, canon_name)


def cctv_sort_key(canon_name):
    """CCTV-1 … CCTV-17、CCTV-5+、CCTV-4K、CCTV-8K 按台号排，而不是字典序。"""
    if canon_name in ("CCTV-4K", "CCTV-8K"):
        return (int(canon_name[-3:-1]), 2)
    m = re.search(r"CCTV-(\d{1,2})(\+)?", canon_name)
    if not m:
        return (99, 0)
    return (int(m.group(1)), 1 if m.group(2) else 0)


# 必保频道：这些台缺了就算回归。放在这里是为了 validate/finalize/报告共用同一份名单
MUST_CCTV = [f"CCTV-{i}" for i in range(1, 18)] + ["CCTV-5+", "CCTV-4K", "CCTV-8K"]
MUST_SAT = ["北京卫视", "东方卫视", "天津卫视", "重庆卫视", "河北卫视", "山西卫视",
            "内蒙古卫视", "辽宁卫视", "吉林卫视", "黑龙江卫视", "江苏卫视", "浙江卫视",
            "安徽卫视", "东南卫视", "江西卫视", "山东卫视", "河南卫视", "湖北卫视",
            "湖南卫视", "广东卫视", "广西卫视", "海南卫视", "四川卫视", "贵州卫视",
            "云南卫视", "西藏卫视", "陕西卫视", "甘肃卫视", "青海卫视", "宁夏卫视",
            "新疆卫视", "深圳卫视", "兵团卫视"]
MUST_ALL = set(MUST_CCTV) | set(MUST_SAT)


# 一级目录顺序：先「是什么台」，再「在哪」，最后「播什么」
GROUP_ORDER = [
    "中国/央视", "中国/教育台", "中国/卫视", "中国/港澳台", "中国/省台",
    "中国/市台", "中国/数字付费", "中国/类型频道", "中国/其他",
]


def group_rank(group):
    for i, prefix in enumerate(GROUP_ORDER):
        if group == prefix or group.startswith(prefix + "/"):
            return i
    return len(GROUP_ORDER)


def channel_sort_key(group, canon_name):
    """同一目录内的排序：央视按台号、卫视按行政区划、其余按名称。"""
    rank = group_rank(group)
    if group.startswith("中国/央视"):
        return (rank, cctv_sort_key(canon_name), canon_name)
    if group.startswith("中国/卫视"):
        return (rank, satellite_sort_key(canon_name), canon_name)
    return (rank, (0, 0, ""), f"{group}|{canon_name}")


def cn_group(name, group="", code=None):
    """返回 (group 路径, 说明) —— group 为 None 表示应丢弃。

    路径层级：
      中国/央视/{综合,国际,超高清}
      中国/教育台
      中国/卫视/{省级,其他}
      中国/港澳台/{香港,澳门,台湾,其他}
      中国/省台/<省>
      中国/市台/<省>/<市>
      中国/数字付费
      中国/类型频道/{少儿卡通,体育,影视剧,纪录,戏曲,音乐}
      中国/其他
    """
    if is_junk(name):
        return None, "junk"

    can = canonical(name)

    # 1) 全国性台：央视 / CGTN / 教育台
    if can.startswith("CCTV-") and can != "CCTV-":
        if can in ("CCTV-4K", "CCTV-8K"):
            return "中国/央视/超高清", "cctv"
        return "中国/央视/综合", "cctv"
    if "CGTN" in can.upper():
        return "中国/央视/国际", "cctv"
    if can.upper().startswith("CETV"):
        return "中国/教育台", "cetv"

    # 2) 港澳台（含港澳台卫视）：不再和其他频道共用一个「其他」格
    area = hmt_area(can, group, code)
    if area:
        return f"中国/港澳台/{area}", "hmt"

    # 3) 卫视：独立成组
    if "卫视" in can:
        return satellite_group(can), "satellite"

    # 4) 数字付费 / 主题付费
    if is_paid(can, group):
        return "中国/数字付费", "paid"

    # 5) 地域：省台 / 市台（先看台名，再看上游分组）
    prov, city = resolve_cn(can)
    if not prov:
        prov, city = resolve_cn(group)
    if prov:
        if prov.startswith("中国"):
            return f"中国/{prov}", "hmt"
        # 直辖市/自治区不要把「省名」再当市名（否则会出现 内蒙古自治区/内蒙古）
        if city and not prov.startswith(city):
            return f"中国/市台/{prov}/{city}", "city"
        return f"中国/省台/{prov}", "province"

    # 6) 最后才退到「播什么」
    kind = kind_of(can, group)
    if kind:
        return f"中国/类型频道/{kind}", kind

    if is_foreign(can):
        return None, "foreign"
    if not re.search(r"[\u4e00-\u9fff]", f"{can}{group}"):
        return None, "foreign"
    return "中国/其他", "other"