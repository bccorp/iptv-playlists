#!/usr/bin/env python3
"""汇聚 6 个 IPTV 信源 -> 4 个分区 m3u（验证前草稿）"""
import json, os, re, sys, time, urllib.request, urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from geo import (CODE_REGION, COUNTRY_CN, REGION_CN, PROVINCES, CITY_PROVINCE,
                 EN_PROVINCE, KEYWORD_COUNTRY)
from cn_groups import canonical, cn_group, is_foreign, is_junk
from channel_id import check as id_check

WORK = os.path.dirname(os.path.abspath(__file__))
JSD = "https://cdn.jsdelivr.net/gh/"

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

SOURCES = {
    "iptv-org": "iptv-org/iptv@master/",
    "vbskycn": "vbskycn/iptv@master/",
    "hujingguang": "hujingguang/ChinaIPTV@main/",
    "zhi35": "zhi35/iptv@master/",
    "CCSH": "CCSH/IPTV@main/",
    "akiralereal": "akiralereal/iptv@main/",
    # 国内可播率明显高于前六个仓库的一项：它自己会做国内测速，产出的 result.m3u
    # 里带有运营商/百视通一类国内 CDN 源（实测 6 个省级卫视可直连）
    "guovin": "Guovin/iptv-api@gd/",
}


def fetch(path, retries=3, timeout=75):
    url = JSD + path
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            return urllib.request.urlopen(req, timeout=timeout).read()
        except Exception as e:
            last = e
            time.sleep(1 + i * 2)
    raise RuntimeError(f"fetch failed {path}: {last!r}")


def decode(raw):
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8", errors="replace")


def ensure_repo_tree():
    """首次运行时从 GitHub API 生成仓库文件索引（CI 环境无预置文件）。"""
    path = os.path.join(WORK, "repo_tree.json")
    if os.path.exists(path):
        return
    branches = {
        "iptv-org": ("iptv-org/iptv", "master"),
        "vbskycn": ("vbskycn/iptv", "master"),
        "hujingguang": ("hujingguang/ChinaIPTV", "main"),
        "zhi35": ("zhi35/iptv", "master"),
        "CCSH": ("CCSH/IPTV", "main"),
        "akiralereal": ("akiralereal/iptv", "main"),
    }
    out = {}
    for key, (repo, branch) in branches.items():
        url = f"https://api.github.com/repos/{repo}/git/trees/{branch}?recursive=1"
        last = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers={**HEADERS, "Accept": "application/vnd.github+json"})
                d = json.load(urllib.request.urlopen(req, timeout=180))
                out[key] = {"paths": [x["path"] for x in d.get("tree", [])
                                      if x["path"].lower().endswith((".m3u", ".m3u8", ".txt"))]}
                print(f"  tree {repo}: {len(out[key]['paths'])} files", flush=True)
                break
            except Exception as e:
                last = e
                time.sleep(2 + attempt * 3)
        else:
            raise RuntimeError(f"cannot fetch tree {repo}: {last!r}")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)


def parse_m3u(text, origin, code=None):
    out = []
    extinf = None
    extgrp = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXTGRP:"):
            extgrp = line[len("#EXTGRP:"):].strip()
        elif line.startswith("#EXTINF:"):
            info = line[len("#EXTINF:"):]
            if "," in info:
                attrs_part, name = info.rsplit(",", 1)
            else:
                attrs_part, name = info, ""
            attrs = dict(re.findall(r'([\w\-]+)="([^"]*)"', attrs_part))
            if not attrs.get("group-title") and extgrp:
                attrs["group-title"] = extgrp   # 部分清单用 #EXTGRP 代替 group-title
            extinf = {"name": name.strip(), "attrs": attrs}
        elif line and not line.startswith("#") and extinf and line.lower().startswith(("http://", "https://")):
            e = dict(extinf)
            e["url"] = line
            e["origin"] = origin
            e["code"] = code
            out.append(e)
    return out


def quality_score(s):
    t = s.lower()
    if any(k in t for k in ("4k", "2160p", "uhd", "ultra hd")):
        return 4
    if any(k in t for k in ("1080p", "fhd", "full hd", "fullhd")):
        return 3
    if any(k in t for k in ("720p", "hd")):
        return 2
    return 1


def norm_name(s):
    s = re.sub(r"\[[^\]]*\]", "", s)
    s = re.sub(r"\([^)]*\)", "", s)
    s = re.sub(r"（[^）]*）", "", s)
    s = s.replace("❌", "").replace("✅", "").replace("✔", "")
    s = re.sub(r"[\s\-_·•、,，。/\\:：|]+", "", s)
    return s.lower()


def find_country(text):
    """按台标关键词判断洲/国；英文短词按词边界匹配，避免 mbc/sbs 之类误命中。"""
    t = text.lower()
    for keys, region, country in KEYWORD_COUNTRY:
        for k in keys:
            k = k.strip()
            if not k:
                continue
            if k.isascii() and len(k) <= 4:
                hit = re.search(rf"(?<![a-z]){re.escape(k)}(?![a-z])", t)
            else:
                hit = k in t
            if hit:
                return region, country
    return None


def province_from(text):
    t = text.lower()
    # 英文字段（iptv-org）
    for en, prov in EN_PROVINCE.items():
        if en in t:
            return prov
    for zh, prov in PROVINCES.items():
        if zh in text:
            return prov
    return None


def city_from(text, province):
    hits = [(len(c), c) for c in CITY_PROVINCE if c in text and CITY_PROVINCE[c] == province]
    if not hits:
        return None
    hits.sort(reverse=True)
    return hits[0][1]


def make_group(region, code, name, group, origin):
    if region == "cn":
        # 国内统一交给 cn_groups.cn_group：央视/卫视/港澳台/省台/市台/类型频道
        g, _kind = cn_group(name, group, code)
        return g or "中国/其他"
    # 洲/国两级
    country = COUNTRY_CN.get(code)
    if not country:
        found = find_country(name + " " + group)
        country = found[1] if found else "其他"
    return f"{REGION_CN[region]}/{country}"


def classify(e):
    code = (e.get("code") or "").lower().split("_")[0]
    region = CODE_REGION.get(code)
    name = e["name"]
    group = e["attrs"].get("group-title", "")
    text = name + " " + group

    if is_junk(name):
        e["drop"] = "junk"
        return None

    if not region:
        if is_foreign(name):
            # 境外台混在国内清单里：按台标重新归属，认不出来就丢弃
            found = find_country(name)
            if not found:
                e["drop"] = "foreign"
                return None
            region = found[0]
        elif re.search(r"[\u4e00-\u9fff]", text):
            region = "cn"
        else:
            found = find_country(text)
            region = found[0] if found else None

    if not region:
        e["drop"] = "region"
        return None

    e["region"] = region
    e["group"] = make_group(region, code, name, group, e["origin"])
    e["canon"] = canonical(name)

    # 台名是上游抄来的，URL 才是物理地址：URL 自带台号/台名缩写且与台名冲突时，以 URL 为准。
    # 典型：?id=cctv14hd 被标成 CCTV-13、scwshd（四川卫视）被标成 CCTV-3。
    e["identity"] = "unknown"
    if region == "cn":
        verdict, ident, _why = id_check(e["canon"], e["url"])
        e["identity"] = verdict
        if verdict == "conflict" and ident:
            e["relabeled_from"] = e["canon"]
            e["canon"] = canonical(ident)
            e["group"] = make_group(region, code, e["canon"], group, e["origin"])

    if region == "cn" and e["group"] == "中国/其他" and is_foreign(e["canon"]):
        e["drop"] = "foreign"
        return None
    e["quality"] = quality_score(e["name"] + " " + " ".join(e["attrs"].values()) + " " + e["url"])
    # 去重键用「规范台名」：CCTV1 / CCTV-1 (720p) / CCTV1 HD 属于同一个频道
    e["key"] = (region, e["canon"])
    return e


def collect_tasks(tree):
    tasks = []

    # 1) iptv-org: 目标洲/国家的所有分国家文件
    for p in tree["iptv-org"]["paths"]:
        m = re.match(r"streams/([a-z]{2})(?:_[^/]*)?\.m3u$", p)
        if m and m.group(1) in CODE_REGION:
            tasks.append((p, "iptv-org", m.group(1)))

    # 2) 其余五个仓库
    for p in [
        "tv/iptv4.m3u", "tv/iptv6.m3u",
    ]:
        tasks.append((p, "vbskycn", None))
    for p in [
        "cnTV1_ALL.m3u8", "cnTV2_GuoNei.m3u8", "cnTV1_GuoJi.m3u8",
        "cnTV_AutoUpdate.m3u8", "Global.m3u8", "HongKong.m3u8",
        "Macao.m3u8", "TaiWan.m3u8", "Japan.m3u8", "southKorea.m3u8",
        "Singapore.m3u8", "UK.m3u8", "USA.m3u8", "Russia.m3u8",
        "otherCountry.m3u8",
    ]:
        tasks.append((p, "hujingguang", None))
    for p in ["live-china.m3u", "iptv.m3u"]:
        tasks.append((p, "zhi35", None))
    for p in ["live.m3u", "live_lite.m3u"]:
        tasks.append((p, "CCSH", None))
    for p in ["IPTV.m3u", "IPTV-overseas.m3u", "from-the-web/from-the-web.m3u"]:
        tasks.append((p, "akiralereal", None))
    # 国内测速过的聚合清单：补的就是「海外 runner 测着通、国内播不了」那块缺口
    for p in ["output/result.m3u"]:
        tasks.append((p, "guovin", None))
    return tasks


def fetch_all(tasks, workers=16):
    entries, failed = [], []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(fetch, SOURCES[src] + p): (p, src, code) for p, src, code in tasks}
        for i, fut in enumerate(as_completed(futs), 1):
            p, src, code = futs[fut]
            try:
                entries += parse_m3u(decode(fut.result()), src, code)
            except Exception as e:
                failed.append((src, p, str(e)[:100]))
            if i % 25 == 0:
                print(f"  fetched {i}/{len(tasks)}, entries={len(entries)}", flush=True)
    return entries, failed


def build_pool(entries, out_path=None):
    """分类 + 去重 + 聚合，产出 channels_raw.json（供 validate/finalize 使用）。"""
    ok, drops = [], Counter()
    for e in entries:
        if classify(e):
            ok.append(e)
        else:
            drops[e.get("drop", "unknown")] += 1
    print(f"[classify] kept={len(ok)} dropped={len(entries)-len(ok)} "
          f"reasons={dict(drops)}", flush=True)
    ident_stat = Counter(e.get("identity", "unknown") for e in ok)
    relabeled = Counter(e["relabeled_from"] for e in ok if e.get("relabeled_from"))
    print(f"[identity] {dict(ident_stat)}", flush=True)
    if relabeled:
        print(f"[identity] 台名与 URL 冲突、已按 URL 改名 {sum(relabeled.values())} 条："
              f"{dict(relabeled.most_common(8))}", flush=True)

    seen_urls = set()
    channels = defaultdict(list)
    region_count = Counter()
    for e in ok:
        u = e["url"].strip()
        if not u or u in seen_urls:
            continue
        seen_urls.add(u)
        channels[e["key"]].append(e)
        region_count[e["region"]] += 1

    print(f"[dedup] unique urls={len(seen_urls)}, channels={len(channels)}", flush=True)
    print("  by region:", dict(region_count), flush=True)

    payload = []
    for key, srcs in channels.items():
        srcs.sort(key=lambda x: (-x["quality"], x["origin"]))
        payload.append({
            "region": key[0],
            "name": srcs[0]["canon"],          # 展示名用规范名，避免 "(720p)" 堆在台名里
            "key": list(key),
            "group": srcs[0]["group"],
            "canon": srcs[0]["canon"],
            "sources": [{
                "url": s["url"], "origin": s["origin"], "quality": s["quality"],
                "name": s["name"], "attrs": s["attrs"],
                "identity": s.get("identity", "unknown"),
                **({"relabeled_from": s["relabeled_from"]} if s.get("relabeled_from") else {}),
            } for s in srcs],
        })
    payload.sort(key=lambda c: (c["region"], c["group"], c["name"]))

    path = out_path or os.path.join(WORK, "channels_raw.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print(f"[write] {os.path.basename(path)} channels={len(payload)}", flush=True)
    return payload


def main():
    ensure_repo_tree()
    tree = json.load(open(os.path.join(WORK, "repo_tree.json"), encoding="utf-8"))
    tasks = collect_tasks(tree)
    print(f"[fetch] {len(tasks)} files from {len(SOURCES)} repos", flush=True)

    entries, failed = fetch_all(tasks)
    print(f"[parse] raw entries={len(entries)}, failed files={len(failed)}", flush=True)
    for f in failed[:20]:
        print("  FAILED", f)

    build_pool(entries)


if __name__ == "__main__":
    main()
