#!/usr/bin/env python3
"""并发验证链路：连接/读取超时；HLS 需取到 playlist + 真实视频分片。

除了"能不能连上"，还要识别把非视频流伪装成直播的源：
  * bad-host(same-as-default)  真实频道的分片指纹与随机路径的兜底流一致
                      （废弃/未配置的转发面板，频道名只是装饰，所有台实际是同一路兜底流）
  * playlist-loop     分片位置反复返回 playlist，永远拿不到媒体
  * segment-too-small 分片只有几百字节（占位页/错误页冒充 .ts）
  * segment-not-media 分片既不是 MPEG-TS/fMP4，也不是音频
  * shared-stream     不同频道名指向同一路流（分片内容指纹相同）
"""
import asyncio, hashlib, json, os, re, sys, time, uuid
import aiohttp
from urllib.parse import urljoin, urlsplit

WORK = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(WORK)
sys.path.insert(0, WORK)
from cn_groups import MUST_ALL  # noqa: E402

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
# 必保频道定向实测：只测央视/省级卫视的线路，让 baseline 模式也能拿到真实覆盖，
# 成本约 300 条，几分钟内跑完，不必全量验证 6000+ 条
PRIORITY_ONLY = os.environ.get("VAL_PRIORITY_ONLY", "0") == "1"
PRIORITY_MAX_PER_CH = int(os.environ.get("VAL_PRIORITY_MAX_PER_CH", "6"))
# 直播清单里出现 ENDLIST / PLAYLIST-TYPE:VOD，说明是点播文件（短视频/回放/切片），
# 能播但不是台——这类地址是「播出来不是这个台」的头号来源
REJECT_VOD = os.environ.get("VAL_REJECT_VOD", "1") != "0"
# 分片顺序：直播 playlist 的第一个分片常常已过期（面板缓存住了旧清单），末分片才是当前位置
SEG_LAST_FIRST = os.environ.get("VAL_SEG_LAST_FIRST", "1") != "0"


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
    """随便请求一个不存在的文件名，看它是否回吐兜底流。返回 (判定, 兜底流的指纹)。

    只有拿到指纹才能真正判断：很多站点对未知路径返回默认 playlist，但真实频道各有各的流。
    """
    try:
        data, status, _ = await get_bytes(session, f"{host}/__vl{uuid.uuid4().hex[:12]}.m3u8", 65536)
        if status == 200 and data and is_playlist(data):
            segs = parse_urls(data, f"{host}/")
            fp = None
            for seg in (segs[-1:] + segs[:1]) if segs else []:
                try:
                    d, st, _ = await get_bytes(session, seg, 16384)
                    if d and st in (200, 206) and len(d) >= 1024:
                        fp = hashlib.sha1(d[:8192]).hexdigest()
                        break
                except Exception:
                    continue
            # 拿不到兜底流指纹就没有决定性证据：不能据此判死整台主机
            # （很多正常站点对随机路径也回吐默认 playlist，但真实频道各有各的流）
            if fp:
                return "catchall", fp
        if status == 200 and data and b"<html" in data[:64].lower():
            return "html-index", None
    except Exception:
        return None, None
    return None, None


async def check(session, url, sem, host_cache, probe_sem):
    async with sem:
        t0 = time.monotonic()  # 计时从真正获得并发槽位开始，排除排队等待
        res = {"ok": False, "latency": 0, "reason": "", "fp": None, "sdt": None}

        def bad(reason):
            res["reason"] = reason
            return res

        try:
            host = f"{urlsplit(url).scheme}://{urlsplit(url).netloc}"
            host_kind = host_fp = None
            if CHECK_CATCHALL:
                if host not in host_cache:
                    async with probe_sem:
                        host_cache[host] = await probe_host(session, host)
                host_kind, host_fp = host_cache.get(host, (None, None))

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
                    if REJECT_VOD:
                        low = data.upper()
                        if b"#EXT-X-ENDLIST" in low or b"PLAYLIST-TYPE:VOD" in low:
                            return bad("vod-not-live")   # 点播/切片/回放，不是电视台直播
                    segs = parse_urls(data, url)
                    if not segs:
                        return bad("playlist no segment")
                    seg, seg_ct, st3 = b"", "", None
                    for nxt in ((segs[-1:] + segs[:1]) if SEG_LAST_FIRST else segs[:1]):
                        d3, st3, c3 = await get_bytes(session, nxt, SDT_SAMPLE if SDT_ENABLED else 262144)
                        if d3 and st3 in (200, 206):
                            seg, seg_ct = d3, c3
                            url = nxt
                            break
                    depth += 1
                    if not seg:
                        return bad(f"segment-{st3}")
                    if is_playlist(seg) and depth < PLAYLIST_MAX_DEPTH:
                        data = seg
                        continue
                    break
                if is_playlist(seg):
                    return bad(f"playlist-loop({depth})")
                if len(seg) < MIN_SEG_BYTES:
                    return bad(f"segment-too-small({len(seg)}b)")
                if not is_media_bytes(seg, seg_ct):
                    return bad(f"segment-not-media({seg_ct[:20]})")
                res["fp"] = hashlib.sha1(seg[:8192]).hexdigest()
                if host_kind == "catchall" and host_fp and res["fp"] == host_fp:
                    return bad("bad-host(same-as-default)")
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


def mark_shared_streams(path, start=0):
    """收尾：不同频道名命中同一段分片字节，说明这些台其实是同一路流。

    以前的做法是不管三七二十一全部判死，结果是「一个错标的源把两个台都带走」。
    现在先看身份证据：URL 自带台号且与台名一致的（identity=agree）优先保留，
    其余判死；一条 agree 都没有时才退回全判死（此时确实无法判断谁对）。

    start 是本轮写入结果在文件中的起始行号：诊断只基于本轮结果，
    避免本地重复运行（RESULT 追加模式）时历史记录污染判断和统计。
    """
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
    for r in rows[start:]:
        if r.get("ok") and r.get("fp"):
            groups.setdefault(r["fp"], []).append(r)
    dup = {}
    flipped = 0
    for fp, items in groups.items():
        keys = {json.dumps(r.get("key"), ensure_ascii=False) for r in items}
        if len(keys) < 2:
            continue
        agree = [r for r in items if r.get("identity") == "agree"]
        keep = agree[0] if agree else None
        dup[fp] = [{"key": r.get("key"), "url": r["url"], "identity": r.get("identity"),
                    "kept": r is keep} for r in items]
        for r in items:
            if r is keep or not r.get("ok"):
                continue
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
    ident = {}
    for ch in channels:
        for s in ch["sources"]:
            urls.append((ch["key"], s["url"]))
            ident[s["url"]] = s.get("identity", "unknown")
    only = os.environ.get("VAL_URLS")
    if only:
        wanted = set(json.load(open(only, encoding="utf-8")))
        urls = [(k, u) for k, u in urls if u in wanted]
    regions = os.environ.get("VAL_REGIONS")
    if regions:
        want = set(x.strip() for x in regions.split(",") if x.strip())
        urls = [(k, u) for k, u in urls if k[0] in want]
    if PRIORITY_ONLY:
        # 只测必保频道（央视 + 省级卫视），每台最多 N 条：让 baseline 模式也能拿到真实覆盖
        per = {}
        picked = []
        for k, u in urls:
            canon = k[1]
            if canon not in MUST_ALL:
                continue
            if per.get(canon, 0) >= PRIORITY_MAX_PER_CH:
                continue
            per[canon] = per.get(canon, 0) + 1
            picked.append((k, u))
        print(f"[validate] priority-only: {len(per)}/{len(MUST_ALL)} 个必保频道，{len(picked)} 条线路",
              flush=True)
        urls = picked
    # 已被 audit_hosts.py 判定为通配回吐的主机直接跳过：finalize 也会剔除它们，
    # 没必要再花探测流量与主机随机路径探针
    blocked = set()
    bp = os.environ.get("BLOCKED_HOSTS_FILE") or os.path.join(ROOT_DIR, "blocked_hosts.json")
    if os.path.exists(bp):
        try:
            blocked = {h.lower() for h, why in (json.load(open(bp, encoding="utf-8")).get("hosts") or {}).items() if why}
        except Exception:
            pass
    if blocked:
        before = len(urls)
        urls = [(k, u) for k, u in urls
                if urlsplit(u).netloc.lower() not in blocked]
        print(f"[validate] skip {before - len(urls)} urls on {len(blocked)} blocked hosts", flush=True)
    print(f"[validate] {len(urls)} urls, concurrency={CONCURRENCY}", flush=True)

    start = 0
    done = set()
    if os.path.exists(RESULT):
        for ln in open(RESULT, encoding="utf-8"):
            if ln.strip():
                start += 1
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
                            "reason": r["reason"], "fp": r["fp"], "sdt": r["sdt"],
                            "identity": ident.get(url, "unknown")},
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

    flipped = mark_shared_streams(RESULT, start)
    stats = {"ok": ok - flipped, "fail": fail + flipped, "shared_stream": flipped,
             "hosts_probed": len(host_cache),
             "catchall_hosts": sum(1 for v in host_cache.values() if v and v[0] == "catchall"),
             "priority_only": PRIORITY_ONLY}
    try:
        with open(RESULT, encoding="utf-8") as f:
            rows = [json.loads(l) for l in list(f)[start:] if l.strip()]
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