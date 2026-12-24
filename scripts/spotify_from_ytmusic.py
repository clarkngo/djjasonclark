#!/usr/bin/env python3
"""Copy site playlists that have no Spotify link yet from YouTube Music to Spotify.

Reads the live YouTube Music tracks from data/audit/live.json (run
ytmusic_audit_fetch.py first), finds each track on Spotify with the same matching
as spotify_playlist.py (and its search cache), creates a public playlist with the
site name, and puts the link on the site card. Playlists are created only once all
their tracks are matched, and created ones are remembered in data/spotify/mirror.json,
so a run stopped by Spotify's rate limit can simply be started again.

With --rebuild it instead refreshes playlists that already have a Spotify link:
their tracks are replaced with the YouTube Music ones, keeping the same playlist
(link and followers). Rebuilt ones are remembered in data/spotify/rebuilt.json.

  SPOTIFY_CLIENT_ID=... .venv/bin/python scripts/spotify_from_ytmusic.py [--dry-run] [--rebuild] [NAME ...]
"""
import argparse, json, os, sys, time
import requests
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import spotify_playlist as S  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
LIVE = os.path.join(ROOT, "data", "audit", "live.json")
DONE = os.path.join(S.OUT, "mirror.json")
REBUILT = os.path.join(S.OUT, "rebuilt.json")


def load(path, default):
    return json.load(open(path)) if os.path.exists(path) else default


def save_site(items):
    with open(S.SITE_PLAYLISTS, "w") as f:
        f.write(json.dumps(items, indent=1, ensure_ascii=False))


def replace_items(sp, playlist_id, uris):
    """Set the playlist to exactly these tracks (first 100 replace, the rest are added)."""
    first = {"uris": uris[:100]}
    try:
        sp._put(f"playlists/{playlist_id}/items", payload=first)
    except S.spotipy.SpotifyException as e:
        if e.http_status not in (403, 404, 405):
            raise
        sp._put(f"playlists/{playlist_id}/tracks", payload=first)
    if uris[100:]:
        S.add_items(sp, playlist_id, uris[100:])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("names", nargs="*", help="only these site playlists (default: all without Spotify)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--rebuild", action="store_true",
                    help="replace the tracks of playlists that already have a Spotify link")
    args = ap.parse_args()

    live, done = load(LIVE, None), load(DONE, {})
    if live is None:
        sys.exit("Run scripts/ytmusic_audit_fetch.py first.")
    site = json.load(open(S.SITE_PLAYLISTS))
    if args.rebuild:
        rebuilt = load(REBUILT, {})
        todo = [p for p in site if p.get("spotify") and p["name"] not in rebuilt
                and (not args.names or p["name"] in args.names)]
    else:
        todo = [p for p in site if not p.get("spotify") and (not args.names or p["name"] in args.names)]
    if not todo and args.rebuild:
        print("Nothing left to rebuild.")
        return
    if not todo:
        print("Every site playlist already has a Spotify link.")
        return

    sp, cache = S.client(), S.load_cache()
    print(f"Signed in to Spotify as {sp.me().get('display_name')}")
    try:
        for entry in todo:
            name = entry["name"]
            if not args.rebuild and name in done:  # created on an earlier run that stopped before saving the site
                entry["spotify"] = done[name]
                save_site(site)
                continue
            tracks = [{"title": t["title"], "artist": (t["artists"] or [""])[0]}
                      for t in live[name]["tracks"] if t.get("title")]
            print(f"\n== {name}  ({len(tracks)} tracks)")
            uris, rows = S.process(sp, cache, {"tracks": tracks})
            S.save_cache(cache)
            for r in rows:  # report columns say "serato"; here the source is YouTube Music
                r["source_artist"], r["source_title"] = r.pop("serato_artist"), r.pop("serato_title")
            print(f"  {S.summary(rows)}")
            print(f"  report: {os.path.relpath(S.write_report(name + ' from ytmusic', rows))}")
            if args.dry_run or not uris:
                print(f"  {'dry run: would add' if args.dry_run else 'nothing matched:'} {len(uris)} tracks")
                continue
            if args.rebuild:
                pid = entry["spotify"].rstrip("/").split("/")[-1].split("?")[0]
                replace_items(sp, pid, uris)
                rebuilt[name] = len(uris)
                json.dump(rebuilt, open(REBUILT, "w"), indent=1, ensure_ascii=False)
                print(f"  rebuilt: {entry['spotify']}  ({len(uris)} tracks)")
                continue
            pl = S.create_playlist(sp, name, "Copied from the DJ Jason Clark YouTube Music playlist.", True)
            S.add_items(sp, pl["id"], uris)
            url = pl["external_urls"]["spotify"]
            done[name] = url
            json.dump(done, open(DONE, "w"), indent=1, ensure_ascii=False)
            entry["spotify"] = url
            save_site(site)
            print(f"  created: {url}  ({len(uris)} tracks)")
    except requests.exceptions.ConnectionError:
        S.save_cache(cache)
        sys.exit("\nSpotify dropped the connection. Progress is cached; run the same command again later.")
    except S.RateLimited as e:
        S.save_cache(cache)
        if e.wait is None:
            sys.exit("\nSpotify rate limit, and it didn't say for how long (often about a day; "
                     "the Retry-After it logs above is the real wait). Progress is cached; run it again later.")
        until = time.strftime("%a %H:%M", time.localtime(time.time() + e.wait))
        sys.exit(f"\nSpotify rate limit: wait {e.wait // 3600}h {e.wait % 3600 // 60}m (until about {until}). "
                 "Progress is cached; run the same command again then.")


if __name__ == "__main__":
    main()
