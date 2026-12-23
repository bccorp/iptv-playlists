#!/usr/bin/env python3
"""通配主机审计：找出「不管请求什么频道，都回吐同一路兜底流」的站点。

这类站点不是「离线」，而是转发面板坏了/没配好（常见是宝塔默认站点 + rewrite），
所有频道名拿到的都是同一路兜底流，表现就是「能播，但每个台播的都是同一个广告」。

判定为什么不能只看「随机路径能不能返回 playlist」
------------------------------------------------
很多正常站点（例如 catvod 的 catvod.php?id=xxx）对不存在的 id 也会回吐一份默认
playlist，但真实 id 返回的是各自的流。只凭「随机路径 200 且有 playlist」就封主机，
会把整站的 23 条省级卫视线路一起误杀——这正是上一版把卫视打少的原因。

所以现在的判据是**内容级**的：
  1. 随机路径能拿到 playlist，取它第一段分片的指纹 F0；
  2. 从聚合结果里取该主机上 2 个真实频道的 URL，各取分片指纹 Fi；
  3. 只有当所有真实 URL 的 Fi 都等于 F0（即"随便什么路径都同一路流"）才封主机。
任何一个真实频道能拿到不同的流，就说明主机是按路径分流的，不封。

输出仍写 blocked_hosts.json（键名不变，finalize 直接读），另附每台主机的判定依据。
"""
import asyncio, datetime, gzip, hashlib, json, os, random, string, sys
import aiohttp
from urllib.parse import urljoin, urlsplit

WORK = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(WORK)
OUT = os.environ.get("BLOCKED_HOSTS_FILE") or os.path.join(ROOT, "blocked_hosts.json")
CONC = int(os.environ.get("AUDIT_CONC", "48"))
TIMEOUT = int(os.environ.get("AUDIT_TIMEOUT", "8"))
REAL_PROBES = int(os.environ.get("AUDIT_REAL_PROBES", "2"))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"


def split_host(url):
    p = urlsplit(url)
    if not p.netloc:
        return None, None
    return f"{p.scheme}://{p.netloc}", p.netloc.lower()


def gather_hosts():
    """候选来源：本轮聚合结果 > 仓库里的 m3u > 白名单。返回 netloc -> (探测用 base, 真实URL列表)。"""
    bases, real = {}, {}

    def add(url):
        base, netloc = split_host(url)
        if not base:
            return
        bases.setdefault(netloc, base)
        real.setdefault(netloc, [])
        if url not in real[netloc]:
            real[netloc].append(url)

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
    return bases, real


def load_previous():
    if not os.path.exists(OUT):
        return {}, []
    try:
        d = json.load(open(OUT, encoding="utf-8"))
        return dict(d.get("hosts") or {}), list(d.get("allow") or [])
    except Exception:
        return {}, []


def parse_segments(body, base):
    text = body.decode("utf-8", "replace")
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if "#EXT-X-STREAM-INF" in text:
        alts = [l for l in lines if not l.startswith("#")]
        return [urljoin(base, alts[0])] if alts else []
    return [urljoin(base, l) for l in lines if not l.startswith("#")]


async def stream_fp(session, url, depth=0):
    """取一路流的分片指纹：playlist -> 末分片前 8KB 的 sha1。取不到返回 None。"""
    if depth > 2:
        return None
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=TIMEOUT)) as r:
            if r.status not in (200, 206):
                return None
            body = await r.content.read(65536)
    except Exception:
        return None
    if body.lstrip()[:7] != b"#EXTM3U":
        return hashlib.sha1(body[:8192]).hexdigest() if body else None
    segs = parse_segments(body, url)
    if not segs:
        return None
    if body.lstrip().count(b"#EXT-X-STREAM-INF") and not body.lstrip().count(b"#EXTINF"):
        return await stream_fp(session, segs[0], depth + 1)   # master -> 变体
    for seg in (segs[-1], segs[0]):
        try:
            async with session.get(seg, timeout=aiohttp.ClientTimeout(total=TIMEOUT)) as r:
                if r.status not in (200, 206):
                    continue
                data = await r.content.read(16384)
                if len(data) >= 1024:
                    return hashlib.sha1(data[:8192]).hexdigest()
        except Exception:
            continue
    return None


async def judge(session, netloc, base, real_urls, sem):
    """返回 (是否封禁, 依据, 是否有决定性证据)。"""
    async with sem:
        name = "".join(random.choices(string.ascii_lowercase, k=10))
        f0 = await stream_fp(session, f"{base}/__audit_{name}.m3u8")
        if not f0:
            # 从当前网络连不上/拿不到分片：不能据此解除以前的封禁
            return False, "随机路径无 playlist/无分片", False
        picked, fps = [], []
        for u in real_urls[:REAL_PROBES]:
            fp = await stream_fp(session, u)
            if fp:
                picked.append(u)
                fps.append(fp)
            if len(picked) >= REAL_PROBES:
                break
        if not fps:
            return False, "真实路径取不到分片（交给 validate 判死）", False
        same = [fp for fp in fps if fp == f0]
        if len(same) == len(fps):
            return True, f"{len(fps)}/{len(fps)} 个真实频道与随机路径同一路流", True
        return False, f"真实频道有独立流（{len(fps) - len(same)}/{len(fps)} 不同）", True


async def main():
    bases, real = gather_hosts()
    prev, allow = load_previous()
    allow = set(allow)
    targets = [h for h in bases if h not in allow]
    print(f"[audit] {len(bases)} hosts, probing {len(targets)}, allow={len(allow)}", flush=True)

    connector = aiohttp.TCPConnector(limit=CONC, ssl=False, ttl_dns_cache=300)
    sem = asyncio.Semaphore(CONC)
    found, why = {}, {}
    cleared = set()

    async def one(session, netloc):
        hit, reason, decided = await judge(session, netloc, bases[netloc], real.get(netloc, []), sem)
        if hit:
            found[netloc] = "catchall"
            why[netloc] = reason
            print(f"  BLOCK {netloc}  ({reason})", flush=True)
        elif decided and reason.startswith("真实频道有独立流"):
            cleared.add(netloc)
            print(f"  keep  {netloc}  ({reason})", flush=True)

    async with aiohttp.ClientSession(connector=connector, headers={"User-Agent": UA}) as session:
        await asyncio.gather(*[one(session, h) for h in targets], return_exceptions=True)

    # 保留下来的旧结论：仍在候选池、未被 allow、本轮没被封，且没有被本轮证据推翻
    kept = {h: v for h, v in prev.items()
            if h in bases and h not in allow and h not in found and h not in cleared}
    hosts = {**kept, **found}
    old_hosts = prev
    if hosts == old_hosts and sorted(allow) == sorted(load_previous()[1]):
        print(f"[audit] unchanged, blocked={len(hosts)}（不重写文件，避免每天提交噪声）", flush=True)
        return
    data = {
        "note": ("catchall = 对该主机上任意路径都回吐同一路兜底流的站点；"
                 "判据是「真实频道分片指纹 == 随机路径分片指纹」，只有一路流才算，"
                 "按路径分流的正常站点不会进这里"),
        "method": "content-fingerprint",
        "generated_at": datetime.datetime.now().replace(microsecond=0).isoformat(),
        "hosts": dict(sorted(hosts.items())),
        "allow": sorted(allow),
    }
    if why:
        data["evidence"] = dict(sorted(why.items()))
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print(f"[audit] blocked={len(hosts)} -> {OUT}", flush=True)
    if old_hosts:
        dropped = sorted(set(old_hosts) - set(hosts))
        if dropped:
            print(f"[audit] 解除误封 {len(dropped)} 个：{dropped[:10]}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())