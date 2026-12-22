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
    urls = set()
    for path in sorted(glob.glob(os.path.join(WORK, "validation_results_*.jsonl"))):
        ok = total = 0
        for line in open(path, encoding="utf-8"):
            try:
                d = json.loads(line)
            except Exception:
                continue
            total += 1
            if d.get("ok"):
                urls.add(d["url"])
                ok += 1
        print(f"[whitelist] {os.path.basename(path)}: {ok}/{total} ok")
    return urls


def main():
    old, new = load_old(), load_new()
    if not new:
        print("[whitelist] 本轮没有验证结果，保持原样")
        return
    merged = new if REBUILD else (old | new)
    with gzip.open(TARGET, "wt", encoding="utf-8") as f:
        json.dump(sorted(merged), f, ensure_ascii=False)

    meta_path = os.path.join(os.path.dirname(TARGET), "validated_urls.meta.json")
    json.dump({
        "built_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "urls": len(merged),
        "this_run_ok": len(new),
        "rebuilt": REBUILD,
    }, open(meta_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"[whitelist] {len(old)} -> {len(merged)} urls（本轮新增 {len(new - old)}），"
          f"meta -> {os.path.basename(meta_path)}")


if __name__ == "__main__":
    main()