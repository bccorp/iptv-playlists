#!/usr/bin/env python3
"""把本轮链路验证结果写回白名单（validated_urls.json.gz + .meta.json）。

背景：旧流程里 validated_urls.json.gz 只在 2026-11-24 手工上传过一次，
workflow 从不回写，于是基线模式每天拿一张越来越旧的快照去卡新线路，
可用线路只出不进。本脚本让白名单能被每日验证结果刷新，并记录生成时间，
finalize.py 据此判断是否还在 TTL 内。

环境变量：
  VALID_URLS_FILE  白名单路径，默认 ../validated_urls.json.gz
  WHITELIST_REBUILD=1  用本轮结果整体替换（全量验证时用）；否则与旧内容取并集
"""
import datetime
import glob
import gzip
import json
import os

WORK = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(WORK)
TARGET = os.environ.get("VALID_URLS_FILE") or os.path.join(ROOT, "validated_urls.json.gz")
REBUILD = os.environ.get("WHITELIST_REBUILD") == "1"

# 与网络位置无关、可以据此把线路从白名单里剔掉的失败原因
PRUNABLE_REASONS = (
    "segment-404", "not-media", "segment-too-small", "vod-not-live",
    "shared-stream", "bad-host", "playlist-loop", "playlist no segment",
)


def prunable(reason):
    r = str(reason or "")
    return any(r.startswith(p) for p in PRUNABLE_REASONS)


def load_old():
    if REBUILD or not os.path.exists(TARGET):
        return set()
    try:
        if TARGET.endswith(".gz"):
            with gzip.open(TARGET, "rt", encoding="utf-8") as f:
                return set(json.load(f))
        return set(json.load(open(TARGET, encoding="utf-8")))
    except Exception as e:
        print(f"[whitelist] cannot read old whitelist: {e!r}")
        return set()


def load_new():
    """返回 (本轮可用 url 集合, 本轮可判定死亡的 url 集合)。

    只把「内容层证据」当作死亡判据：分片 404、不是媒体、VOD、假活主机等。
    timeout / ClientOSError / DNS / SSL / 403 这类是「从这台机器连不上」，
    换个网络（尤其是境内/境外互换）结论就会翻转，不能据此把线路从白名单里
    删掉——否则 GitHub 的境外 runner 每跑一次就会把境内可用的源清掉一批。
    """
    urls, bad, regions = set(), set(), set()
    unreachable = 0
    for path in sorted(glob.glob(os.path.join(WORK, "validation_results_*.jsonl"))):
        ok = total = 0
        for line in open(path, encoding="utf-8"):
            try:
                d = json.loads(line)
            except Exception:
                continue
            total += 1
            key = d.get("key")
            if isinstance(key, (list, tuple)) and key:
                regions.add(str(key[0]))
            if d.get("ok"):
                urls.add(d["url"])
                ok += 1
            elif prunable(d.get("reason")):
                bad.add(d["url"])
            else:
                unreachable += 1
        print(f"[whitelist] {os.path.basename(path)}: {ok}/{total} ok")
    return urls, bad, unreachable, regions


def main():
    old = load_old()
    new, bad, unreachable, regions = load_new()
    if not new and not bad:
        print("[whitelist] 本轮没有验证结果，保持原样")
        return
    # 增量模式要能「剔除」：本轮实测失败的旧条目必须从白名单里拿掉，否则它会被
    # 重新盖上新的 built_at，继续躺在 cm.verified 里冒充「实测可用」
    pruned = (old - bad) if not REBUILD else set()
    merged = new if REBUILD else (pruned | new)
    with gzip.open(TARGET, "wt", encoding="utf-8") as f:
        json.dump(sorted(merged), f, ensure_ascii=False)

    meta_path = os.path.join(os.path.dirname(TARGET), "validated_urls.meta.json")
    json.dump({
        "built_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "urls": len(merged),
        "this_run_ok": len(new),
        "this_run_failed": len(bad),
        "this_run_unreachable": unreachable,
        "validated_regions": sorted(regions),
        "pruned": len(old) - len(pruned) if not REBUILD else len(old),
        "rebuilt": REBUILD,
    }, open(meta_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"[whitelist] {len(old)} -> {len(merged)} urls（本轮新增 {len(new - old)}，"
          f"本轮判死并剔除 {len(old) - len(pruned) if not REBUILD else len(old)}，"
          f"连不上但保留 {unreachable}），meta -> {os.path.basename(meta_path)}")


if __name__ == "__main__":
    main()