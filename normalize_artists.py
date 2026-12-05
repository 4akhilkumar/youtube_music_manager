#!/usr/bin/env python3
"""
Clean up artist names in songs_meta_data.json, asking you about each one.

The "artist" field is a comma-separated list of names. Over time the same
person got written several ways ("S. P. Balasubrahmanyam", "S.P.Balasubramanyam",
"S.P. Balasubrahmanyam"), with typos ("Shreya Ghosal") or as a short form of a
longer name ("Chitra" / "K. S. Chithra"). This script:

  1. Tidies every artist list without asking: removes stray spaces around
     commas and double spaces, and drops a name listed twice in one song.
  2. Finds groups of names that are probably the same person and, for each
     group, offers numbered choices: the spellings found on Wikipedia and
     MusicBrainz, and each spelling already in the file (written as
     "X. Y. Name"). You can also type the name yourself, keep the names
     apart, or decide song by song.
  3. Song by song, it shows the title, album, year, language and the artists
     YouTube Music credits on that exact track, so a short name such as
     "Chitra" can be matched to the right person.
  4. Shows every change and writes songs_meta_data.json only after you
     confirm, backing it up first.

Every answer is saved at once to artist_aliases.json. A later run does not ask
again and applies the same answers to newly added songs; stopping halfway
loses nothing. Online lookups are cached in .artist_lookup_cache.json.

Only the JSON is changed. To carry the new names into downloads.db and the
.m4a tags, run apply_metadata.py --apply afterwards.

Usage:
    venv/bin/python normalize_artists.py            # ask, then write after confirmation
    venv/bin/python normalize_artists.py --report   # no questions, no writes: show what is pending
    venv/bin/python normalize_artists.py --offline  # skip Wikipedia / MusicBrainz / YouTube Music
    venv/bin/python normalize_artists.py --redo     # ask again about names already decided
"""
import argparse
import difflib
import json
import os
import re
import shutil
import sys
import time
from collections import Counter, defaultdict
from urllib.parse import parse_qs, urlparse

import requests

from common import BASE_DIR, JSON_PATH

ALIASES_PATH = os.path.join(BASE_DIR, "artist_aliases.json")
CACHE_PATH = os.path.join(BASE_DIR, ".artist_lookup_cache.json")

USER_AGENT = "youtube-music-manager-artist-normalizer/1.0 (personal, low-volume script; python-requests)"
WIKI_API = "https://en.wikipedia.org/w/api.php"
MB_API = "https://musicbrainz.org/ws/2/artist"

FUZZY_THRESHOLD = 0.85     # spelling similarity that makes two names a candidate pair
MATCH_THRESHOLD = 0.75     # how close an online result must be to a name to be offered
MUSIC_WORDS = re.compile(
    r"singer|composer|musician|lyricist|songwriter|rapper|band|music|vocalist|"
    r"group|duo|dj|producer|actor|actress|poet|choir|artist",
    re.I,
)

PER_SONG = "__per_song__"  # alias value: this name is decided separately for each song


# ==== Name helpers ====
def clean_name(name):
    """Trims a single name and collapses repeated spaces."""
    return re.sub(r"\s+", " ", name).strip()


def split_artists(value):
    return [n for n in (clean_name(p) for p in (value or "").split(",")) if n]


def join_artists(names):
    return ", ".join(names)


def name_key(name):
    """Comparison key: lowercase letters and digits only ("S.P. Balu" -> "spbalu")."""
    return re.sub(r"[^\w]|_", "", name.casefold())


def loose_key(name):
    """Like name_key but keeps symbols, so "K$K" does not match "KK"."""
    return re.sub(r"[\s.'\-]", "", name.casefold())


def tokens(name):
    return [t for t in re.split(r"[\s.]+", name) if t]


def core_key(name):
    """Key without single-letter initials, so "K. S. Chithra" compares as "chithra"."""
    toks = tokens(name)
    rest = [t for t in toks if len(t) > 1] or toks
    return name_key(" ".join(rest))


def dotted_style(name):
    """Writes initials as "X. Y. Name": "S.P.Balasubramanyam" -> "S. P. Balasubramanyam",
    "K S Harishankar" -> "K. S. Harishankar", "MM Keeravaani" -> "M. M. Keeravaani".

    Only used to build the options offered; a name is never restyled without asking.
    A name that is a single all-caps word (KK, BTS, LISA) is left alone.
    """
    name = clean_name(name)
    parts = name.split(" ")
    if len(parts) < 2 and "." not in name:
        return name
    out = []
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        # "S.P.Balasubramanyam" or "M.S" - initials glued together with dots
        pieces = [p for p in part.split(".") if p]
        if len(pieces) > 1 and all(len(p) == 1 for p in pieces[:-1]):
            out.extend(p + "." for p in pieces[:-1])
            tail = pieces[-1]
            out.append(tail + "." if len(tail) == 1 else tail)
        elif not last and len(part) == 2 and part.isalpha() and part.isupper():
            out.extend(c + "." for c in part)          # "MM" -> "M. M."
        elif len(part.rstrip(".")) == 1 and part[0].isalpha():
            out.append(part[0].upper() + ".")           # "K" / "K." -> "K."
        else:
            out.append(part)
    return " ".join(out)


def similarity(a, b):
    return difflib.SequenceMatcher(None, a, b).ratio()


def video_id(link):
    try:
        return parse_qs(urlparse(link).query).get("v", [None])[0]
    except ValueError:
        return None


# ==== Files ====
def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    """Writes atomically, in the same layout as songs_meta_data.json."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=4, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


class Decisions:
    """The answers you gave, kept in artist_aliases.json.

    aliases:  {"S.P.Balasubramanyam": "S. P. Balasubrahmanyam", "Hariharan": "Hariharan", ...}
              A name mapped to itself means "keep as is". PER_SONG means it is decided per song.
    per_song: {"<youtube_link>": {"Chitra": "K. S. Chithra"}}
    """

    def __init__(self, path, fresh=False):
        self.path = path
        data = {} if fresh else load_json(path, {})
        self.aliases = data.get("aliases", {})
        self.per_song = data.get("per_song", {})

    def save(self):
        save_json(self.path, {
            "_about": "Answers given to normalize_artists.py. Edit with care; delete an entry to be asked again.",
            "aliases": dict(sorted(self.aliases.items(), key=lambda kv: kv[0].casefold())),
            "per_song": self.per_song,
        })

    def is_decided(self, name, songs_with_name):
        target = self.aliases.get(name)
        if target is None:
            return False
        if target == PER_SONG:
            return all(name in self.per_song.get(s["youtube_link"], {}) for s in songs_with_name)
        return True

    def resolve(self, name, link):
        """The name to write for one artist of one song."""
        seen = set()
        while name not in seen:
            seen.add(name)
            song_choice = self.per_song.get(link, {}).get(name)
            target = song_choice if song_choice is not None else self.aliases.get(name)
            if target in (None, PER_SONG) or target == name:
                return name
            name = target
        return name


def apply_decisions(songs, decisions):
    """Returns [(song, old_artist, new_artist)] for every song whose artist changes."""
    changes = []
    for song in songs:
        old = song.get("artist") or ""
        out, seen = [], set()
        for name in split_artists(old):
            name = decisions.resolve(name, song.get("youtube_link"))
            if name_key(name) not in seen:
                seen.add(name_key(name))
                out.append(name)
        new = join_artists(out)
        if new != old:
            changes.append((song, old, new))
    return changes


# ==== Online lookups ====
class Lookup:
    """Wikipedia, MusicBrainz and YouTube Music lookups, cached on disk and paced
    so the services do not rate-limit us."""

    def __init__(self, offline=False):
        self.offline = offline
        self.cache = load_json(CACHE_PATH, {"wiki": {}, "mb": {}, "ytm": {}})
        for k in ("wiki", "mb", "ytm"):
            self.cache.setdefault(k, {})
        self.http = requests.Session()
        self.http.headers["User-Agent"] = USER_AGENT
        self._last = defaultdict(float)
        self._ytm = None
        self._warned = set()

    def save(self):
        save_json(CACHE_PATH, self.cache)

    def _get(self, service, url, params, gap):
        """GET with pacing and retry on 429/503. Returns parsed JSON or None."""
        for attempt in range(4):
            wait = self._last[service] + gap - time.time()
            if wait > 0:
                time.sleep(wait)
            self._last[service] = time.time()
            try:
                r = self.http.get(url, params=params, timeout=15)
            except requests.RequestException as e:
                self._warn(service, f"{service} unreachable ({e.__class__.__name__}); continuing without it")
                return None
            if r.status_code in (429, 503):
                delay = r.headers.get("Retry-After")
                delay = max(int(delay) if delay and delay.isdigit() else 0, 3 * (attempt + 1))
                print(f"    ({service} asked us to slow down; waiting {delay}s)")
                time.sleep(delay)
                continue
            if not r.ok:
                self._warn(service, f"{service} returned HTTP {r.status_code}; continuing without it")
                return None
            try:
                return r.json()
            except ValueError:
                return None
        self._warn(service, f"{service} kept rate-limiting; continuing without it for now")
        return None

    def _warn(self, service, msg):
        if service not in self._warned:
            self._warned.add(service)
            print(f"    Note: {msg}")

    # -- Wikipedia --
    def wikipedia(self, names):
        """{name: (title, description) or None} - the Wikipedia article for each name."""
        todo = [n for n in names if n not in self.cache["wiki"]]
        if todo and not self.offline:
            for i in range(0, len(todo), 40):
                self._wiki_titles(todo[i:i + 40])
            for n in todo:
                if self.cache["wiki"].get(n) is None:
                    self.cache["wiki"][n] = self._wiki_search(n)
            self.save()
        return {n: self.cache["wiki"].get(n) for n in names}

    def _wiki_titles(self, batch):
        """Exact-title lookup. Redirects carry the spelling fixes: "M. M. Keeravaani" -> "M. M. Keeravani"."""
        data = self._get("Wikipedia", WIKI_API, {
            "action": "query", "titles": "|".join(batch), "redirects": 1, "format": "json",
            "prop": "description|pageprops", "ppprop": "disambiguation",
        }, gap=1.0)
        if not data:
            return
        q = data.get("query", {})
        forward = {}
        for step in q.get("normalized", []) + q.get("redirects", []):
            forward[step["from"]] = step["to"]
        pages = {p.get("title"): p for p in q.get("pages", {}).values()}
        for name in batch:
            title, hops = name, 0
            while title in forward and hops < 5:
                title, hops = forward[title], hops + 1
            page = pages.get(title)
            if not page or "missing" in page or "pageprops" in page:
                self.cache["wiki"][name] = None          # missing or a disambiguation page: search instead
                continue
            desc = page.get("description") or ""
            self.cache["wiki"][name] = [title, desc] if MUSIC_WORDS.search(desc) else None

    def _wiki_search(self, name):
        data = self._get("Wikipedia", WIKI_API, {
            "action": "query", "list": "search", "srsearch": f"{name} singer",
            "srlimit": 5, "format": "json",
        }, gap=1.0)
        if not data:
            return None
        for hit in data.get("query", {}).get("search", []):
            title = hit["title"]
            bare = re.sub(r"\s*\(.*?\)\s*$", "", title)
            if similarity(core_key(bare), core_key(name)) >= MATCH_THRESHOLD or \
               similarity(name_key(bare), name_key(name)) >= MATCH_THRESHOLD:
                return [title, "search result"]
        return None

    # -- MusicBrainz --
    def musicbrainz(self, name):
        """(name, disambiguation) of the best MusicBrainz match, or None."""
        if name not in self.cache["mb"] and not self.offline:
            data = self._get("MusicBrainz", MB_API, {"query": name, "fmt": "json", "limit": 3}, gap=1.6)
            best = None
            for a in (data or {}).get("artists", []):
                if a.get("score", 0) >= 90 and similarity(loose_key(a["name"]), loose_key(name)) >= FUZZY_THRESHOLD:
                    best = [a["name"], a.get("disambiguation") or ""]
                    break
            if data is not None:
                self.cache["mb"][name] = best
                self.save()
        return self.cache["mb"].get(name)

    # -- YouTube Music --
    def ytm_credits(self, link):
        """Artist names YouTube Music credits on this track, or []."""
        vid = video_id(link)
        if not vid:
            return []
        if vid not in self.cache["ytm"] and not self.offline:
            try:
                if self._ytm is None:
                    from ytmusicapi import YTMusic
                    self._ytm = YTMusic()
                wait = self._last["ytm"] + 0.5 - time.time()
                if wait > 0:
                    time.sleep(wait)
                self._last["ytm"] = time.time()
                tracks = self._ytm.get_watch_playlist(videoId=vid, limit=1).get("tracks", [])
                track = next((t for t in tracks if t.get("videoId") == vid), tracks[0] if tracks else {})
                self.cache["ytm"][vid] = [a["name"] for a in track.get("artists") or [] if a.get("name")]
                self.save()
            except Exception as e:  # ytmusicapi raises many kinds of errors
                self._warn("YouTube Music", f"YouTube Music lookup failed ({e.__class__.__name__}); continuing without it")
                return []
        return self.cache["ytm"].get(vid, [])


def strip_wiki_title(title):
    """"Hariharan (singer)" -> "Hariharan"."""
    return re.sub(r"\s*\(.*?\)\s*$", "", title)


# ==== Grouping ====
def find_groups(counts):
    """Groups names that are probably the same person.

    Returns [(names, kind)] where kind is:
      "format"  - same letters, only dots / spaces / capitals differ
      "spelling"- close spellings (typos, transliteration)
      "partial" - one name is a shorter form of another ("Chitra" / "K. S. Chithra",
                  "Haricharan" / "Haricharan Seshadri"): possibly different people
    """
    names = sorted(counts)
    parent = {n: n for n in names}
    link_kind = {}

    def find(n):
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    def union(a, b, kind):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
        link_kind[(a, b)] = kind

    keys = {n: name_key(n) for n in names}
    cores = {n: core_key(n) for n in names}
    toks = {n: [name_key(t) for t in tokens(n)] for n in names}

    for i, a in enumerate(names):
        for b in names[i + 1:]:
            ka, kb = keys[a], keys[b]
            if not ka or not kb:
                continue
            if ka == kb:
                union(a, b, "format")
                continue
            sm = difflib.SequenceMatcher(None, ka, kb)
            if sm.real_quick_ratio() >= FUZZY_THRESHOLD and sm.quick_ratio() >= FUZZY_THRESHOLD \
                    and sm.ratio() >= FUZZY_THRESHOLD:
                union(a, b, "spelling")
                continue
            # Same name once initials are dropped, or nearly: "Chitra" / "K. S. Chithra", "Srinivas" / "Srinivas D."
            ca, cb = cores[a], cores[b]
            if (ca != ka or cb != kb) and len(ca) >= 4 and len(cb) >= 4 \
                    and similarity(ca, cb) >= FUZZY_THRESHOLD:
                union(a, b, "partial")
                continue
            # One name is the first word(s) of the other: "Haricharan" / "Haricharan Seshadri"
            ta, tb = toks[a], toks[b]
            short, long_ = (ta, tb) if len(ta) < len(tb) else (tb, ta)
            if short and len(short) < len(long_) and long_[:len(short)] == short and len("".join(short)) >= 4:
                union(a, b, "partial")

    groups = defaultdict(list)
    for n in names:
        groups[find(n)].append(n)

    result = []
    for members in groups.values():
        if len(members) < 2:
            continue
        kinds = {k for (a, b), k in link_kind.items() if a in members and b in members}
        kind = "partial" if "partial" in kinds else "spelling" if "spelling" in kinds else "format"
        members.sort(key=lambda n: (-counts[n], n))
        result.append((members, kind))
    order = {"format": 0, "spelling": 1, "partial": 2}
    result.sort(key=lambda g: (order[g[1]], g[0][0].casefold()))
    return result


# ==== Asking ====
class Quit(Exception):
    pass


def ask(prompt, valid, default=None):
    """Reads one answer. valid: dict of accepted lowercase keys. 'm' asks for a typed name."""
    hint = f" [Enter = {default}]" if default else ""
    while True:
        try:
            raw = input(f"  {prompt}{hint}: ").strip()
        except EOFError:
            raise Quit
        if not raw and default:
            raw = default
        key = raw.lower()
        if key == "q":
            raise Quit
        if key == "m" and "m" in valid:
            typed = ask_manual()
            if typed:
                return ("manual", typed)
            continue
        if key in valid:
            return valid[key]
        print("    Please choose one of: " + ", ".join(sorted(valid, key=lambda k: (not k.isdigit(), k.zfill(3)))))


def ask_manual():
    try:
        raw = input("    Type the correct name (empty to go back): ")
    except EOFError:
        raise Quit
    name = clean_name(raw)
    if "," in name:
        print("    One name only, without commas.")
        return None
    return name or None


def build_options(members, counts, lookup, offline):
    """Numbered options for a group: online spellings first, then the file's own spellings
    written as "X. Y. Name". Returns [(name, label)]."""
    options, seen = [], set()

    def add(name, label):
        if name and name not in seen:
            seen.add(name)
            options.append((name, label))

    if not offline:
        wiki = lookup.wikipedia(members)
        for n in members:
            hit = wiki.get(n)
            if hit:
                title, desc = hit
                add(strip_wiki_title(title), f"Wikipedia: {title}" + (f" - {desc}" if desc and desc != "search result" else ""))
        for n in members:
            hit = lookup.musicbrainz(n)
            if hit:
                mb_name, dis = hit
                add(dotted_style(mb_name), "MusicBrainz" + (f": {dis}" if dis else ""))
    for n in members:
        styled = dotted_style(n)
        add(styled, f"in your file ({counts[n]} song{'s' if counts[n] != 1 else ''})"
                    + ("" if styled == n else f", written as \"{n}\""))
    return options


def show_examples(name, songs_by_name, limit=2):
    rows = songs_by_name[name][:limit]
    more = len(songs_by_name[name]) - len(rows)
    for s in rows:
        print(f"          - {s.get('title')}  |  {s.get('album')} ({s.get('year')})")
    if more > 0:
        print(f"          - ... and {more} more")


def decide_group(idx, total, members, kind, counts, songs_by_name, decisions, lookup, offline):
    print("\n" + "=" * 72)
    label = {"format": "same name, different dots/spaces/capitals",
             "spelling": "similar spelling",
             "partial": "one may be a short form of another - possibly different people"}[kind]
    print(f"Group {idx}/{total}  ({label})")
    for n in members:
        done = decisions.aliases.get(n)
        status = "" if done is None else ("  [already: per song]" if done == PER_SONG else
                                          "  [already: keep]" if done == n else f"  [already: -> {done}]")
        print(f"    \"{n}\"  - {counts[n]} song{'s' if counts[n] != 1 else ''}{status}")
        show_examples(n, songs_by_name)

    if not offline:
        print("  Looking up online ...", flush=True)
    options = build_options(members, counts, lookup, offline)

    print("\n  Use one name for all of them:")
    valid = {}
    for i, (name, src) in enumerate(options, 1):
        print(f"    {i}) {name}    ({src})")
        valid[str(i)] = ("all", name)
    print("    m) Type the name yourself")
    print("    v) Decide each name separately (some are different people)")
    print("    d) They are all different people - keep every name as it is")
    print("    s) Skip for now (ask next time)")
    print("    q) Stop asking and go to the review")
    valid.update({"m": None, "v": ("each", None), "d": ("keep", None), "s": ("skip", None)})
    # Enter picks option 1 only where the names differ just in dots/spaces/capitals.
    choice = ask("Your choice", valid, default="1" if kind == "format" else None)

    action, value = choice
    if action in ("all", "manual"):
        for n in members:
            decisions.aliases[n] = value
        if value not in members:
            decisions.aliases.setdefault(value, value)
    elif action == "keep":
        for n in members:
            decisions.aliases[n] = n
    elif action == "each":
        for n in members:
            decide_one(n, members, options, counts, songs_by_name, decisions, lookup)
    decisions.save()


def decide_one(name, members, options, counts, songs_by_name, decisions, lookup):
    print(f"\n  -> \"{name}\"  ({counts[name]} song{'s' if counts[name] != 1 else ''})")
    show_examples(name, songs_by_name, limit=4)
    valid = {}
    for i, (opt, src) in enumerate(options, 1):
        print(f"      {i}) {opt}    ({src})")
        valid[str(i)] = ("to", opt)
    print("      k) Keep \"" + name + "\" as it is")
    print("      m) Type the name yourself")
    print("      p) Decide song by song (shows each song's album and YouTube Music credits)")
    valid.update({"k": ("to", name), "m": None, "p": ("per_song", None)})
    action, value = ask("Your choice for this name", valid)
    if action in ("to", "manual"):
        decisions.aliases[name] = value
        if value != name:
            decisions.aliases.setdefault(value, value)
    else:
        decisions.aliases[name] = PER_SONG
        decide_per_song(name, options, songs_by_name, decisions, lookup)
    decisions.save()


def decide_per_song(name, options, songs_by_name, decisions, lookup):
    pending = [s for s in songs_by_name[name] if name not in decisions.per_song.get(s["youtube_link"], {})]
    for i, song in enumerate(pending, 1):
        link = song["youtube_link"]
        print(f"\n    Song {i}/{len(pending)} with \"{name}\"")
        print(f"      Title:    {song.get('title')}")
        print(f"      Album:    {song.get('album')} ({song.get('year')})  {', '.join(song.get('language') or [])}")
        print(f"      Artists:  {song.get('artist')}")
        credits = lookup.ytm_credits(link)
        print(f"      YouTube Music credits: {', '.join(credits) if credits else '(not available)'}")
        print(f"      Link:     {link}")

        song_opts, seen = [], set()
        for c in credits:                       # credits that look like this name come first
            if (similarity(core_key(c), core_key(name)) >= 0.7 or name_key(name) in name_key(c)) and c not in seen:
                seen.add(c)
                song_opts.append((dotted_style(c), "YouTube Music credit"))
        for opt, src in options:
            if opt not in seen:
                seen.add(opt)
                song_opts.append((opt, src))
        valid = {}
        for j, (opt, src) in enumerate(song_opts, 1):
            print(f"        {j}) {opt}    ({src})")
            valid[str(j)] = opt
        print(f"        k) Keep \"{name}\"")
        print("        m) Type the name yourself")
        valid.update({"k": name, "m": None})
        answer = ask("Name for this song", valid)
        if isinstance(answer, tuple):           # typed by hand
            answer = answer[1]
        decisions.per_song.setdefault(link, {})[name] = answer
        decisions.save()


# ==== Main ====
def tidy(songs):
    """Step 1: spaces around commas, repeated spaces, a name listed twice. Returns changed count."""
    changed = 0
    for song in songs:
        old = song.get("artist")
        if not isinstance(old, str):
            continue
        out, seen = [], set()
        for n in split_artists(old):
            if name_key(n) not in seen:
                seen.add(name_key(n))
                out.append(n)
        new = join_artists(out)
        if new != old:
            print(f"  {song.get('title')}: \"{old}\" -> \"{new}\"")
            song["artist"] = new
            changed += 1
    return changed


def review_and_write(songs, original_artists, args):
    changes = [(s, original_artists[i], s["artist"]) for i, s in enumerate(songs)
               if s.get("artist") != original_artists[i]]
    print("\n" + "=" * 72)
    if not changes:
        print("No artist names change.")
        return
    print(f"Review: {len(changes)} song(s) change\n")
    for song, old, new in changes:
        print(f"  {song.get('title')}  |  {song.get('album')}")
        print(f"      before: {old}")
        print(f"      after:  {new}")
    if args.report:
        print("\n(--report: nothing written)")
        return
    try:
        answer = input(f"\nWrite these {len(changes)} change(s) to songs_meta_data.json? [y/N]: ").strip().lower()
    except EOFError:
        answer = ""
    if answer != "y":
        print("Nothing written. Your answers are saved in artist_aliases.json; run again to write them.")
        return
    backup = f"{JSON_PATH}.{time.strftime('%Y%m%d-%H%M%S')}.bak"
    shutil.copy2(JSON_PATH, backup)
    save_json(JSON_PATH, songs)
    print(f"Written. Backup: {os.path.basename(backup)}")
    print("To update downloads.db and the .m4a tags too, run:  venv/bin/python apply_metadata.py --apply")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--report", action="store_true", help="ask nothing and write nothing; show what is pending")
    parser.add_argument("--offline", action="store_true", help="do not look names up online")
    parser.add_argument("--redo", action="store_true", help="ask again about names already decided")
    args = parser.parse_args()

    with open(JSON_PATH, encoding="utf-8") as f:
        songs = json.load(f)
    original_artists = [s.get("artist") for s in songs]
    decisions = Decisions(ALIASES_PATH, fresh=args.redo)
    lookup = Lookup(offline=args.offline or args.report)

    print("Step 1: tidying spaces and names listed twice in one song")
    n = tidy(songs)
    print(f"  {n} song(s) tidied" if n else "  nothing to tidy")

    print("\nStep 2: applying answers saved in artist_aliases.json")
    applied = apply_decisions(songs, decisions)
    for song, _, new in applied:
        song["artist"] = new
    print(f"  {len(applied)} song(s) updated from saved answers" if applied else "  nothing to apply")

    songs_by_name = defaultdict(list)
    for s in songs:
        for name in split_artists(s.get("artist")):
            songs_by_name[name].append(s)
    counts = Counter({n: len(v) for n, v in songs_by_name.items() if v})
    groups = find_groups(counts)
    pending = [(m, k) for m, k in groups
               if any(not decisions.is_decided(n, songs_by_name[n]) for n in m)]

    print(f"\nStep 3: {len(pending)} group(s) of similar names to decide"
          + (f" ({len(groups) - len(pending)} already decided)" if len(groups) != len(pending) else ""))
    if args.report:
        for members, kind in pending:
            print(f"  [{kind:8}] " + "  |  ".join(f"{m} ({counts[m]})" for m in members))
    else:
        print("  Type the number of a choice and press Enter. 'q' stops and goes to the review.")
        try:
            for i, (members, kind) in enumerate(pending, 1):
                decide_group(i, len(pending), members, kind, counts, songs_by_name,
                             decisions, lookup, args.offline)
        except (Quit, KeyboardInterrupt):
            print("\n\nStopped. Answers given so far are saved.")
        decisions.save()
        for song, _, new in apply_decisions(songs, decisions):
            song["artist"] = new

    review_and_write(songs, original_artists, args)


if __name__ == "__main__":
    sys.exit(main())
