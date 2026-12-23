#!/usr/bin/env python3
"""Turn Serato crates (exported by serato_export.py) into Spotify playlists.

  .venv/bin/python scripts/spotify_playlist.py --list pop
  .venv/bin/python scripts/spotify_playlist.py "90s / 90s Pop" --dry-run
  .venv/bin/python scripts/spotify_playlist.py "90s / 90s Pop" "00s / 00s Pop"
  .venv/bin/python scripts/spotify_playlist.py --match pop --match edm --dry-run

Each crate becomes its own playlist (or one combined playlist with --name).
A report CSV per crate lands in data/spotify/ with every track's match status.
Search results are cached in data/spotify/cache.json so re-runs are fast.

Auth: set SPOTIFY_CLIENT_ID (from your app at developer.spotify.com).
Uses PKCE, so no client secret is needed. See scripts/SPOTIFY.md.
"""
import argparse
import csv
import json
import os
import re
import sys
import time
import unicodedata
from difflib import SequenceMatcher

import spotipy
from spotipy.oauth2 import SpotifyPKCE

DATA = os.path.join(os.path.dirname(__file__), "..", "data")
OUT = os.path.join(DATA, "spotify")
CACHE_FILE = os.path.join(OUT, "cache.json")
REDIRECT = os.environ.get("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback")
SCOPE = "playlist-modify-private playlist-modify-public"

# Words that mark a DJ-pool / file version rather than a different recording.
VERSION_WORDS = (
    r"clean|dirty|explicit|intro|outro|extended|ext|edit|quick ?hit|short|"
    r"radio|album|original|main|instrumental|inst|acapella|a capella|"
    r"hype|redrum|transition|snip|break|drop|mix(?:show)?|version|vocal|dub|"
    r"bpm|\d{2,3}"
)
VERSION_PAREN = re.compile(r"[\(\[][^\)\]]*\b(?:%s)\b[^\)\]]*[\)\]]" % VERSION_WORDS, re.I)
REMIX_PAREN = re.compile(r"[\(\[]([^\)\]]*\b(?:remix|rmx|bootleg|mashup|flip|rework|vip)\b[^\)\]]*)[\)\]]", re.I)
FEAT = re.compile(r"\s*[\(\[]?\b(?:feat|ft|featuring)\b\.?.*$", re.I)


def clean_title(title):
    """Return (base title, remix label or '')."""
    t = title or ""
    t = re.sub(r"^\s*\d{1,3}\s*[-.]\s*", "", t)          # "01 - Song"
    t = re.sub(r"\s+-\s+\d{2,3}\s*$", "", t)              # "Song - 107"
    t = re.sub(r"\s+\d{2,3}\s*(?:bpm)?\s*$", "", t, flags=re.I)
    remix = ""
    m = REMIX_PAREN.search(t)
    if m and not re.search(r"\b(?:original|album|extended)\s+mix\b", m.group(1), re.I):
        remix = m.group(1).strip()
    t = REMIX_PAREN.sub("", t)
    for _ in range(3):
        t = VERSION_PAREN.sub("", t)
    t = FEAT.sub("", t)
    t = re.sub(r"\s+-\s+(?:clean|dirty|intro|extended|edit|radio edit).*$", "", t, flags=re.I)
    t = re.sub(r"[\(\[]\s*(?:free|video|official video|hq|hd|dl|download|promo)?\s*[\)\]]", "", t, flags=re.I)
    t = re.sub(r"\s+(?:album|radio|single|original)\s+version\s*$", "", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip(" -_"), remix


def primary_artist(artist):
    a = artist or ""
    if a.strip().lower() in ("artist", "unknown", "unknown artist", "various", "various artists"):
        return ""
    a = re.split(r"\s+(?:feat\.?|ft\.?|featuring|vs\.?|x|y|&|and|with)\s+|,|/", a, flags=re.I)[0]
    return a.strip()


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\s+-\s+.*$", "", s)           # Spotify "Song - Remastered 2011"
    s = re.sub(r"[\(\[].*?[\)\]]", "", s)
    s = s.replace("&", "and")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def sim(a, b):
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b or a in b or b in a:
        return 1.0 if min(len(a), len(b)) >= 4 else 0.9
    return SequenceMatcher(None, a, b).ratio()


def score(cand, title, artist, remix):
    ts = sim(cand["name"], title)
    names = [x["name"] for x in cand["artists"]]
    if artist:
        ar = max(sim(n, artist) for n in names)
    else:
        ar = 0.7  # no artist in Serato: rely on title alone
    s = 0.6 * ts + 0.4 * ar
    full = cand["name"].lower()
    if remix:
        who = norm(re.sub(r"\b(remix|rmx|mashup|bootleg|flip|rework|vip|edit|redrum|clean|extended)\b", "", remix, flags=re.I))
        flat = re.sub(r"[^a-z0-9]+", " ", full)
        if who and who in flat:
            s += 0.15
        elif re.search(r"remix|rmx|mashup|bootleg|flip|rework", full):
            s -= 0.25  # someone else's remix: worse than the original
    elif re.search(r"remix|karaoke|instrumental|tribute|cover|live", full):
        s -= 0.2  # prefer the original when we asked for the original
    if any(re.search(r"karaoke|tribute|made famous|cover", n, re.I) for n in names):
        s -= 0.4
    return s, ts, ar


def load_cache():
    if os.path.exists(CACHE_FILE):
        with open(CACHE_FILE) as f:
            return json.load(f)
    return {}


def save_cache(cache):
    # Merge with what's on disk so two runs at once don't erase each other's results.
    for k, v in load_cache().items():
        cache.setdefault(k, v)
    tmp = CACHE_FILE + ".%d.tmp" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(cache, f)
    os.replace(tmp, CACHE_FILE)


class RateLimited(Exception):
    def __init__(self, wait):
        super().__init__(wait)
        self.wait = wait


MIN_GAP = float(os.environ.get("SPOTIFY_MIN_GAP", "1.0"))  # seconds between searches
_last = [0.0]


def retry_after(e):
    h = {k.lower(): v for k, v in (getattr(e, "headers", None) or {}).items()}
    if "retry-after" in h:
        return int(h["retry-after"])
    m = re.search(r"after:?\s*(\d+)", str(e))
    return int(m.group(1)) if m else None


def search(sp, cache, q):
    if q in cache:
        return cache[q]
    for attempt in range(4):
        gap = MIN_GAP - (time.time() - _last[0])
        if gap > 0:
            time.sleep(gap)
        _last[0] = time.time()
        try:
            res = sp.search(q=q, type="track", limit=10)
            break
        except spotipy.SpotifyException as e:
            if e.http_status != 429:
                raise
            wait = retry_after(e)
            if wait is None or wait > 120:
                # No Retry-After we can read usually means a long (often ~1 day) block:
                # stop instead of hammering Spotify with short retries.
                raise RateLimited(wait)
            print(f"  rate limited, waiting {wait}s", file=sys.stderr)
            time.sleep(wait + 1)
    else:
        raise RateLimited(600)
    items = [{"id": t["id"], "uri": t["uri"], "name": t["name"],
              "artists": [{"name": a["name"]} for a in t["artists"]],
              "url": t["external_urls"].get("spotify", "")}
             for t in res["tracks"]["items"] if t]
    cache[q] = items
    return items


def match(sp, cache, track):
    title, remix = clean_title(track.get("title", ""))
    artist = primary_artist(track.get("artist", ""))
    if not title:
        return None, "no_title", title, artist
    queries = []
    if remix:
        queries.append(("remix", f"{title} {remix} {artist}".strip()))
    if artist:
        queries.append(("exact", f'track:"{title}" artist:"{artist}"'))
        queries.append(("loose", f"{artist} {title}"))
    else:
        queries.append(("title_only", title))
    if artist:
        # Some Serato tags have artist and title swapped.
        queries.append(("swapped", f'track:"{artist}" artist:"{title}"'))
    best = None
    for kind, q in queries:
        want_t, want_a = (artist, title) if kind == "swapped" else (title, artist)
        for cand in search(sp, cache, q):
            s, ts, ar = score(cand, want_t, want_a, remix if kind == "remix" else "")
            if ts < 0.75 or (artist and ar < 0.6):
                continue
            if best is None or s > best[0]:
                best = (s, kind, cand)
        if best and best[0] >= 0.85:
            break
    if not best:
        return None, "not_found", title, artist
    s, kind, cand = best
    status = "matched"
    if remix and remix.lower().split()[0] not in cand["name"].lower():
        status = "original_instead_of_remix"
    if not artist:
        status = "matched_title_only"
    return cand, status, title, artist


def slug(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def load_crates():
    with open(os.path.join(DATA, "crates.json")) as f:
        return {c["name"]: c for c in json.load(f)}


def client():
    cid = os.environ.get("SPOTIFY_CLIENT_ID")
    if not cid:
        sys.exit("Set SPOTIFY_CLIENT_ID first (see scripts/SPOTIFY.md).")
    auth = SpotifyPKCE(client_id=cid, redirect_uri=REDIRECT, scope=SCOPE,
                       cache_path=os.path.join(OUT, ".token-cache"),
                       open_browser=True)
    return spotipy.Spotify(auth_manager=auth, requests_timeout=20, retries=0)


def create_playlist(sp, name, description, public):
    body = {"name": name[:100], "description": description[:300], "public": public}
    try:
        return sp._post("me/playlists", payload=body)
    except spotipy.SpotifyException as e:
        if e.http_status not in (403, 404, 405):
            raise
        return sp._post(f"users/{sp.me()['id']}/playlists", payload=body)


def add_items(sp, playlist_id, uris):
    for i in range(0, len(uris), 100):
        chunk = uris[i:i + 100]
        try:
            sp._post(f"playlists/{playlist_id}/items", payload={"uris": chunk})
        except spotipy.SpotifyException as e:
            if e.http_status not in (403, 404, 405):
                raise
            sp._post(f"playlists/{playlist_id}/tracks", payload={"uris": chunk})


def process(sp, cache, crate):
    seen, uris, rows = set(), [], []
    total = len(crate["tracks"])
    for i, t in enumerate(crate["tracks"], 1):
        cand, status, title, artist = match(sp, cache, t)
        if cand and cand["id"] in seen:
            status = "duplicate"
        elif cand:
            seen.add(cand["id"])
            uris.append(cand["uri"])
        rows.append({
            "status": status, "serato_artist": t.get("artist", ""),
            "serato_title": t.get("title", ""), "searched_artist": artist,
            "searched_title": title,
            "spotify_artist": ", ".join(a["name"] for a in cand["artists"]) if cand else "",
            "spotify_title": cand["name"] if cand else "",
            "spotify_url": cand["url"] if cand else "",
        })
        if i % 25 == 0 or i == total:
            print(f"  {i}/{total}  added {len(uris)}", end="\r", file=sys.stderr)
            save_cache(cache)
    print(file=sys.stderr)
    return uris, rows


def write_report(name, rows):
    path = os.path.join(OUT, slug(name) + "-report.csv")
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return path


def summary(rows):
    c = {}
    for r in rows:
        c[r["status"]] = c.get(r["status"], 0) + 1
    return ", ".join(f"{k} {v}" for k, v in sorted(c.items(), key=lambda x: -x[1]))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("crates", nargs="*", help='crate names as in crates.json, e.g. "90s / 90s Pop"')
    ap.add_argument("--match", action="append", default=[], help="add every crate whose name contains this text")
    ap.add_argument("--exclude", action="append", default=[], help="skip crates whose name contains this text")
    ap.add_argument("--list", nargs="?", const="", metavar="TEXT", help="list crates (optionally filtered) and exit")
    ap.add_argument("--dry-run", action="store_true", help="search and write reports, but create no playlist")
    ap.add_argument("--name", help="combine all selected crates into ONE playlist with this name")
    ap.add_argument("--prefix", default="DJ Jason Clark – ", help="playlist name prefix")
    ap.add_argument("--public", action="store_true", help="make playlists public (default private)")
    args = ap.parse_args()

    crates = load_crates()
    if args.list is not None:
        for n, c in crates.items():
            if args.list.lower() in n.lower():
                print(f"{c['count']:6}  {n}")
        return

    chosen = list(args.crates)
    for m in args.match:
        chosen += [n for n in crates if m.lower() in n.lower() and n not in chosen]
    chosen = [n for n in chosen if not any(x.lower() in n.lower() for x in args.exclude)]
    missing = [n for n in chosen if n not in crates]
    if missing:
        sys.exit(f"Unknown crate(s): {missing}. Try --list.")
    if not chosen:
        sys.exit("No crates chosen. Pass crate names or --match TEXT. Try --list.")

    os.makedirs(OUT, exist_ok=True)
    sp = client()
    cache = load_cache()
    me = sp.me()
    print(f"Signed in to Spotify as {me.get('display_name') or me['id']}")

    groups = [(args.name, [crates[n] for n in chosen])] if args.name else \
             [(args.prefix + n.split(" / ")[-1], [crates[n]]) for n in chosen]
    try:
        run(sp, cache, groups, args)
    except RateLimited as e:
        save_cache(cache)
        if e.wait is None:
            sys.exit("\nSpotify rate limit, and it didn't say for how long (often about a day; "
                     "the Retry-After it logs above is the real wait). Progress is cached; re-run later.")
        until = time.strftime("%a %H:%M", time.localtime(time.time() + e.wait))
        sys.exit(f"\nSpotify rate limit: it asks us to wait {e.wait // 3600}h {e.wait % 3600 // 60}m "
                 f"(until about {until}). Progress is cached; re-run the same command then "
                 f"and it continues where it stopped.")


def run(sp, cache, groups, args):
    for pl_name, cs in groups:
        print(f"\n== {pl_name}  ({sum(c['count'] for c in cs)} tracks from {len(cs)} crate(s))")
        uris, rows = [], []
        for c in cs:
            u, r = process(sp, cache, c)
            uris += [x for x in u if x not in uris]
            rows += r
        save_cache(cache)
        report = write_report(pl_name, rows)
        print(f"  {summary(rows)}")
        print(f"  report: {os.path.relpath(report)}")
        if args.dry_run:
            print(f"  dry run: would add {len(uris)} tracks")
            continue
        if not uris:
            print("  nothing matched, no playlist created")
            continue
        desc = f"From Serato crate(s): {', '.join(c['name'] for c in cs)}"
        pl = create_playlist(sp, pl_name, desc, args.public)
        add_items(sp, pl["id"], uris)
        print(f"  created: {pl['external_urls']['spotify']}  ({len(uris)} tracks)")
        if args.public:
            publish_to_site(pl_name, "spotify", pl["external_urls"]["spotify"], len(uris))


SITE_PLAYLISTS = os.path.join(os.path.dirname(__file__), "..", "site", "assets", "playlists.json")


def publish_to_site(name, service, url, count, cover=None, group=None, desc=None):
    """Add or update this playlist on the website (site/assets/playlists.json)."""
    items = []
    if os.path.exists(SITE_PLAYLISTS):
        with open(SITE_PLAYLISTS) as f:
            items = json.load(f)
    entry = next((p for p in items if p["name"] == name), None)
    if entry is None:
        entry = {"name": name}
        items.append(entry)
    entry[service] = url
    entry["tracks"] = max(count, entry.get("tracks", 0))
    if cover:
        entry["cover"] = cover
    if group:
        entry["group"] = group
    if desc:
        entry["desc"] = desc
    with open(SITE_PLAYLISTS, "w") as f:
        json.dump(items, f, ensure_ascii=False, indent=1)
    print(f"  added to site: {os.path.relpath(SITE_PLAYLISTS)}")


if __name__ == "__main__":
    main()
