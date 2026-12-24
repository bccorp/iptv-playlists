#!/usr/bin/env python3
"""按验证结果生成最终 m3u：线路分三档（实测/近期验证/未验证）、按时延排序、嵌入 EPG。

相对旧版的改动：
  1. `validated_urls.json.gz` 从「硬门禁」降级为「优先级信号」——
     不在白名单的线路不再直接丢弃，而是排到同频道最后并标注「未验证」；
  2. 白名单带 TTL（WHITELIST_TTL_DAYS，默认 7 天），过期条目降级为未验证，
     避免继续无条件信任一个月前的快照；
  3. 额外产出 cn.verified.m3u（只含实测/近期验证线路），供需要严格语义的用户；
  4. 统计里输出必保频道覆盖率，缺台不再靠人肉发现。
"""
import json, os, gzip, datetime, collections, re, sys
from urllib.parse import urlsplit

WORK = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(WORK)
sys.path.insert(0, WORK)
from cn_groups import channel_sort_key, canonical, MUST_CCTV, MUST_SAT  # noqa: E402
from channel_id import cctv_sig  # noqa: E402
OUT = {
    "cn": os.path.join(ROOT, "cn.m3u"),
    "cn_verified": os.path.join(ROOT, "cn.verified.m3u"),
    "asia": os.path.join(ROOT, "asia.m3u"),
    "eu": os.path.join(ROOT, "eu.m3u"),
    "us": os.path.join(ROOT, "us.m3u"),
}
EPG_BASE = "https://epgshare01.online/epgshare01/"
EPG = {
    "cn": ("https://gitee.com/taksssss/tv/raw/main/epg/112114.xml.gz,"
           "https://gitee.com/taksssss/tv/raw/main/epg/epgpw_cn.xml.gz,"
           "https://gitee.com/taksssss/tv/raw/main/epg/epgpw_hk.xml.gz,"
           "https://gitee.com/taksssss/tv/raw/main/epg/epgpw_tw.xml.gz,"
           "https://cdn.jsdelivr.net/gh/CCSH/IPTV@main/e.xml.gz," + EPG_BASE + "epg_ripper_HK1.xml.gz"),
    "asia": ",".join(EPG_BASE + f"epg_ripper_{x}.xml.gz" for x in
                     ["JP1", "KR1", "HK1", "SG1", "IN1", "TR1", "TH1", "ID1", "PH1", "VN1", "MY1"]),
    "eu": ",".join(EPG_BASE + f"epg_ripper_{x}.xml.gz" for x in
                   ["UK1", "DE1", "FR1", "ES1", "IT1", "NL1", "PL1", "SE1", "NO1", "FI1", "DK1", "BE2", "CZ1", "GR1", "CH1", "AT1"]),
    "us": ",".join(EPG_BASE + f"epg_ripper_{x}.xml.gz" for x in
                   ["US2", "US_SPORTS1", "CA2", "MX1"]),
}
TITLE = {"cn": "中国电视直播", "asia": "亚洲电视直播", "eu": "欧洲电视直播", "us": "北美电视直播"}
QLABEL = {4: "4K", 3: "1080p/FHD", 2: "HD", 1: "SD"}

# 线路状态 -> 排序权重（0 优先）
STATE_ORDER = {"verified": 0, "recent": 1, "stale": 2, "unverified": 3}
STATE_LABEL = {"verified": "实测可用", "recent": "近期验证",
               "stale": "历史可用(白名单已过期)", "unverified": "未验证"}

KEEP_UNVERIFIED = os.environ.get("KEEP_UNVERIFIED", "1") == "1"
MAX_UNVERIFIED = int(os.environ.get("MAX_UNVERIFIED", "3"))
WL_TTL_DAYS = int(os.environ.get("WHITELIST_TTL_DAYS", "7"))

# EPG id 映射：把 m3u 的 tvg-id 改写为 EPG 的 channel id，提升播放器自动匹配率
COUNTRY_SUFFIX = (r"(us2|us|uk|ca2|ca|mx1|mx|de|fr|es|it|nl|pl|se|no|fi|dk|cz|gr|ch|at|"
                  r"hk|tw|cn|jp|kr|sg|in|tr|th|id|vn|my|au|br|ru|ua)$")
QUALITY_TOKEN = r"(hd|sd|fhd|uhd|4k|hevc)"
KEEP_CHARS = r"[^a-z0-9\u4e00-\u9fff]+"

EPG_MAP = {}
try:
    _map_path = os.path.join(WORK, "epg_id_map.json")
    if os.path.exists(_map_path):
        EPG_MAP = json.load(open(_map_path, encoding="utf-8"))
except Exception as e:
    print(f"[final] cannot load epg_id_map.json: {e!r}")

# 按 EPG display-name 反查 channel id（112114 中文 id + epg.pw 数字 id）
EPG_NAME_MAP = {}
try:
    _name_map_path = os.path.join(WORK, "epg_name_map.json")
    if os.path.exists(_name_map_path):
        EPG_NAME_MAP = json.load(open(_name_map_path, encoding="utf-8"))
except Exception as e:
    print(f"[final] cannot load epg_name_map.json: {e!r}")

TRAD_TO_SIMP = {"頻": "频", "華": "华", "劇": "剧", "視": "视", "東": "东", "衛": "卫",
                "體": "体", "國": "国", "興": "兴", "灣": "湾", "臺": "台"}

# 必保频道名单在 cn_groups 里维护（validate 也要用同一份）


def esc(s):
    return str(s or "").replace('"', "'").replace("\n", " ")


def norm_epg_name(s):
    """名称归一化：小写、去台标后缀、保留中英文数字、繁体转简体、CCTV5+ 保留加号语义。"""
    s = str(s or "").strip().lower()
    s = re.sub(r"@[a-z0-9_.\-]+$", "", s)
    s = s.replace("+", "plus")
    s = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", s)
    s = re.sub(r"(hd|sd|fhd|uhd|4k)$", "", s)
    for k, v in TRAD_TO_SIMP.items():
        s = s.replace(k, v)
    return s


def lookup_epg_name(region, candidates):
    """按频道显示名反查 EPG channel id（用于 tvg-id 别名表未命中的长尾频道）。"""
    table = EPG_NAME_MAP.get(region)
    if not table:
        return None
    for raw in candidates:
        k = norm_epg_name(raw)
        if k and k in table:
            hit = table[k]
            if not sig_matches(raw, hit):
                continue
            return hit
    return None


def sig_matches(name, epg_id):
    """EPG id 必须和频道是同一个台：CCTV-5 不能挂 CCTV-5+ 的 id（历史 bug 就这么来的）。"""
    a, b = cctv_sig(name, strict_variant=True), cctv_sig(epg_id, strict_variant=True)
    if a and b:
        return a == b
    return True


def lookup_epg_id(region, candidates):
    """按候选名(tvg-id/频道名)查 EPG channel id，命中返回 id，否则 None。"""
    table = EPG_MAP.get(region)
    if not table:
        return None
    for raw in candidates:
        if not raw:
            continue
        s = str(raw).strip().lower()
        s = re.sub(r"@[a-z0-9_.\-]+$", "", s)
        base = re.sub(KEEP_CHARS, "", s)
        keys = [base, re.sub(QUALITY_TOKEN, "", base)]
        c = re.sub(KEEP_CHARS, "", re.sub(COUNTRY_SUFFIX, "", s))
        keys += [c, re.sub(QUALITY_TOKEN, "", c)]
        for k in keys:
            if k and k in table:
                hit = table[k]
                if not sig_matches(raw, hit):
                    continue      # 映射表把别的台塞过来了，宁可不给 id
                return hit
    return None


def load_validation():
    best = {}
    for mode in ("proxy", "direct"):
        path = os.path.join(WORK, f"validation_results_{mode}.jsonl")
        if not os.path.exists(path):
            continue
        for line in open(path, encoding="utf-8"):
            try:
                d = json.loads(line)
            except Exception:
                continue
            if not d.get("ok"):
                continue
            u = d["url"]
            lat = int(d.get("latency") or 0)
            if u not in best or lat < best[u]:
                best[u] = lat
    return best


def load_whitelist():
    """返回 (url 集合, 生成时间 datetime|None, 本轮实测区域 set|None)。生成时间存放在同名 .meta.json 里。"""
    path = os.environ.get("VALID_URLS_FILE")
    if not path or not os.path.exists(path):
        return None, None, None
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as f:
            urls = set(json.load(f))
    else:
        urls = set(json.load(open(path, encoding="utf-8")))

    built_at = None
    regions = None
    meta_path = re.sub(r"\.json(\.gz)?$", ".meta.json", path)
    if os.path.exists(meta_path):
        try:
            meta = json.load(open(meta_path, encoding="utf-8"))
            built_at = datetime.datetime.fromisoformat(meta["built_at"])
            if meta.get("validated_regions") is not None:
                regions = set(meta["validated_regions"])
        except Exception:
            built_at = None
    return urls, built_at, regions


def whitelist_is_fresh(built_at, regions=None, region=None):
    """白名单 TTL 按区域判断：baseline 只实测 cn，不能顺带把 asia/eu/us 的旧条目刷成「近期验证」。"""
    if built_at is None:
        return False
    if regions is not None and region is not None and region not in regions:
        return False
    age = datetime.datetime.now() - built_at
    return age.days <= WL_TTL_DAYS


def load_skipped_regions():
    if os.environ.get("SKIP_VALIDATION") == "1":
        return {"cn", "asia", "eu", "us"}
    path = os.path.join(WORK, "validation_skipped_regions.json")
    if os.path.exists(path):
        return set(json.load(open(path, encoding="utf-8")))
    return set()


def load_blocked_hosts():
    """blocked_hosts.json 里列出的主机一律不用：它们是「任意路径都回吐同一份 playlist」的站点，
    所有频道名实际是同一路流（常见表现就是每个台都在播同一个广告）。"""
    path = os.environ.get("BLOCKED_HOSTS_FILE") or os.path.join(ROOT, "blocked_hosts.json")
    if not os.path.exists(path):
        return set()
    try:
        d = json.load(open(path, encoding="utf-8"))
    except Exception:
        return set()
    return {h.lower() for h, why in (d.get("hosts") or {}).items() if why}


def host_of(url):
    try:
        return urlsplit(url).netloc.lower()
    except Exception:
        return ""


def collect(channels, best, whitelist, wl_fresh, skipped, blocked=None,
            wl_regions=None, wl_built_at=None):
    """给每条线路打状态标签，并按「实测 > 近期验证 > 未验证」排序。"""
    blocked = blocked or set()
    kept = collections.defaultdict(list)
    dropped_channels = dropped_sources = blocked_sources = 0
    state_count = collections.Counter()
    fresh_by_region = {}

    for ch in channels:
        srcs = []
        region = ch["region"]
        if region not in fresh_by_region:
            fresh_by_region[region] = whitelist_is_fresh(wl_built_at, wl_regions, region) \
                if wl_regions is not None else wl_fresh
        for s in ch["sources"]:
            url = s["url"]
            if blocked and host_of(url) in blocked:
                blocked_sources += 1
                continue
            if url in best:
                state, lat = "verified", best[url]
            elif whitelist and url in whitelist:
                state, lat = ("recent" if fresh_by_region[region] else "stale"), 9999
            elif ch["region"] in skipped:
                state, lat = "unverified", 9999
            elif KEEP_UNVERIFIED:
                state, lat = "unverified", 9999
            else:
                dropped_sources += 1
                continue
            srcs.append({**s, "state": state, "latency": lat})

        if not srcs:
            dropped_channels += 1
            continue

        srcs.sort(key=lambda x: (STATE_ORDER[x["state"]],
                                 0 if x.get("identity") == "agree" else 1,
                                 x["latency"], -x["quality"]))
        # 每个频道的未验证线路限量，避免一条频道挂 20 条死链
        limited, unverified = [], 0
        for s in srcs:
            if s["state"] == "unverified":
                if unverified >= MAX_UNVERIFIED:
                    continue
                unverified += 1
            limited.append(s)
        for s in limited:
            state_count[s["state"]] += 1
        kept[ch["region"]].append((ch, limited))

    return kept, dropped_channels, dropped_sources, blocked_sources, state_count


def ordered(items):
    """按「央视 -> 教育台 -> 卫视 -> 港澳台 -> 省台 -> 市台 -> 付费 -> 类型 -> 其他」排序。"""
    return sorted(items, key=lambda it: channel_sort_key(
        it[0]["group"], it[0].get("canon") or it[0]["name"]))


def write_m3u(path, region, items, now, verified_only=False, note=""):
    rows = []
    for ch, srcs in items:
        if verified_only:
            srcs = [s for s in srcs if s["state"] in ("verified", "recent", "stale")]
            if not srcs:
                continue
        rows.append((ch, srcs))
    if not rows and not verified_only:
        return None

    nsrc = sum(len(s) for _, s in rows)
    n_verified = sum(1 for _, ss in rows for s in ss if s["state"] == "verified")
    n_unverified = sum(1 for _, ss in rows for s in ss if s["state"] == "unverified")

    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(f'#EXTM3U x-tvg-url="{EPG[region]}"\n')
        f.write(f"# {TITLE[region]} — {os.path.basename(path)}\n")
        f.write(f"# 生成时间: {now}\n")
        f.write(f"# 信源: iptv-org/iptv, vbskycn/iptv, hujingguang/ChinaIPTV, zhi35/iptv, CCSH/IPTV, akiralereal/iptv, Guovin/iptv-api\n")
        f.write(f"# 目录: 央视/卫视/港澳台/省台/市台/数字付费/类型频道；group-title 以 / 分隔，播放器可显示为树状分组\n")
        if note:
            f.write(f"# 线路: {note}\n")
        f.write(f"# EPG: {EPG[region]}\n")
        f.write(f"# 统计: {len(rows)} 个频道 / {nsrc} 条线路"
                f"（实测 {n_verified} 条，未验证 {n_unverified} 条）\n\n")

        last_group = None
        mapped = 0
        for ch, srcs in rows:
            if ch["group"] != last_group:
                f.write(f"\n# ==================== {ch['group']} ====================\n")
                last_group = ch["group"]
            for i, s in enumerate(srcs):
                if i:
                    tag = STATE_LABEL.get(s["state"], "")
                    lat = f"{s['latency']}ms" if s["state"] == "verified" else "-"
                    f.write(f"# 备份{i} | {tag} | 时延 {lat} | 画质 "
                            f"{QLABEL.get(s['quality'], 'SD')} | 来源 {s['origin']}\n")
                a = s.get("attrs", {})
                name = ch.get("canon") or ch["name"]
                orig_id = a.get("tvg-id") or name
                epg_id = lookup_epg_id(region, [orig_id, name, s.get("name"), ch["name"]])
                if not epg_id:
                    epg_id = lookup_epg_name(region, [name, s.get("name"), ch["name"], orig_id])
                tvg_id = epg_id or orig_id
                if epg_id:
                    mapped += 1
                tvg_logo = a.get("tvg-logo", "")
                extra = f' tvg-id-orig="{esc(orig_id)}"' if epg_id and orig_id != epg_id else ""
                f.write(f'#EXTINF:-1 tvg-id="{esc(tvg_id)}" tvg-name="{esc(name)}" '
                        f'tvg-logo="{esc(tvg_logo)}" group-title="{esc(ch["group"])}"{extra},{name}\n')
                f.write(s["url"] + "\n")

    return {
        "file": os.path.basename(path),
        "channels": len(rows),
        "sources": nsrc,
        "verified_sources": n_verified,
        "unverified_sources": n_unverified,
        "epg_mapped": mapped,
        "epg_mapped_pct": round(100 * mapped / nsrc, 1) if nsrc else 0,
    }


def coverage_report(items):
    present = {(ch.get("canon") or canonical(ch["name"])) for ch, _ in items}
    required = MUST_CCTV + MUST_SAT
    missing = [t for t in required if canonical(t) not in present]
    return {
        "required": len(required),
        "present": len(required) - len(missing),
        "missing": missing,
        "cctv": f"{len([t for t in MUST_CCTV if t in present])}/{len(MUST_CCTV)}",
        "satellite": f"{len([t for t in MUST_SAT if t in present])}/{len(MUST_SAT)}",
    }


def main():
    channels = json.load(open(os.path.join(WORK, "channels_raw.json"), encoding="utf-8"))
    best = load_validation()
    whitelist, wl_built_at, wl_regions = load_whitelist()
    wl_fresh = whitelist_is_fresh(wl_built_at, wl_regions, "cn")
    skipped = load_skipped_regions()
    blocked = load_blocked_hosts()
    print(f"[final] validated urls: {len(best)}, whitelist: "
          f"{len(whitelist) if whitelist is not None else 'off'}"
          f"（built_at={wl_built_at}, fresh_cn={wl_fresh}, "
          f"validated_regions={sorted(wl_regions) if wl_regions is not None else 'legacy'}, "
          f"ttl={WL_TTL_DAYS}d）, "
          f"keep_unverified={KEEP_UNVERIFIED}, max_unverified={MAX_UNVERIFIED}, "
          f"blocked_hosts={len(blocked)}, skipped={sorted(skipped)}")

    kept, dropped_channels, dropped_sources, blocked_sources, state_count = collect(
        channels, best, whitelist, wl_fresh, skipped, blocked, wl_regions, wl_built_at)
    print(f"[final] line states: {dict(state_count)}; "
          f"dropped channels={dropped_channels}, dropped lines={dropped_sources}, "
          f"blocked(假活主机) lines={blocked_sources}")

    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if whitelist is not None:
        note = "实测可用排最前，其后为近期验证/未验证线路；未验证线路带注释"
    elif any(r in skipped for r in ("cn", "asia", "eu", "us")):
        note = "未做链路验证（CI 跳过验证模式），线路按画质排序"
    else:
        note = "已按实测时延升序排列，失效链路(连接超时5秒)已剔除"

    stats = {}
    for region, items in kept.items():
        items = ordered(items)
        path = OUT[region]
        info = write_m3u(path, region, items, now, note=note)
        if info:
            stats[region] = info
            print(f"  {region}: {info['channels']} channels / {info['sources']} sources "
                  f"(verified {info['verified_sources']}, unverified {info['unverified_sources']}) "
                  f"-> {info['file']} (EPG mapped {info['epg_mapped_pct']}%)")

    # cn 的严格版本：只保留实测/近期验证线路
    if "cn" in kept:
        info = write_m3u(OUT["cn_verified"], "cn", ordered(kept["cn"]), now,
                         verified_only=True,
                         note="只保留有过验证记录的线路（本轮实测/近期验证/历史白名单），未验证线路已剔除")
        if info:
            stats["cn_verified"] = info
            print(f"  cn_verified: {info['channels']} channels / {info['sources']} sources"
                  f" -> {info['file']}")

    cov = coverage_report(kept.get("cn", []))
    stats["coverage"] = cov
    print(f"[final] 必保覆盖 {cov['present']}/{cov['required']} "
          f"(央视 {cov['cctv']}, 卫视 {cov['satellite']})；missing={cov['missing']}")
    json.dump(cov, open(os.path.join(WORK, "coverage.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)

    stats["_meta"] = {
        "generated": now,
        "candidate_channels": len(channels),
        "dropped_channels_no_usable_source": dropped_channels,
        "dropped_lines": dropped_sources,
        "blocked_lines_catchall_host": blocked_sources,
        "blocked_hosts": len(blocked),
        "line_states": dict(state_count),
        "validated_urls": len(best),
        "whitelist": len(whitelist) if whitelist is not None else None,
        "whitelist_built_at": str(wl_built_at) if wl_built_at else None,
        "whitelist_validated_regions": sorted(wl_regions) if wl_regions is not None else None,
        "whitelist_fresh": wl_fresh,
        "keep_unverified": KEEP_UNVERIFIED,
    }
    json.dump(stats, open(os.path.join(WORK, "final_stats.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print("[final]", stats["_meta"])


if __name__ == "__main__":
    main()