#!/usr/bin/env python3
"""
AutoConnector — proxy web page builder.

Collects public MTProto proxies from the sources in sources.txt, checks every
one with a real MTProto handshake (the proxy must relay a request to Telegram
and return a valid resPQ), ranks them by stability and speed, and writes:

    <out>/index.html     the page (Persian, RTL, one-tap "connect" buttons)
    <out>/proxies.json   ranked list the page reads
    <out>/proxies.txt    tg:// links of every live proxy, best first

Needs Python 3 and `pip install cryptography`. Runs the same way in GitHub
Actions (-> GitHub Pages) and on your own server (cron).

    python3 web/build_site.py --out site
    python3 web/build_site.py --out /var/www/html/proxy --top 300

NOTE: latency is measured from the machine that runs this script. The page
has a "test from my device" button that re-ranks the list from the visitor's
own network.
"""
import argparse, asyncio, hashlib, html, json, re, shutil, ssl, statistics, sys, time
import urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

RE_LINK = re.compile(r'(?:tg://proxy|https?://t\.me/proxy)\?[^\s"\'<>]+', re.I)
RE_BARE = re.compile(r'\b([a-z0-9][a-z0-9.\-]*\.[a-z0-9\-]+|\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5}):'
                     r'((?:ee|dd)?[0-9a-fA-F]{32,}|[A-Za-z0-9_\-]{22,}={0,2})\b', re.I)
RE_SECRET = re.compile(r'^[A-Za-z0-9_\-+/=]{16,}$')
RE_HOST = re.compile(r'^[a-z0-9.\-]{3,253}$')


# ---------------------------------------------------------------- collect --
def fetch(url, timeout=20):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
        with urllib.request.urlopen(req, timeout=timeout,
                                    context=ssl.create_default_context()) as r:
            return r.read(8_000_000).decode("utf-8", "ignore")
    except Exception as e:
        print(f"  skip {url}: {e.__class__.__name__}", file=sys.stderr)
        return ""


def norm(host, port, secret):
    host = (host or "").strip().lower().rstrip(".")
    secret = (secret or "").strip()
    try:
        port = int(port)
    except (TypeError, ValueError):
        return None
    if not (RE_HOST.match(host) and 1 <= port <= 65535 and RE_SECRET.match(secret)):
        return None
    return host, port, secret


def parse(text):
    out = []
    # JSON APIs, e.g. mtpro.xyz -> [{"host":..,"port":..,"secret":..}, ...]
    s = text.lstrip()
    if s[:1] in "[{":
        try:
            data = json.loads(s)
            items = data if isinstance(data, list) else data.get("proxies") or data.get("data") or []
            for it in items:
                if isinstance(it, dict):
                    p = norm(it.get("host") or it.get("server") or it.get("ip"),
                             it.get("port"), it.get("secret"))
                    if p:
                        out.append(p)
        except Exception:
            pass
    text = html.unescape(text)
    for link in RE_LINK.findall(text):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)
        p = norm(q.get("server", [""])[0], q.get("port", [""])[0], q.get("secret", [""])[0])
        if p:
            out.append(p)
    for host, port, secret in RE_BARE.findall(text):
        p = norm(host, port, secret)
        if p:
            out.append(p)
    return out


RE_STAMP = re.compile(r"(?:latest|last)\s+update[d]?\s*:?\s*(\d{4}-\d{2}-\d{2})", re.I)
MAX_SOURCE_AGE_DAYS = 7


def stale_days(text):
    """Days since the source says it was last updated (None if it doesn't say)."""
    m = RE_STAMP.search(text[:2000])
    if not m:
        return None
    try:
        import datetime
        return (datetime.date.today() - datetime.date.fromisoformat(m.group(1))).days
    except ValueError:
        return None


def collect(sources):
    """Returns (proxies, stats). Sources that are down, empty or abandoned
    (their own header says last update > 7 days ago) are skipped and counted."""
    seen, proxies, dead = set(), [], []
    with ThreadPoolExecutor(max_workers=16) as ex:
        for url, text in zip(sources, ex.map(fetch, sources)):
            if not text:
                dead.append(url)
                continue
            age = stale_days(text)
            if age is not None and age > MAX_SOURCE_AGE_DAYS:
                print(f"  STALE {url}: last updated {age} days ago — ignored", file=sys.stderr)
                dead.append(url)
                continue
            n0 = len(proxies)
            for p in parse(text):
                if p not in seen:
                    seen.add(p)
                    proxies.append(p)
            print(f"  {url}: +{len(proxies) - n0}", file=sys.stderr)
            if len(proxies) == n0:
                dead.append(url)
    stats = {"total": len(sources), "ok": len(sources) - len(dead)}
    print(f"sources: {stats['ok']}/{stats['total']} usable; dead/stale/empty: {len(dead)}", file=sys.stderr)
    for u in dead:
        print(f"  DEAD {u}", file=sys.stderr)
    return proxies, stats


# ----------------------------------------------------------------- safety --
IRAN_LISTS = [
    "https://raw.githubusercontent.com/ipverse/rir-ip/master/country/ir/ipv4-aggregated.txt",
    "https://www.ipdeny.com/ipblocks/data/aggregated/ir-aggregated.zone",
]


def load_iran_nets():
    """Iranian IPv4 ranges (RIR delegations). Refuses to continue without them."""
    import bisect, ipaddress
    nets = set()
    for url in IRAN_LISTS:
        for line in fetch(url).splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                try:
                    nets.add(ipaddress.ip_network(line, strict=False))
                except ValueError:
                    pass
    if len(nets) < 500:
        sys.exit(f"Iran IP list unavailable ({len(nets)} ranges) — keeping the previous page")
    spans = sorted((int(n.network_address), int(n.broadcast_address)) for n in nets if n.version == 4)
    starts = [a for a, _ in spans]

    def is_iran(ip):
        x = int(ip)
        i = bisect.bisect_right(starts, x) - 1
        return i >= 0 and spans[i][0] <= x <= spans[i][1]
    print(f"Iran ranges loaded: {len(spans)}", file=sys.stderr)
    return is_iran


async def resolve_all(hosts, concurrency=100, timeout=6.0):
    """host -> list of IPv4/IPv6 addresses (empty if it does not resolve)."""
    import ipaddress, socket
    loop, sem, out = asyncio.get_running_loop(), asyncio.Semaphore(concurrency), {}

    async def one(h):
        try:
            out[h] = [ipaddress.ip_address(h)]
            return
        except ValueError:
            pass
        async with sem:
            try:
                infos = await asyncio.wait_for(loop.getaddrinfo(h, 443, type=socket.SOCK_STREAM), timeout)
                out[h] = list({ipaddress.ip_address(i[4][0].split("%")[0]) for i in infos})
            except Exception:
                out[h] = []
    await asyncio.gather(*(one(h) for h in hosts))
    return out


def safety_filter(proxies):
    """Drop proxies whose server is inside Iran, private/reserved, or unresolvable.
    Message content is encrypted by Telegram (MTProto) end to end between the
    app and Telegram's servers, so no proxy can read it; what a proxy CAN see is
    the user's IP, timing and traffic volume. A server inside Iran keeps those
    records inside Iran, so such servers are removed."""
    is_iran = load_iran_nets()
    hosts = list(dict.fromkeys(h for h, _, _ in proxies))
    print(f"resolving {len(hosts)} hosts…", file=sys.stderr)
    addrs = asyncio.run(resolve_all(hosts))
    kept, why = [], {"iran": 0, "private": 0, "unresolved": 0}
    for p in proxies:
        ips = addrs.get(p[0]) or []
        if not ips:
            why["unresolved"] += 1
        elif any(not ip.is_global for ip in ips):
            why["private"] += 1
        elif any(ip.version == 4 and is_iran(ip) for ip in ips):
            why["iran"] += 1
        else:
            kept.append(p)
    print(f"safety filter: kept {len(kept)}, removed iran={why['iran']} "
          f"private={why['private']} unresolved={why['unresolved']}", file=sys.stderr)
    return kept, why


# ------------------------------------------------------------------ check --
async def check_all(proxies, rounds, timeout, concurrency):
    """MTProto resPQ checks with a second chance for transient first failures.

    Unlike the previous implementation, a single first-round timeout does
    not permanently exclude an otherwise usable proxy from this scan.
    Every proxy that ever succeeds gets at least `rounds` total probes.
    """
    from mtproto_check import check
    sem = asyncio.Semaphore(concurrency)
    results = {p: [] for p in proxies}

    async def one(p):
        async with sem:
            results[p].append(await check(p[0], p[1], p[2], timeout))

    await asyncio.gather(*(one(p) for p in proxies))
    missed = [p for p in proxies if results[p][0] is None]
    print(f"  first check: {len(proxies) - len(missed)} / {len(proxies)} answered", file=sys.stderr)
    if missed:
        # Brief pause before retrying to reduce false negatives from bursts.
        await asyncio.sleep(0.35)
        await asyncio.gather(*(one(p) for p in missed))
    live = [p for p in proxies if any(x is not None for x in results[p])]
    print(f"  after retry: {len(live)} / {len(proxies)} answered real MTProto", file=sys.stderr)
    for r in range(max(0, rounds - 1)):
        await asyncio.sleep(0.25)
        # Give everyone at least three attempts, including those that needed
        # the rescue retry; extra attempts reveal unstable proxies.
        active = [p for p in live if len(results[p]) < rounds]
        if not active:
            break
        await asyncio.gather(*(one(p) for p in active))
    return results


# ------------------------------------------------------------------ build --
def kind(secret):
    from mtproto_check import secret_hex
    s = secret_hex(secret) or ""
    if s.startswith("ee") and len(s) > 34:
        return "faketls"
    if s.startswith("dd"):
        return "secure"
    return "classic"


def history_key(proxy):
    """No raw secrets are placed in historical measurement caches."""
    return hashlib.sha256(("\\0".join(map(str, proxy))).encode()).hexdigest()


def load_history(path):
    if not path or not path.is_file():
        return {}
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(content, dict) or content.get("version") != 1:
            return {}
        return content.get("proxies", {}) if isinstance(content.get("proxies"), dict) else {}
    except (OSError, ValueError):
        return {}


def build(proxies, results, rounds, top, history=None, ir=None):
    """Rank using verified MTProto latency, repeatability and recent history.

    Measurements come from the build runner's network (NOT the visitor's).
    The resulting score is lower-is-better, and is never download bandwidth.
    """
    history = history if history is not None else {}
    live, now = [], int(time.time())
    type_penalty = {"faketls": 0, "secure": 90, "classic": 160}
    for host, port, secret in proxies:
        pkey = (host, port, secret)
        samples = results.get(pkey) or []
        if not samples:
            continue
        valid = [float(x) for x in samples if x is not None and x >= 0]
        previous = history.get(history_key(pkey), {})
        past = previous.get("runs", []) if isinstance(previous, dict) else []
        past = [r for r in past[-8:] if isinstance(r, dict) and
                0 <= now - int(r.get("t", 0)) < 7 * 86400]
        previous_medians = [float(r["ms"]) for r in past
                            if isinstance(r.get("ms"), (int, float)) and r["ms"] > 0]
        median = statistics.median(valid) if valid else None
        jitter = statistics.pstdev(valid) if len(valid) > 1 else 0
        # Recent runs have less weight than today's multiple attempts;
        # historical checks reduce the impact of single-run good luck.
        past_ok = sum(float(r.get("ok", 0)) * (0.8 ** i)
                      for i, r in enumerate(reversed(past)))
        past_tries = sum(float(r.get("tries", 0)) * (0.8 ** i)
                         for i, r in enumerate(reversed(past)))
        weighted_ok = 3 * len(valid) + past_ok
        weighted_tries = 3 * len(samples) + past_tries
        reliability = min(1, weighted_ok / max(weighted_tries, 1))
        obs = {"t": now, "ok": len(valid), "tries": len(samples),
               "ms": round(median) if median is not None else None}
        history[history_key(pkey)] = {"runs": (past + [obs])[-8:]}
        if not valid:
            continue  # no verified resPQ on the latest scan => not in catalog
        historical_latency = (statistics.median(previous_medians[-5:])
                              if previous_medians else median)
        effective_latency = 0.8 * median + 0.2 * historical_latency
        worst = max(valid)
        kind_name = kind(secret)
        # Penalize flapping and tail latency more than isolated low ping.
        quality_score = (effective_latency + 0.25 * max(0, worst - median) +
                         0.35 * jitter + (1 - reliability) * 1400 +
                         type_penalty[kind_name])
        q = urllib.parse.urlencode({"server": host, "port": port, "secret": secret})
        live.append({
            "host": host, "port": port, "secret": secret, "type": kind_name,
            "ms": round(median), "jitter": round(jitter),
            "ok": len(valid), "tries": len(samples),
            "stability": round(reliability * 100),
            "samples": int(3 * len(samples) + round(past_tries)),
            "score": round(quality_score, 1), "verified_at": now,
            "tg": f"tg://proxy?{q}", "tme": f"https://t.me/proxy?{q}",
        })
    # Old cache entries expire; preserve only the last week of observations.
    history_copy = {k: v for k, v in history.items() if isinstance(v, dict)
                    and any(0 <= now - int(r.get("t", 0)) < 7 * 86400
                            for r in v.get("runs", []) if isinstance(r, dict))}
    history.clear()
    history.update(history_copy)
    ir = ir or {}
    for p in live:                       # reachable from an Iranian node first, known-unreachable last
        p["ir"] = ir.get(f"{p['host']}:{p['port']}")
        if p["ir"] is None:
            del p["ir"]
    irg = lambda p: 0 if p.get("ir") is True else 2 if p.get("ir") is False else 1
    live.sort(key=lambda p: (irg(p), p["score"], -p["stability"], p["ms"]))
    # Diversify host:port combinations to avoid one overloaded operator
    # dominating the initial visible choices.
    per_ep, per_op, ranked = {}, {}, []
    for p in live:
        k, o = (p["host"], p["port"]), operator(p["host"])
        if per_ep.get(k, 0) >= 2 or per_op.get(o, 0) >= MAX_PER_OPERATOR:
            continue
        per_ep[k] = per_ep.get(k, 0) + 1
        per_op[o] = per_op.get(o, 0) + 1
        p["op"] = o
        ranked.append(p)
    return ranked[:top], live


MAX_PER_OPERATOR = 6


def operator(host):
    """Same owner heuristic the page uses: the /24 for IPs, else the registrable domain."""
    if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", host):
        return ".".join(host.split(".")[:3]) + ".0/24"
    a = host.split(".")
    n = 3 if len(a) >= 3 and len(a[-1]) == 2 and a[-2] in ("co", "com", "org", "net", "ac", "gov", "edu") else 2
    return ".".join(a[-n:])


# ---- optional TCP check from Iranian vantage points (check-host.net) --------
CHECK_HOST = "https://check-host.net"


def _ch(path):
    req = urllib.request.Request(CHECK_HOST + path, headers={
        "Accept": "application/json", "User-Agent": "autoconnector-proxy-site"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def iran_check(hostports, cache_path, limit=50, ttl=3 * 3600, workers=4):
    """TCP-connect each host:port from Iranian check-host nodes. Returns {hostport: True|False}.

    Results are cached for `ttl`; at most `limit` new checks per run, and the
    whole step stops at the first HTTP error (rate limit) so it can never hurt the build.
    """
    now, cache = time.time(), {}
    try:
        cache = json.loads(Path(cache_path).read_text())
    except Exception:
        pass
    cache = {k: v for k, v in cache.items() if now - v.get("t", 0) < ttl}
    todo = [h for h in hostports if h not in cache][:limit]
    stop = []
    try:
        nodes = [n for n in _ch("/nodes/hosts").get("nodes", {}) if n.startswith("ir")][:3]
    except Exception as e:
        print(f"iran check unavailable: {e}", file=sys.stderr)
        nodes = []
    if nodes and todo:
        def one(hp):
            if stop:
                return
            try:
                q = urllib.parse.urlencode([("host", hp)] + [("node", n) for n in nodes])
                rid = _ch("/check-tcp?" + q)["request_id"]
                res = {}
                for _ in range(6):
                    time.sleep(2.5)
                    res = _ch("/check-result/" + rid)
                    if res and all(v is not None for v in res.values()):
                        break
                if not res or any(v is None for v in res.values()):
                    return                              # unfinished: don't guess
                ok = any(isinstance(v, list) and v and isinstance(v[0], dict) and "time" in v[0]
                         for v in res.values())
                cache[hp] = {"ok": ok, "t": now}
            except Exception as e:
                stop.append(str(e))
        with ThreadPoolExecutor(workers) as ex:
            list(ex.map(one, todo))
        if stop:
            print(f"iran check stopped early: {stop[0]}", file=sys.stderr)
    try:
        Path(cache_path).parent.mkdir(parents=True, exist_ok=True)
        Path(cache_path).write_text(json.dumps(cache))
    except Exception:
        pass
    return {k: v["ok"] for k, v in cache.items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="site", help="output folder")
    ap.add_argument("--sources", default=str(HERE / "sources.txt"))
    ap.add_argument("--top", type=int, default=600, help="proxies shown on the page")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--timeout", type=float, default=6.0)
    ap.add_argument("--concurrency", type=int, default=300)
    ap.add_argument("--input", help="read proxies from a local file instead of the sources (testing)")
    ap.add_argument("--iran-cache", type=Path, help="enable TCP checks from Iranian nodes (check-host.net), cached here")
    ap.add_argument("--history", type=Path, help="optional rolling MTProto measurement cache")
    ap.add_argument("--prev", help="URL or folder of the previously published site; proxies not in it are tagged new")
    ap.add_argument("--recheck", action="store_true",
                    help="fast mode for frequent runs: re-check the proxies already in <out>/proxies.txt "
                         "(no collecting, no safety re-filter), keep the rest of the metadata")
    a = ap.parse_args()

    out = Path(a.out)
    old_meta, src_stats = {}, None
    if a.recheck:
        try:
            old_meta = json.loads((out / "proxies.json").read_text())
            proxies = list(dict.fromkeys(parse((out / "proxies.txt").read_text())))
            src_stats = old_meta.get("sources")
        except Exception as e:
            sys.exit(f"--recheck needs an earlier full run in {out}: {e}")
    elif a.input:
        proxies = list(dict.fromkeys(parse(Path(a.input).read_text("utf-8", "ignore"))))
    else:
        srcs = [l.strip() for l in Path(a.sources).read_text().splitlines()
                if l.strip() and not l.lstrip().startswith("#")]
        print(f"fetching {len(srcs)} sources…", file=sys.stderr)
        proxies, src_stats = collect(srcs)
    collected = old_meta.get("collected", len(proxies)) if a.recheck else len(proxies)
    print(f"{'re-checking' if a.recheck else 'collected'} {len(proxies)} unique proxies", file=sys.stderr)
    if len(proxies) < 5:
        sys.exit("too few proxies — keeping the previous page")

    if a.recheck:
        removed = old_meta.get("removed")       # already filtered by the last full run
    else:
        proxies, removed = safety_filter(proxies)
    if len(proxies) < 5:
        sys.exit("too few proxies left after the safety filter — keeping the previous page")

    prev = set()
    if a.prev:
        src = a.prev.rstrip("/") + "/proxies.txt"
        text = fetch(src) if src.startswith("http") else (Path(src).read_text() if Path(src).exists() else "")
        prev = set(parse(text))
        print(f"previous list: {len(prev)} proxies", file=sys.stderr)
    print(f"handshake-checking {len(proxies)} proxies…", file=sys.stderr)
    results = asyncio.run(check_all(proxies, 2 if a.recheck else a.rounds, a.timeout, a.concurrency))
    history = load_history(a.history)
    ir = {}
    if a.iran_cache:
        import copy
        _, first = build(proxies, results, a.rounds, a.top, copy.deepcopy(history))
        hps = list(dict.fromkeys(f"{p['host']}:{p['port']}" for p in first))[:300]
        ir = iran_check(hps, a.iran_cache)
        print(f"iran check: {sum(1 for v in ir.values() if v)} reachable, "
              f"{sum(1 for v in ir.values() if not v)} unreachable, {len(ir)} known", file=sys.stderr)
    ranked, live = build(proxies, results, a.rounds, a.top, history, ir)
    if prev:
        for p in ranked:
            p["new"] = (p["host"], p["port"], p["secret"]) not in prev
    print(f"live: {len(live)}  on page: {len(ranked)}", file=sys.stderr)
    if not ranked:
        sys.exit("no live proxies — keeping the previous page")

    out.mkdir(parents=True, exist_ok=True)
    meta = {"updated": int(time.time()), "collected": collected,
            "checked": len(proxies), "live": len(live),
            "removed": removed, "sources": src_stats,
            "mode": "recheck" if a.recheck else "full", "iran_known": len(ir), "proxies": ranked}
    (out / "proxies.json").write_text(json.dumps(meta, ensure_ascii=False, separators=(",", ":")))
    (out / "proxies.txt").write_text("\n".join(p["tg"] for p in live) + "\n")
    if a.history:
        a.history.parent.mkdir(parents=True, exist_ok=True)
        a.history.write_text(json.dumps({"version": 1, "proxies": history},
                                        separators=(",", ":")), encoding="utf-8")
    shutil.copy(HERE / "index.html", out / "index.html")
    (out / ".nojekyll").write_text("")
    print(f"wrote {out}/index.html, proxies.json, proxies.txt", file=sys.stderr)


if __name__ == "__main__":
    main()
