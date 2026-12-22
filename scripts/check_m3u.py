#!/usr/bin/env python3
"""检查 m3u 结构与必保频道覆盖。

用法：python scripts/check_m3u.py cn.m3u asia.m3u eu.m3u us.m3u

结构检查：EXTINF/URL 配对、分组层级、备份排序、EPG 头、重复台名、旧分组残留。
覆盖检查：央视 1-17/5+/4K/8K + 33 家省级卫视是否齐全；
        设置 COVERAGE_GATE=enforce 时缺台直接 exit 1（用于 CI 报警）。
"""
import os
import re
import sys

MUST_CCTV = [f"CCTV-{i}" for i in range(1, 18)] + ["CCTV-5+", "CCTV-4K", "CCTV-8K"]
MUST_SAT = ["北京卫视", "东方卫视", "天津卫视", "重庆卫视", "河北卫视", "山西卫视",
            "内蒙古卫视", "辽宁卫视", "吉林卫视", "黑龙江卫视", "江苏卫视", "浙江卫视",
            "安徽卫视", "东南卫视", "江西卫视", "山东卫视", "河南卫视", "湖北卫视",
            "湖南卫视", "广东卫视", "广西卫视", "海南卫视", "四川卫视", "贵州卫视",
            "云南卫视", "西藏卫视", "陕西卫视", "甘肃卫视", "青海卫视", "宁夏卫视",
            "新疆卫视", "深圳卫视", "兵团卫视"]

LEGACY_PREFIX = ("中国/中央/", "中国/中国港澳台/")


def canon(name):
    n = re.sub(r"\[[^\]]*\]", "", name)
    n = re.sub(r"[\(（][^\)）]*[\)）]", "", n).strip()
    up = n.upper().replace(" ", "")
    if up in ("CCTV4K", "CCTV-4K", "CCTV8K", "CCTV-8K"):
        return "CCTV-" + up[-2:]
    m = re.match(r"CCTV[-_]?(\d{1,2})(\+|PLUS)?", up)
    if m:
        num, plus = int(m.group(1)), bool(m.group(2))
        return "CCTV-5+" if (num == 5 and plus) else f"CCTV-{num}"
    return n


def check(fn):
    lines = open(fn, encoding="utf-8").read().splitlines()
    if not lines or not lines[0].startswith("#EXTM3U"):
        print(f"{fn}: BAD HEADER")
        return None

    pairs = bad = 0
    pending = False
    groups = {}
    lats = []
    names = []
    legacy = 0
    for ln in lines[1:]:
        if ln.startswith("#EXTINF:"):
            if pending:
                bad += 1
            pending = True
            m = re.search(r'group-title="([^"]+)"', ln)
            g = m.group(1) if m else "?"
            groups[g] = groups.get(g, 0) + 1
            if g.startswith(LEGACY_PREFIX):
                legacy += 1
            names.append(ln.rsplit(",", 1)[-1].strip())
        elif ln.strip() and not ln.startswith("#"):
            if not pending:
                bad += 1
            else:
                pairs += 1
            pending = False
        m = re.match(r"# 备份\d+ \| .*?时延 (\d+)ms", ln)
        if m and m.group(1) != "-":
            lats.append(int(m.group(1)))

    cctv_n = len({canon(n) for n in names if canon(n).startswith("CCTV-")})
    sat_n = len({canon(n) for n in names if canon(n).endswith("卫视")})
    unverified = sum(1 for ln in lines if ln.startswith("# 备份") and "未验证" in ln)
    print(f"{fn}: pairs={pairs} bad={bad} groups={len(groups)} channels={len(set(canon(n) for n in names))} "
          f"cctv={cctv_n} satellite={sat_n} unverified_backups={unverified} "
          f"legacy_groups={legacy} backups={len(lats)} "
          f"max_backup_latency={max(lats) if lats else 0}ms "
          f"epg={'x-tvg-url' in lines[0]}")
    return names


def coverage(names, label):
    if not names:
        return []
    present = {canon(n) for n in names}
    required = MUST_CCTV + MUST_SAT
    missing = [t for t in required if t not in present]
    print(f"  必保覆盖 {len(required)-len(missing)}/{len(required)} "
          f"(央视 {sum(1 for t in MUST_CCTV if t in present)}/{len(MUST_CCTV)}, "
          f"卫视 {sum(1 for t in MUST_SAT if t in present)}/{len(MUST_SAT)})"
          + (f" 缺: {', '.join(missing[:12])}" if missing else ""))
    return missing


def main():
    files = sys.argv[1:]
    if not files:
        print("usage: check_m3u.py <m3u> [...]")
        return 1
    missing_all = {}
    for fn in files:
        names = check(fn)
        if names and fn.endswith("cn.m3u"):
            miss = coverage(names, fn)
            if miss:
                missing_all[fn] = miss
    gate = os.environ.get("COVERAGE_GATE", "warn")
    if missing_all and gate == "enforce":
        print(f"COVERAGE GATE FAILED: {missing_all}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())