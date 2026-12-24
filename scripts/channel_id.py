#!/usr/bin/env python3
"""频道身份识别：用 URL 自身的线索反推「这路流应该是哪个台」，与清单台名比对。

为什么需要它
------------
台名来自上游清单，而上游经常把 URL 配错：同一台的多路流里混进别的台、把省级卫视的流
挂到央视名下、把点播/短视频地址当成直播台。只看台名永远发现不了，因为这些清单本身
是「名字对名字抄」的，抄错会一起错。

但很多 URL 自己带身份：
  http://x/live2/cctvxw.m3u8?bt=2&id=cctv14hd   -> id 参数说明这是 CCTV-14
  http://x/live/scwshd.m3u8                       -> scws = 四川卫视
  http://x/live/cctv5p.m3u8                       -> CCTV-5+
所以可以拿 URL 反推的身份去校验台名，冲突时以 URL 为准（URL 是物理地址，台名是抄来的）。

识别顺序（先可信后模糊）
  1. 查询参数 id / channel / ch / name / code —— 面板普遍用 ?id=cctv5hd 指定频道
  2. 路径最后一段的文件名主干 —— /live/cctv5hd.m3u8
  3. 路径中的目录名 —— 跳过 live/hls/tsfile 这类通用词和纯数字段
"""
import re
from urllib.parse import parse_qsl, urlsplit

# 面板里常见但本身不含频道信息的路径段，识别时要跳过
GENERIC_SEGMENTS = {
    "live", "live2", "live1", "hls", "tv", "ch", "channel", "channels", "newlive",
    "play", "stream", "streaming", "iptv", "index", "vod", "gslb", "dsdqca",
    "dsdqpub", "3m1080p", "720p", "1080p", "4k", "8k", "tsfile", "hlsv3",
    "hlsv3-fta", "disk1", "newlive2", "m3u8", "api", "php", "catvod", "tvb",
}
ID_PARAMS = ("id", "channel", "ch", "name", "code", "tvid", "channelid")

# 省台拼音缩写 -> 卫视。只收无歧义的；sx/hn/hb 这类（山西/陕西、河南/湖南、河北/湖北）
# 一律不入表，宁可漏判也不要把台改错。
SAT_ABBR = {
    "bjws": "北京卫视", "dfws": "东方卫视", "shws": "东方卫视", "tjws": "天津卫视",
    "cqws": "重庆卫视", "hebws": "河北卫视", "nmgws": "内蒙古卫视", "lnws": "辽宁卫视",
    "jlws": "吉林卫视", "hljws": "黑龙江卫视", "jsws": "江苏卫视", "zjws": "浙江卫视",
    "ahws": "安徽卫视", "fjws": "东南卫视", "dnws": "东南卫视", "jxws": "江西卫视",
    "sdws": "山东卫视", "gxws": "广西卫视", "hainws": "海南卫视", "scws": "四川卫视",
    "gzws": "贵州卫视", "ynws": "云南卫视", "xzws": "西藏卫视", "gsws": "甘肃卫视",
    "qhws": "青海卫视", "nxws": "宁夏卫视", "xjws": "新疆卫视", "szws": "深圳卫视",
    "btws": "兵团卫视",
    # 刻意不放 sxws / hnws / hbws：它们同时对应两三个省（山西/陕西、河南/湖南、河北/湖北），
    # 猜错会把线路挂到别的台，宁可判为「无法自证」
}

CCTV_TOKEN = re.compile(r"^cctv[-_]?(\d{1,2})(p|plus|hd|sd|fhd|uhd)?$", re.I)
CCTV_ULTRA = re.compile(r"^cctv[-_]?(\d{1,2})(4k|8k)$", re.I)


def cctv_sig(text, strict_variant=False):
    """把 'CCTV-5' / 'CCTV5+' / 'cctv5体育赛事' / 'CCTV-16 4K' 归一成签名 (号, 变体)。

    strict_variant=True 时把独立的 CCTV-4K / CCTV-8K 频道与 CCTV-4 / CCTV-8 区分开，
    供 EPG 映射校验使用；URL 台名比对（check）默认保持宽松，避免面板省略 4K/8K 后缀时误判冲突。
    """
    t = str(text or "").lower().replace(" ", "").replace("_", "-")
    m = re.search(r"cctv-?(\d{1,2})", t)
    if not m:
        return None
    n = int(m.group(1))
    if strict_variant:
        # 只认独立的 CCTV-4K / CCTV-8K 频道；cctv4kr（CCTV4.kr）这类后面还跟字母的不是 4K 变体
        ultra = re.match(r"^cctv-?(4k|8k)(?![a-z0-9])", t)
        if ultra:
            return ("cctv", int(ultra.group(1)[0]), ultra.group(1))
    tail = t[m.end():m.end() + 6]
    if n == 5 and ("+" in tail or tail.startswith("plus") or "体育赛事" in t):
        return ("cctv", 5, "plus")
    if tail.startswith("4k"):
        return ("cctv", n, "4k")
    if tail.startswith("8k"):
        return ("cctv", n, "8k")
    return ("cctv", n, "")


def token_identity(token):
    """单个 token -> 频道名（'CCTV-6' / '四川卫视' / None）。"""
    t = str(token or "").strip().lower()
    if not t:
        return None
    if t in SAT_ABBR:
        return SAT_ABBR[t]
    # 缩写后面常跟画质后缀：scwshd / nxws4k / dfwsfhd
    bare = re.sub(r"(hd|sd|fhd|uhd|4k)$", "", t)
    if bare and bare in SAT_ABBR:
        return SAT_ABBR[bare]
    # cctv4k / cctv8k 是独立频道；cctv164k / cctv84k 是某台的 4K 版，身份仍算该台
    if t in ("cctv4k", "cctv4khd", "cctv4kuhd"):
        return "CCTV-4K"
    if t in ("cctv8k", "cctv8khd", "cctv8kuhd"):
        return "CCTV-8K"
    if t == "cctvxw":            # 央视新闻；面板里也可能只是路径模板，故放在最后判断
        return "CCTV-13"
    m = CCTV_ULTRA.match(t)
    if m:
        return f"CCTV-{int(m.group(1))}"
    m = CCTV_TOKEN.match(t)
    if not m:
        return None
    n = int(m.group(1))
    suffix = (m.group(2) or "").lower()
    if suffix in ("p", "plus"):
        return "CCTV-5+" if n == 5 else None
    if not 1 <= n <= 17:
        return None
    return f"CCTV-{n}"


def url_identity(url):
    """返回 (频道名|None, 依据) —— 只认能自证的线索。"""
    try:
        p = urlsplit(url)
    except Exception:
        return None, ""
    for key, val in parse_qsl(p.query):
        if key.lower() in ID_PARAMS:
            hit = token_identity(val)
            if hit:
                return hit, f"query:{key}={val}"
    segs = [s for s in p.path.split("/") if s]
    if not segs:
        return None, ""
    stem = re.sub(r"\.(m3u8|m3u|ts|mp4|flv)$", "", segs[-1], flags=re.I)
    hit = token_identity(stem)
    if hit:
        return hit, f"path:{stem}"
    for seg in reversed(segs[:-1]):
        low = seg.lower()
        if low in GENERIC_SEGMENTS or seg.isdigit():
            continue
        hit = token_identity(seg)
        if hit:
            return hit, f"dir:{seg}"
    return None, ""


def check(name, url):
    """台名与 URL 是否指向同一个台。

    返回 (verdict, identity, why)：
      agree    名、址一致
      conflict 名、址冲突（应以 URL 为准）
      unknown  无法自证（大多数 URL 是这个情况，属正常）
    """
    ident, why = url_identity(url)
    if not ident:
        return "unknown", None, why
    a, b = cctv_sig(name), cctv_sig(ident)
    if a and b:
        # CCTV-5 与 CCTV-5+、CCTV-8 与 CCTV-8K 是不同台，但 URL 里少写 +/8K 的情况很常见，
        # 只有「台号不同」才算硬冲突
        if a[1] != b[1]:
            return "conflict", ident, why
        if a[2] != b[2] and a[2] and b[2]:
            return "conflict", ident, why
        return "agree", ident, why
    if a and not b:
        return "conflict", ident, why          # 名字是央视，URL 指向卫视
    if b and not a:
        return "conflict", ident, why
    if str(name).strip() != str(ident).strip():
        return "conflict", ident, why
    return "agree", ident, why