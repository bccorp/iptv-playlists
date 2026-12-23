#!/usr/bin/env python3
"""通配主机审计：把「任意路径都回吐同一份 playlist」的站点写进 blocked_hosts.json。

这类站点不是「离线」，而是转发面板坏了/没配好（常见是宝塔默认站点 + rewrite），
所有频道名拿到的都是同一路兜底流，表现就是「能播，但每个台播的都是同一个广告」。

判定要求：对同一主机用两个不同的随机文件名各请求一次，两次都返回 200 + 可解析、
且至少含一个分片的 m3u8，才认定该主机是通配回吐（单次命中可能是偶发抖动）。
"""
import asyncio, gzip, json, os, random, string, sys
import aiohttp
from urllib.parse import urlsplit

WORK = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(WORK)
OUT = os.environ.get("BLOCKED_HOSTS_FILE") or os.path.join(ROOT, "blocked_hosts.json")
CONC = int(os.environ.get("AUDIT_CONC", "48"))
TIMEOUT = int(os.environ.get("AUDIT_TIMEOUT", "8"))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"


def split_host(url):
    p = urlsplit(url)
    if not p.netloc:
        return None, None
    return f"{p.scheme}://{p.netloc}", p.netloc.lower()


def gather_hosts():
    """候选来源：本轮聚合结果 > 仓库里的 m3u > 白名单。返回 netloc -> 探测用 base。"""
    bases = {}

    def add(url):
        base, netloc = split_host(url)
        if base and netloc:
            bases.setdefault(netloc, base)

    cr = os.path.join(WORK, "channels_raw.json")
    if os.path.exists(cr):
        try:
            for ch in json.load(open(cr, encoding="utf-8")):
                for s in ch["sources"]:
                    add(s["url"])
        except Exception:
            pass
    if not bases:
        for f in ("cn.m3u", "asia.m3u", "eu.m3u", "us.m3u"):
            p = os.path.join(ROOT, f)
            if not os.path.exists(p):
                continue
            for line in open(p, encoding="utf-8", errors="replace"):
                line = line.strip()
                if line and not line.startswith("#"):
                    add(line)
    wl = os.path.join(ROOT, "validated_urls.json.gz")
    if os.path.exists(wl):
        try:
            for u in json.load(gzip.open(wl, "rt", encoding="utf-8")):
                add(u)
        except Exception:
            pass
    return bases


def load_previous():
    if not os.path.exists(OUT):
        return {}, []
    try:
        d = json.load(open(OUT, encoding="utf-8"))
        return dict(d.get("hosts") or {}), list(d.get("allow") or [])
    except Exception:
        return {}, []


async def probe(session, base):
    for _ in range(2):
        name = "".join(random.choices(string.ascii_lowercase, k=10))
        url = f"{base}/__audit_{name}.m3u8"
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=TIMEOUT)) as r:
                if r.status != 200:
                    return False
                body = await r.content.read(16384)
        except Exception:
            return False
        if body.lstrip()[:7] != b"#EXTM3U":
            return False
        text = body.decode("utf-8", "replace").splitlines()
        if not any(ln.strip() and not ln.strip().startswith("#") for ln in text):
            return False  # 空 playlist 不算证据
    return True


async def main():
    bases = gather_hosts()
    prev, allow = load_previous()
    allow = set(allow)
    targets = [h for h in bases if h not in allow]
    print(f"[audit] {len(bases)} hosts, probing {len(targets)}, allow={len(allow)}", flush=True)

    connector = aiohttp.TCPConnector(limit=CONC, ssl=False, ttl_dns_cache=300)
    sem = asyncio.Semaphore(CONC)
    found = {}

    async def one(session, netloc):
        async with sem:
            if await probe(session, bases[netloc]):
                found[netloc] = "catchall"
                print(f"  BLOCK {netloc}  (任意路径都返回 playlist)", flush=True)

    async with aiohttp.ClientSession(connector=connector, headers={"User-Agent": UA}) as session:
        await asyncio.gather(*[one(session, h) for h in targets], return_exceptions=True)

    # 本次没探测到的（不在候选里）保留旧结论，但只保留仍在候选池/allow 之外的
    kept = {h: v for h, v in prev.items() if h in bases and h not in allow and h not in found}
    hosts = {**kept, **found}
    if hosts == prev and sorted(allow) == sorted(load_previous()[1]):
        print(f"[audit] unchanged, blocked={len(hosts)}（不重写文件，避免每天提交噪声）", flush=True)
        return
    data = {
        "note": "catchall = 任意路径都返回同一份 playlist 的站点，所有频道名实际是同一路流，直接剔除",
        "generated_at": __import__("datetime").datetime.now().replace(microsecond=0).isoformat(),
        "hosts": dict(sorted(hosts.items())),
        "allow": sorted(allow),
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print(f"[audit] blocked={len(hosts)} -> {OUT}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())