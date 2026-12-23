#!/usr/bin/env python3
"""并发验证链路：连接/读取超时；HLS 需取到 playlist + 真实视频分片。

除了"能不能连上"，还要识别把非视频流伪装成直播的源：
  * bad-host          任意路径都返回同一份 playlist（废弃/未配置的转发面板，
                      频道名只是装饰，所有台实际是同一路兜底流）
  * playlist-loop     分片位置反复返回 playlist，永远拿不到媒体
  * segment-too-small 分片只有几百字节（占位页/错误页冒充 .ts）
  * segment-not-media 分片既不是 MPEG-TS/fMP4，也不是音频
  * shared-stream     不同频道名指向同一路流（分片内容指纹相同）
"""
import asyncio, hashlib, json, os, re, sys, time, uuid
import aiohttp
from urllib.parse import urljoin, urlsplit

WORK = os.path.dirname(os.path.abspath(__file__))
MODE = os.environ.get("VAL_MODE", "direct")  # direct | proxy
RESULT = os.path.join(WORK, f"validation_results_{MODE}.jsonl")
DUP_REPORT = os.path.join(WORK, f"stream_duplicates_{MODE}.json")
STATS = os.path.join(WORK, f"validation_stats_{MODE}.json")
TIMEOUT_CONNECT = 5
TIMEOUT_READ = 8
CONCURRENCY = int(os.environ.get("VAL_CONC", "240"))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"

TS_SYNC = b"\x47"
TS_PACKET = 188
MIN_SEG_BYTES = int(os.environ.get("VAL_MIN_SEG", "4096"))   # 6~8 秒的 TS 分片通常 300KB 起
CHECK_CATCHALL = os.environ.get("VAL_CATCHALL", "1") != "0"    # 每台主机发一个随机路径探针
SDT_ENABLED = os.environ.get("VAL_SDT", "0") != "0"            # 顺带读 TS 里的台名（只记录，不否决）
SDT_SAMPLE = int(os.environ.get("VAL_SDT_BYTES", "524288"))
PLAYLIST_MAX_DEPTH = 3                                        # 允许 CDN 链式 playlist，超过即判死循环
PROBE_CONC = 32


def parse_urls(body, base):
    urls = []
    for ln in body.decode("utf-8", "replace").splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            urls.append(urljoin(base, ln))
    return urls


def is_playlist(data):
    return data.lstrip()[:7] == b"#EXTM3U"


def pick_variant(body, base):
    lines = body.decode("utf-8", "replace").splitlines()
    best, best_score = None, -1
    pending = ""
    if "#EXT-X-STREAM-INF" not in body.decode("utf-8", "replace"):
        return None
    for ln in lines:
        if ln.startswith("#EXT-X-STREAM-INF:"):
            pending = ln
        elif pending and ln.strip() and not ln.startswith("#"):
            score = 0
            m = re.search(r"RESOLUTION=(\d+)x(\d+)", pending)
            if m:
                score = int(m.group(1)) * int(m.group(2))
            m = re.search(r"BANDWIDTH=(\d+)", pending)
            if m:
                score = max(score, int(m.group(1)) // 1000)
            if score > best_score:
                best, best_score = urljoin(base, ln.strip()), score
            pending = ""
    return best


def is_media_bytes(data, ctype):
    """分片到底是不是媒体。TS 要能对上第二个包头的同步字节，fMP4 要有 box。"""
    if data[:1] == TS_SYNC and data[TS_PACKET:TS_PACKET + 1] == TS_SYNC:
        return True
    head = data[:512].lower()
    if b"styp" in head or b"ftyp" in head or b"moov" in head or b"mdat" in head:
        return True
    if data[:3] == b"FLV":
        return True
    if data[:2] in (b"\xff\xf1", b"\xff\xf9") or data[:3] == b"ID3":   # ADTS / ID3 音频
        return True
    low = ctype.lower()
    return "video/" in low or "audio/" in low


def sdt_service_name(ts_bytes):
    """从 TS 的 SDT 里取 provider/service 名。只做记录：能反映"这路流是谁转的"。"""
    sections, cur = [], None
    for off in range(0, len(ts_bytes) - TS_PACKET + 1, TS_PACKET):
        p = ts_bytes[off:off + TS_PACKET]
        if p[0] != TS_SYNC:
            continue
        pid = ((p[1] & 0x1F) << 8) | p[2]
        if pid != 0x11:
            continue
        afc = (p[3] >> 4) & 0x03
        pos = 4
        if afc in (2, 3):
            pos += 1 + p[4]
        if afc in (0, 2) or pos >= TS_PACKET:
            continue
        payload = p[pos:]
        if p[1] & 0x40:
            if not payload:
                continue
            sec = payload[1 + payload[0]:]
            if len(sec) < 3 or sec[0] not in (0x42, 0x46):
                continue
            cur = bytearray(sec)
        elif cur is None:
            continue
        else:
            cur += payload
        if cur and len(cur) >= 3:
            need = 3 + (((cur[1] & 0x0F) << 8) | cur[2])
            if len(cur) >= need:
                sections.append(bytes(cur[:need]))
                cur = None
    for sec in sections:
        body = sec[11:]
        i = 0
        while i + 5 <= len(body):
            dloop = ((body[i + 3] & 0x0F) << 8) | body[i + 4]
            d = body[i + 5:i + 5 + dloop]
            i += 5 + dloop
            j = 0
            while j + 2 <= len(d):
                tag, ln = d[j], d[j + 1]
                if tag == 0x48 and j + 2 + ln <= len(d):
                    desc = d[j + 2:j + 2 + ln]
                    try:
                        k = 1
                        plen = desc[k]; k += 1
                        prov = desc[k:k + plen].decode("utf-8", "replace"); k += plen
                        slen = desc[k]; k += 1
                        svc = desc[k:k + slen].decode("utf-8", "replace")
                        return prov.strip(), svc.strip()
                    except IndexError:
                        pass
                j += 2 + ln
    return None


async def get_bytes(session, url, limit=65536):
    async with session.get(url) as resp:
        if resp.status not in (200, 206):
            return None, resp.status, ""
        ctype = resp.headers.get("Content-Type", "")
        data = await resp.content.read(limit)
        return data, resp.status, ctype


async def probe_host(session, host):
    """随便请求一个不存在的文件名：还回 playlist 就说明这个站点会把所有路径映射到同一路流。"""
    try:
        data, status, _ = await get_bytes(session, f"{host}/__vl{uuid.uuid4().hex[:12]}.m3u8", 4096)
        if status == 200 and data and is_playlist(data):
            return "catchall"
        if status == 200 and data and b"<html" in data[:64].lower():
            return "html-index"
    except Exception:
        return None
    return None


async def check(session, url, sem, host_cache, probe_sem):
    async with sem:
        t0 = time.monotonic()  # 计时从真正获得并发槽位开始，排除排队等待
        res = {"ok": False, "latency": 0, "reason": "", "fp": None, "sdt": None}

        def bad(reason):
            res["reason"] = reason
            return res

        try:
            host = f"{urlsplit(url).scheme}://{urlsplit(url).netloc}"
            if CHECK_CATCHALL:
                if host not in host_cache:
                    async with probe_sem:
                        host_cache[host] = await probe_host(session, host)
                if host_cache[host] == "catchall":
                    return bad("bad-host(catchall)")

            data, status, ctype = await get_bytes(session, url)
            if not data:
                return bad(f"empty/status-{status}")
            text_head = data[:500].decode("utf-8", "replace")
            is_mpd = ("<MPD" in text_head or "dash+xml" in ctype.lower()) and "<Representation" in text_head
            if is_mpd:
                res.update(ok=True, latency=round((time.monotonic() - t0) * 1000), reason="dash-manifest")
                return res

            if is_playlist(data):
                variant = pick_variant(data, url)
                if variant:
                    d2, _, _ = await get_bytes(session, variant)
                    if not d2 or not is_playlist(d2):
                        return bad("master variant failed")
                    data, url = d2, variant
                # CDN 链式 playlist 允许跟几层，但最终必须落到媒体分片
                depth = 0
                seg, seg_ct = b"", ""
                while is_playlist(data) and depth < PLAYLIST_MAX_DEPTH:
                    segs = parse_urls(data, url)
                    if not segs:
                        return bad("playlist no segment")
                    nxt = segs[0]
                    d3, st3, c3 = await get_bytes(session, nxt, SDT_SAMPLE if SDT_ENABLED else 262144)
                    depth += 1
                    if not d3 or st3 not in (200, 206):
                        return bad(f"segment-{st3}")
                    seg, seg_ct = d3, c3
                    if is_playlist(d3) and depth < PLAYLIST_MAX_DEPTH:
                        url = nxt
                        data = d3
                        continue
                    break
                if is_playlist(seg):
                    return bad(f"playlist-loop({depth})")
                if len(seg) < MIN_SEG_BYTES:
                    return bad(f"segment-too-small({len(seg)}b)")
                if not is_media_bytes(seg, seg_ct):
                    return bad(f"segment-not-media({seg_ct[:20]})")
                res["fp"] = hashlib.sha1(seg[:8192]).hexdigest()
                if SDT_ENABLED and len(seg) >= 200_000:
                    sdt = sdt_service_name(seg)
                    if sdt:
                        res["sdt"] = f"{sdt[0]}/{sdt[1]}"
            else:
                head = data[:16]
                html = b"<html" in data[:64].lower() or b"<!doctype" in data[:64].lower()
                looks_media = (head[:1] == TS_SYNC or b"ftyp" in head or b"moov" in head or b"FLV" == data[:3]
                               or "video" in ctype.lower() or "mpegurl" in ctype.lower()
                               or "octet-stream" in ctype.lower() or "dash" in ctype.lower())
                if html or not looks_media:
                    return bad(f"not-media({ctype[:24]})")
                res["fp"] = hashlib.sha1(data[:8192]).hexdigest()

            res.update(ok=True, latency=round((time.monotonic() - t0) * 1000), reason="ok")
            return res
        except asyncio.TimeoutError:
            return bad("timeout")
        except Exception as e:
            return bad(type(e).__name__)


def mark_shared_streams(path):
    """收尾：不同频道名命中同一段分片字节，说明这些台其实是同一路流，全部降为不可用。"""
    if not os.path.exists(path):
        return 0
    rows = []
    for ln in open(path, encoding="utf-8"):
        ln = ln.strip()
        if ln:
            try:
                rows.append(json.loads(ln))
            except Exception:
                pass
    groups = {}
    for r in rows:
        if r.get("ok") and r.get("fp"):
            groups.setdefault(r["fp"], []).append(r)
    dup = {}
    flipped = 0
    for fp, items in groups.items():
        keys = {json.dumps(r.get("key"), ensure_ascii=False) for r in items}
        if len(keys) < 2:
            continue
        dup[fp] = [{"key": r.get("key"), "url": r["url"]} for r in items]
        for r in items:
            if r.get("ok"):
                r["ok"] = False
                r["reason"] = f"shared-stream({len(keys)}ch)"
                flipped += 1
    if flipped:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
        json.dump(dup, open(DUP_REPORT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return flipped


async def main():
    channels = json.load(open(os.path.join(WORK, "channels_raw.json"), encoding="utf-8"))
    urls = []
    for ch in channels:
        for s in ch["sources"]:
            urls.append((ch["key"], s["url"]))
    only = os.environ.get("VAL_URLS")
    if only:
        wanted = set(json.load(open(only, encoding="utf-8")))
        urls = [(k, u) for k, u in urls if u in wanted]
    regions = os.environ.get("VAL_REGIONS")
    if regions:
        want = set(x.strip() for x in regions.split(",") if x.strip())
        urls = [(k, u) for k, u in urls if k[0] in want]
    print(f"[validate] {len(urls)} urls, concurrency={CONCURRENCY}", flush=True)

    done = set()
    if os.path.exists(RESULT):
        for ln in open(RESULT, encoding="utf-8"):
            try:
                done.add(json.loads(ln)["url"])
            except Exception:
                pass
    print(f"[validate] resume: {len(done)} already checked", flush=True)

    timeout = aiohttp.ClientTimeout(connect=TIMEOUT_CONNECT, sock_connect=TIMEOUT_CONNECT,
                                    sock_read=TIMEOUT_READ, total=30)
    connector = aiohttp.TCPConnector(limit=CONCURRENCY + 20, ttl_dns_cache=600,
                                     ssl=False, force_close=False)
    sem = asyncio.Semaphore(CONCURRENCY)
    probe_sem = asyncio.Semaphore(PROBE_CONC)
    host_cache = {}
    ok = fail = 0
    state = {"n": 0}

    async def worker(session, sem, key, url, f):
        nonlocal ok, fail
        r = await check(session, url, sem, host_cache, probe_sem)
        f.write(json.dumps({"url": url, "key": key, "ok": r["ok"], "latency": r["latency"],
                            "reason": r["reason"], "fp": r["fp"], "sdt": r["sdt"]},
                           ensure_ascii=False) + "\n")
        state["n"] += 1
        if state["n"] % 200 == 0:
            f.flush()
        if r["ok"]:
            ok += 1
        else:
            fail += 1
        if state["n"] % 500 == 0:
            print(f"  checked {state['n']}/{len(pending)} ok={ok} fail={fail}", flush=True)

    print(f"[validate] mode={MODE} trust_env={MODE == 'proxy'} catchall={CHECK_CATCHALL} "
          f"sdt={SDT_ENABLED} min_seg={MIN_SEG_BYTES}", flush=True)
    async with aiohttp.ClientSession(connector=connector, timeout=timeout,
                                     headers={"User-Agent": UA}, trust_env=(MODE == "proxy")) as session:
        pending = [(k, u) for k, u in urls if u not in done]
        with open(RESULT, "a", encoding="utf-8") as f:
            await asyncio.gather(*[worker(session, sem, k, u, f) for k, u in pending],
                                 return_exceptions=True)

    flipped = mark_shared_streams(RESULT)
    stats = {"ok": ok - flipped, "fail": fail + flipped, "shared_stream": flipped,
             "hosts_probed": len(host_cache),
             "catchall_hosts": sum(1 for v in host_cache.values() if v == "catchall")}
    try:
        rows = [json.loads(l) for l in open(RESULT, encoding="utf-8") if l.strip()]
        reasons = {}
        for r in rows:
            if not r.get("ok"):
                k = re.sub(r"\(.*", "", r.get("reason") or "?")
                reasons[k] = reasons.get(k, 0) + 1
        stats["fail_reasons"] = dict(sorted(reasons.items(), key=lambda kv: -kv[1]))
        stats["sdt_generic"] = sum(1 for r in rows
                                   if (r.get("sdt") or "").split("/")[0].lower() in ("ffmpeg", "service01", "unknown"))
    except Exception:
        pass
    json.dump(stats, open(STATS, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"[validate] done ok={ok - flipped} fail={fail + flipped} shared_stream={flipped}", flush=True)
    print(f"[validate] fail reasons: {stats.get('fail_reasons')}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())