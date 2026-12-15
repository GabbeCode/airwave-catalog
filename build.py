#!/usr/bin/env python3
"""
Airwave catalogue builder (runs nightly on GitHub Actions).

Builds a small, ready-made channel list for the Airwave Borderless TV & Radio app:

  out/v1/index.json.gz        countries with counts, TV categories, radio genres
  out/v1/tv.json.gz           every free TV channel, with an on-air status per stream
  out/v1/radio/<CC>.json.gz   radio stations per country (most played first)
  out/v1/radio-top.json.gz    top, trending and most-liked stations worldwide
  out/v1/report.csv           channel counts per country x category (TV and radio)
  out/v1/status.json          when and how the list was built

Sources: iptv-org (TV, https://github.com/iptv-org) and Radio Browser
(radio, https://www.radio-browser.info). Adult, closed and rights-blocked
channels are removed.

Usage:
  python build.py                       # full build (downloads + stream checks)
  python build.py --iptv-dir DIR        # use already downloaded iptv-org files
  python build.py --radio-file FILE     # use an already downloaded station list
  python build.py --skip-check          # no stream checks (status "unknown")
"""
import argparse
import asyncio
import csv
import gzip
import json
import os
import random
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone

IPTV = "https://iptv-org.github.io/api/"
RB_SERVERS = ["de1.api.radio-browser.info", "de2.api.radio-browser.info",
              "nl1.api.radio-browser.info", "at1.api.radio-browser.info",
              "fi1.api.radio-browser.info"]
UA = "AirwaveCatalog/1.0 (+https://github.com/GabbeCode/airwave-catalog)"

# On-air codes used in the files: 1 = answered (on air), 0 = no answer (off air),
# 2 = unknown or blocked for the checker's country (may still play elsewhere).
ON, OFF, UNKNOWN = 1, 0, 2


def iso(code):
    if not code:
        return None
    c = code.strip().upper()
    if c == "UK":
        c = "GB"
    return c if len(c) == 2 and c.isalpha() else None


def fetch_json(url, timeout=120):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            data = gzip.decompress(data)
    return json.loads(data)


def load_iptv(name, iptv_dir):
    if iptv_dir:
        with open(os.path.join(iptv_dir, name), encoding="utf-8") as f:
            return json.load(f)
    return fetch_json(IPTV + name)


def quality_rank(q):
    digits = "".join(ch for ch in (q or "") if ch.isdigit())
    return int(digits) if digits else 0


def is_hls(url):
    return ".m3u8" in url.lower().split("?")[0] or ".m3u8" in url.lower()


# ---------------------------------------------------------------- TV ----

def build_tv(iptv_dir):
    channels = load_iptv("channels.json", iptv_dir)
    streams = load_iptv("streams.json", iptv_dir)
    logos = load_iptv("logos.json", iptv_dir)
    blocklist = {b["channel"] for b in load_iptv("blocklist.json", iptv_dir)}
    categories = load_iptv("categories.json", iptv_dir)
    countries = load_iptv("countries.json", iptv_dir)

    by_id = {c["id"]: c for c in channels}

    # Best logo per channel: the channel's own (no feed) first, never SVG.
    logo = {}
    for l in logos:
        ch = l.get("channel")
        url = l.get("url") or ""
        if not ch or not url or (l.get("format") or "").upper() == "SVG" or url.lower().endswith(".svg"):
            continue
        if l.get("feed") is None or ch not in logo:
            logo[ch] = url

    grouped = defaultdict(list)
    for s in streams:
        if s.get("channel") and s.get("url"):
            grouped[s["channel"]].append(s)

    out = []
    for cid, ss in grouped.items():
        c = by_id.get(cid)
        if not c or c.get("is_nsfw") or c.get("closed") or cid in blocklist:
            continue
        seen, refs = set(), []
        for s in sorted(ss, key=lambda s: -quality_rank(s.get("quality"))):
            if s["url"] in seen:
                continue
            seen.add(s["url"])
            ref = {"u": s["url"]}
            if s.get("user_agent"):
                ref["a"] = s["user_agent"]
            if s.get("referrer"):
                ref["r"] = s["referrer"]
            if s.get("quality"):
                ref["q"] = s["quality"]
            refs.append(ref)
        ch = {"i": cid, "n": c["name"], "s": refs}
        cc = iso(c.get("country"))
        if cc:
            ch["c"] = cc
        if c.get("categories"):
            ch["g"] = c["categories"]
        if logo.get(cid):
            ch["l"] = logo[cid]
        if c.get("website"):
            ch["w"] = c["website"]
        out.append(ch)

    out.sort(key=lambda ch: ch["n"].lower())
    cat_names = {c["id"]: c["name"] for c in categories}
    country_names = {}
    for c in countries:
        code = iso(c.get("code"))
        if code:
            country_names[code] = (c.get("name") or code, c.get("flag") or "")
    return out, cat_names, country_names


async def check_streams(tv, concurrency=200, timeout=12):
    """Ask every stream once. HLS playlists must answer with #EXTM3U."""
    import aiohttp

    sem = asyncio.Semaphore(concurrency)
    t = aiohttp.ClientTimeout(total=timeout, connect=8)

    async def probe(session, ref):
        headers = {"User-Agent": ref.get("a") or "Mozilla/5.0 (Linux; Android 14) AirwaveCheck/1.0"}
        if ref.get("r"):
            headers["Referer"] = ref["r"]
        async with sem:
            try:
                async with session.get(ref["u"], headers=headers, allow_redirects=True, ssl=False) as r:
                    if r.status in (401, 403, 451):
                        return UNKNOWN          # often blocked for the checker's country only
                    if r.status >= 400:
                        return OFF
                    chunk = await r.content.read(4096)
                    if is_hls(ref["u"]) or b"#EXTM3U" in chunk[:64]:
                        return ON if b"#EXTM3U" in chunk else OFF
                    return ON if chunk else OFF
            except asyncio.TimeoutError:
                return OFF
            except Exception:
                return OFF

    connector = aiohttp.TCPConnector(limit=concurrency, ttl_dns_cache=300)
    async with aiohttp.ClientSession(timeout=t, connector=connector) as session:
        jobs = [(ch, ref) for ch in tv for ref in ch["s"]]
        results = await asyncio.gather(*(probe(session, ref) for _, ref in jobs))
    for (ch, ref), res in zip(jobs, results):
        ref["o"] = res


def finish_status(tv, checked):
    for ch in tv:
        if not checked:
            ch["on"] = UNKNOWN
            continue
        codes = [ref.get("o", UNKNOWN) for ref in ch["s"]]
        ch["on"] = ON if ON in codes else (UNKNOWN if UNKNOWN in codes else OFF)
        # Working streams first, so the app tries them first.
        order = {ON: 0, UNKNOWN: 1, OFF: 2}
        ch["s"].sort(key=lambda ref: order.get(ref.get("o", UNKNOWN), 1))


# ------------------------------------------------------------- Radio ----

def load_radio(radio_file):
    if radio_file:
        with open(radio_file, encoding="utf-8") as f:
            return json.load(f)
    servers = RB_SERVERS[:]
    random.shuffle(servers)
    last = None
    for s in servers:
        try:
            return fetch_json(f"https://{s}/json/stations?hidebroken=true&limit=200000", timeout=600)
        except Exception as e:  # try the next mirror
            last = e
    raise RuntimeError(f"Radio Browser unreachable: {last}")


def build_radio(stations):
    out, seen = [], set()
    for s in stations:
        url = (s.get("url_resolved") or s.get("url") or "").strip()
        if not url or url in seen or s.get("lastcheckok") == 0:
            continue
        seen.add(url)
        r = {"i": s["stationuuid"], "n": (s.get("name") or "").strip() or "Unnamed station", "u": url}
        cc = iso(s.get("countrycode"))
        if cc:
            r["c"] = cc
        tags = [t.strip() for t in (s.get("tags") or "").split(",") if t.strip()][:5]
        if tags:
            r["t"] = ",".join(tags)
        fav = s.get("favicon") or ""
        if fav.startswith("http"):
            r["l"] = fav
        if s.get("codec") and s["codec"].upper() != "UNKNOWN":
            r["k"] = s["codec"]
        if s.get("bitrate"):
            r["b"] = int(s["bitrate"])
        if s.get("hls") == 1:
            r["h"] = 1
        if s.get("homepage"):
            r["w"] = s["homepage"]
        if s.get("language"):
            r["g"] = s["language"]
        r["p"] = int(s.get("clickcount") or 0)
        r["v"] = int(s.get("votes") or 0)
        r["d"] = int(s.get("clicktrend") or 0)
        if s.get("geo_lat") is not None and s.get("geo_long") is not None:
            r["y"] = round(float(s["geo_lat"]), 3)
            r["x"] = round(float(s["geo_long"]), 3)
        out.append(r)
    out.sort(key=lambda r: -r["p"])
    return out


# ------------------------------------------------------------- Write ----

def write_gz(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with gzip.open(path, "wb", compresslevel=9) as f:
        f.write(raw)
    return len(raw), os.path.getsize(path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="out")
    ap.add_argument("--iptv-dir")
    ap.add_argument("--radio-file")
    ap.add_argument("--skip-check", action="store_true")
    a = ap.parse_args()

    started = time.time()
    tv, cat_names, country_names = build_tv(a.iptv_dir)
    print(f"TV channels: {len(tv)}", flush=True)

    checked = False
    if not a.skip_check:
        asyncio.run(check_streams(tv))
        checked = True
    finish_status(tv, checked)

    radio = build_radio(load_radio(a.radio_file))
    print(f"Radio stations: {len(radio)}", flush=True)

    v1 = os.path.join(a.out, "v1")
    sizes = {}
    sizes["tv"] = write_gz(os.path.join(v1, "tv.json.gz"), {"v": 1, "channels": tv})

    by_country = defaultdict(list)
    for r in radio:
        by_country[r.get("c") or "XX"].append(r)
    for cc, rows in by_country.items():
        write_gz(os.path.join(v1, "radio", f"{cc}.json.gz"), {"v": 1, "stations": rows})

    def slim(rows):
        return [{k: v for k, v in r.items() if k not in ("y", "x")} for r in rows]

    top = {
        "click": slim(radio[:300]),
        "trend": slim(sorted(radio, key=lambda r: -r["d"])[:200]),
        "votes": slim(sorted(radio, key=lambda r: -r["v"])[:200]),
    }
    write_gz(os.path.join(v1, "radio-top.json.gz"), {"v": 1, **top})

    # Counts
    tv_cnt, tv_on = Counter(), Counter()
    tv_cat = defaultdict(Counter)
    cat_total = Counter()
    for ch in tv:
        cc = ch.get("c") or "XX"
        tv_cnt[cc] += 1
        if ch["on"] == ON:
            tv_on[cc] += 1
        for g in ch.get("g", []):
            tv_cat[cc][g] += 1
            cat_total[g] += 1
    radio_cnt = Counter(r.get("c") or "XX" for r in radio)
    tag_cnt = Counter()
    for r in radio:
        for t in (r.get("t") or "").split(","):
            t = t.strip().lower()
            if 2 <= len(t) <= 24:
                tag_cnt[t] += 1

    all_cc = sorted(set(tv_cnt) | set(radio_cnt) - {"XX"})
    countries = []
    for cc in all_cc:
        if cc == "XX":
            continue
        name, flag = country_names.get(cc, (cc, ""))
        countries.append({"c": cc, "n": name, "f": flag, "tv": tv_cnt[cc], "on": tv_on[cc], "r": radio_cnt[cc]})
    countries.sort(key=lambda c: c["n"])

    cats = [{"id": cid, "n": cat_names.get(cid, cid.title()), "tv": n} for cid, n in cat_total.most_common()]
    tags = [{"n": t, "r": n} for t, n in tag_cnt.most_common(200) if n >= 30]

    generated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    index = {
        "v": 1,
        "generated": generated,
        "checked": checked,
        "tv": {"count": len(tv), "onAir": sum(tv_on.values())},
        "radio": {"count": len(radio), "countries": len(radio_cnt)},
        "countries": countries,
        "cats": cats,
        "tags": tags,
    }
    sizes["index"] = write_gz(os.path.join(v1, "index.json.gz"), index)

    # Report: country x category (TV) + radio, with totals
    cat_ids = [c["id"] for c in cats]
    with open(os.path.join(v1, "report.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Country code", "Country", "TV total", "TV on air"] +
                   [cat_names.get(c, c) for c in cat_ids] + ["Radio stations", "Grand total"])
        for c in countries:
            cc = c["c"]
            w.writerow([cc, c["n"], tv_cnt[cc], tv_on[cc]] + [tv_cat[cc][g] for g in cat_ids] +
                       [radio_cnt[cc], tv_cnt[cc] + radio_cnt[cc]])
        w.writerow(["", "All countries", len(tv), sum(tv_on.values())] + [cat_total[g] for g in cat_ids] +
                   [len(radio), len(tv) + len(radio)])

    status = {"generated": generated, "seconds": round(time.time() - started),
              "tv": len(tv), "tvOnAir": sum(tv_on.values()), "radio": len(radio),
              "checked": checked, "bytes": {k: {"json": v[0], "gzip": v[1]} for k, v in sizes.items()}}
    with open(os.path.join(v1, "status.json"), "w", encoding="utf-8") as f:
        json.dump(status, f, indent=2)
    print(json.dumps(status, indent=2))


if __name__ == "__main__":
    sys.exit(main())
