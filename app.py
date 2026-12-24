"""Local web UI for download.py.

    uv run app.py
"""

import argparse
import itertools
import json
import re
import shutil
import subprocess
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import ai
import download as d
import seasons
import series

INDEX = d.ROOT / "web" / "index.html"
RECOMMEND_HOURS = 3  # how long a fetched list is reused
# Region names as shown in the settings -> as the site writes them. Anything else is "其他".
REGIONS = {
    "大陆": {"大陆"},
    "日本": {"日本"},
    "韩国": {"韩国"},
    "港台": {"香港", "台湾"},
    "欧美": {"欧美", "美国", "英国", "法国", "德国", "加拿大"},
    "其他": set(),
}
CHOICES = {"kinds": list(d.KINDS), "regions": list(REGIONS), "lists": ["hot", "new", "guess"]}
DEFAULTS = {
    "kinds": ["动漫"],
    "regions": CHOICES["regions"],
    "lists": CHOICES["lists"],
    "hideOwned": False,
    "hideSeen": False,
    "searchKinds": False,
    "record": 2,  # how much the AI writes into the profile, 0 (nothing) to 4; see ai.RECORD
}


class Cancelled(Exception):
    pass


def write_json(path, values):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(values, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def fetch_episodes(show_key):
    with d.Site() as site:
        return site.episodes(show_key)


def fetch_recommendations(kind):
    with d.Site() as site:
        return site.recommendations(kind)


def fetch_browse(**wanted):
    with d.Site() as site:
        return site.browse(**wanted)


def fetch_and_save(item, target, progress):
    with d.Site() as site:
        playlist = site.playlist(item["showKey"], item["key"])
    d.save_episode(*playlist, target, progress)


class Settings:
    """The user's preferences, kept in a small JSON file."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self.values = dict(DEFAULTS)
        try:
            self.values = self._checked(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, TypeError, ValueError):
            pass  # no file yet, or one we can't read: start from the defaults

    def _checked(self, changes):
        values = dict(self.values)
        for name, value in dict(changes).items():
            if name in CHOICES:
                if not isinstance(value, list) or not set(value) <= set(CHOICES[name]):
                    raise ValueError(name)
                value = [c for c in CHOICES[name] if c in value]
            elif name == "record":
                if type(value) is not int or not 0 <= value < len(ai.RECORD):
                    raise ValueError(name)
            elif name not in DEFAULTS or not isinstance(value, bool):
                raise ValueError(name)
            values[name] = value
        return values

    def update(self, changes):
        with self._lock:
            values = self._checked(changes)
            write_json(self.path, values)
            self.values = values

    def reply(self):
        return {"values": self.values, "choices": CHOICES}


class Profile:
    """What the user has watched, how they rated it, and what they like."""

    ABOUT = ("title", "key", "kind", "genre", "year", "region", "image", "status")

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self.values = {"marks": {}, "likes": [], "dislikes": [], "portrait": None, "home": None}
        if path.exists():
            try:
                self.values |= json.loads(path.read_text(encoding="utf-8"))
            except (TypeError, ValueError):
                # Hand-made data: set a damaged file aside instead of writing over it.
                path.replace(path.with_suffix(".broken.json"))

    def _save(self, **changes):
        values = {**self.values, **changes}
        write_json(self.path, values)
        self.values = values

    def version(self):
        """Changes whenever a rating does, so the page knows the portrait is out of date."""
        marks = self.values["marks"].values()
        return sorted([m["title"], m.get("stars") or 0] for m in marks if m.get("seen"))

    def mark(self, show, known, **change):
        """Set seen, stars (1-5, or 0 for none), fav or skip on one show."""
        name = ai.plain(str(show["title"]))
        if not name or not change:
            raise ValueError("nothing to mark")
        with self._lock:
            marks = dict(self.values["marks"])
            old = marks.get(name, {})
            about = {
                k: str(show.get(k) or old.get(k) or known.get(name, {}).get(k) or "")
                for k in self.ABOUT
            }
            state = {k: old.get(k) for k in ("seen", "stars", "skip", "fav")}
            for field, value in change.items():
                if field == "stars":
                    if type(value) is not int or not 0 <= value <= 5:
                        raise ValueError("bad stars")
                    state["stars"] = value or None
                    state["seen"] = state["seen"] or bool(value)
                elif field in ("seen", "skip") and isinstance(value, bool):
                    state[field] = value
                elif field == "fav" and isinstance(value, bool):
                    state["fav"] = (state["fav"] or time.time()) if value else None
                else:
                    raise ValueError(field)
            if not state["seen"]:
                state["stars"] = None
            elif "skip" not in change:
                state["skip"] = False
            if change.get("fav"):
                state["skip"] = False
            elif change.get("skip"):
                state["fav"] = None
            if state["seen"] or state["skip"] or state["fav"]:
                marks[name] = {**about, **state, "at": old.get("at") or time.time()}
            else:
                marks.pop(name, None)
            self._save(marks=marks)

    def taste(self, text, like):
        """like: True, False, or None to forget it."""
        text = str(text).strip()[:20]
        if not text or like not in (True, False, None):
            raise ValueError("bad taste")
        with self._lock:
            lists = {k: [t for t in self.values[k] if t != text] for k in ("likes", "dislikes")}
            if like is not None:
                lists["likes" if like else "dislikes"].append(text)
            self._save(**lists)

    def set_portrait(self, portrait):
        with self._lock:
            self._save(portrait=portrait)

    def tastes(self):
        """Everything recommendations depend on, as a list to compare with an earlier one."""
        marks = [
            [m["title"], m.get("stars") or 0, bool(m.get("fav")), bool(m.get("skip"))]
            for m in self.values["marks"].values()
        ]
        return sorted(marks) + [[k, t] for k in ("likes", "dislikes") for t in self.values[k]]

    def set_home(self, home):
        with self._lock:
            self._save(home=home)

    def reply(self):
        portrait = self.values["portrait"]
        fresh = bool(portrait) and portrait["marks"] == self.version()
        values = {k: v for k, v in self.values.items() if k != "home"}
        return {**values, "portrait": portrait and {**portrait, "fresh": fresh}}


class SiteLists:
    """Recommendations and category pages, each fetched at most once every few hours."""

    def __init__(self, output, profile):
        self.output, self.profile = output, profile
        self._cache = {}
        self._genres = {}
        self._lock = threading.Lock()

    def _cached(self, name, load):
        with self._lock:  # also keeps two tabs from opening two Chromes
            at, value = self._cache.get(name, (0, None))
            if value is None or time.time() - at > RECOMMEND_HOURS * 3600:
                value = load()
                self._cache[name] = (time.time(), value)
            return value

    def known(self):
        """{plain title: show} for everything fetched so far, best described first."""
        found = {}
        for name, (_, value) in list(self._cache.items()):
            lists = [value["shows"]] if "shows" in value else value.values()
            for show in (s for shows in lists for s in shows):
                old = found.get(ai.plain(show["title"]))
                if not old or (not old.get("image") and show.get("image")):
                    found[ai.plain(show["title"])] = show
        return found

    def owned(self, shows):
        have = {s["title"] for s in library(self.output)}
        return [{**s, "have": d.safe_name(s["title"]) in have} for s in shows]

    def genres(self, kind):
        if kind not in self._genres:
            self.browse({"kind": kind, "page": 1})
        return self._genres.get(kind, [])

    def browse(self, wanted):
        kind = wanted["kind"]

        def load():
            page = fetch_browse(**wanted, need_genres=kind not in self._genres)
            if page.get("genres"):
                self._genres[kind] = page["genres"]
            return page

        page = self._cached(json.dumps(wanted, sort_keys=True), load)
        return {
            "total": page["total"],
            "genres": self._genres.get(kind, []),
            "shows": self.owned(page["shows"]),
        }

    def recommend(self, kind, settings):
        """The lists the user wants to see for one kind, filtered by their settings."""
        wanted, found, problem = settings["lists"], {}, None
        try:
            if "hot" in wanted:
                found["hot"] = self._cached("hot", d.hot_lists)[kind]
        except d.DownloadError as e:
            problem = e
        try:
            if {"new", "guess"} & set(wanted):
                found |= self._cached(kind, lambda: fetch_recommendations(kind))
        except d.DownloadError as e:
            problem = e
        if problem and not found:
            raise problem
        posters = {s["key"]: s["image"] for shows in found.values() for s in shows if s["image"]}
        marks = self.profile.values["marks"]

        def hidden(show):
            mark = marks.get(ai.plain(show["title"]), {})
            return (
                region_of(show["region"]) not in settings["regions"]
                or (settings["hideOwned"] and show["have"])
                or (settings["hideSeen"] and mark.get("seen"))
                or mark.get("skip")
            )

        result = {}
        for name in wanted:
            shows = [
                {**s, "image": posters.get(s["key"], ""), "rank": i}
                for i, s in enumerate(self.owned(found.get(name, [])), 1)
            ]
            result[name] = [s for s in shows if not hidden(s)]
        return result


def region_of(name):
    return next((region for region, names in REGIONS.items() if name in names), "其他")


class Queue:
    """Downloads one episode at a time in a background thread."""

    def __init__(self, output):
        self.output = output
        self.items = []
        self.paused = False
        self._ids = itertools.count(1)
        self._changed = threading.Condition()

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def state(self):
        with self._changed:
            return {"paused": self.paused, "items": [dict(i) for i in self.items]}

    def add(self, show, episodes):
        with self._changed:
            busy = {i["key"] for i in self.items if i["status"] in ("wait", "active")}
            fresh = [e for e in episodes if e["key"] not in busy]
            keys = {e["key"] for e in fresh}
            self.items = [i for i in self.items if i["key"] not in keys]
            self.items += [
                {"id": next(self._ids), "show": show["title"], "showKey": show["key"],
                 "key": e["key"], "name": e["name"], "status": "wait",
                 "done": 0, "total": 0, "size": 0, "error": ""}
                for e in fresh
            ]  # fmt: skip
            self._changed.notify_all()

    def pause(self, paused):
        """Pausing lets the current episode finish and holds the rest."""
        with self._changed:
            self.paused = paused
            self._changed.notify_all()

    def remove(self, item_id):
        with self._changed:
            for i in self.items:
                if i["id"] == item_id and i["status"] == "active":
                    i["status"] = "cancel"  # the progress callback notices this
            self.items = [i for i in self.items if i["id"] != item_id or i["status"] == "cancel"]

    def retry(self, item_id):
        with self._changed:
            for i in self.items:
                if i["id"] == item_id and i["status"] == "fail":
                    i.update(status="wait", done=0, total=0, error="")
            self._changed.notify_all()

    def clear_done(self):
        with self._changed:
            self.items = [i for i in self.items if i["status"] != "done"]

    def delete(self, title, names):
        """Move downloaded episodes to the Trash, and forget them in the list."""
        folder = d.episode_path(self.output, title, "").parent
        show = next((s for s in library(self.output) if s["title"] == folder.name), None)
        names = {d.safe_name(n) for n in names}
        if not names or not show or not names <= set(show["episodes"]):
            raise d.DownloadError("文件不在了，可能已经删除")
        files = [d.episode_path(self.output, title, n) for n in sorted(names)]
        with self._changed:
            busy = any(
                d.safe_name(i["show"]) == folder.name and i["status"] in ("wait", "active", "cancel")
                for i in self.items
            )
            others = {f for f in folder.iterdir() if f.name != ".DS_Store"} - set(files)
            trash([folder] if not others and not busy else files)
            self.items = [
                i for i in self.items
                if i["status"] != "done" or d.safe_name(i["show"]) != folder.name
                or d.safe_name(i["name"]) not in names
            ]  # fmt: skip

    def _next(self):
        with self._changed:
            while True:
                item = next((i for i in self.items if i["status"] == "wait"), None)
                if item and not self.paused:
                    item["status"] = "active"
                    return item
                self._changed.wait()

    def _run(self):
        while True:
            self._download(self._next())

    def _download(self, item):
        def progress(done, total):
            if item["status"] == "cancel":
                raise Cancelled
            item.update(done=done, total=total)

        try:
            target = d.episode_path(self.output, item["show"], item["name"])
            if not target.exists():
                fetch_and_save(item, target, progress)
            result = {"status": "done", "size": target.stat().st_size}
        except Cancelled:
            result = None
        except d.DownloadError as e:
            result = {"status": "fail", "error": str(e)}
        except Exception as e:
            traceback.print_exc()
            result = {"status": "fail", "error": f"意外错误：{type(e).__name__}"}
        with self._changed:
            if result:
                item.update(result)
            else:
                self.items.remove(item)


def trash(paths):
    """Never deletes for good: the user can take things back out of the Trash."""
    try:
        subprocess.run(["/usr/bin/trash", *map(str, paths)], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        raise d.DownloadError("没能移到废纸篓，文件没有删除") from None


def disk(folder):
    """Room on the disk the downloads go to, in bytes. The folder may not exist yet."""
    usage = shutil.disk_usage(next(p for p in (folder, *folder.parents) if p.exists()))
    return {"free": usage.free, "total": usage.total}


def library(output):
    shows = []
    for folder in sorted(output.iterdir()) if output.is_dir() else []:
        prefix = f"{folder.name} - "
        files = [
            f for f in sorted(folder.glob("*.mp4"))
            if f.name.startswith(prefix) and not f.name.endswith(".part.mp4")
        ] if folder.is_dir() else []  # fmt: skip
        if files:
            shows.append({
                "title": folder.name,
                "episodes": [f.stem.removeprefix(prefix) for f in files],
                "size": sum(f.stat().st_size for f in files),
            })  # fmt: skip
    return shows


def valid_kind(value):
    if value not in d.KINDS:
        raise ValueError("bad kind")
    return value


def valid_browse(query):
    """Check the category filters from the page; leave out the ones not set."""
    wanted = {k: v for k, v in query.items() if v}
    page = int(wanted.pop("page", 1))
    if wanted.get("kind") not in d.BROWSE_KINDS or not 1 <= page <= 1000:
        raise ValueError("bad kind or page")
    for name, value in wanted.items():
        if name == "genre":
            if not re.fullmatch(r"[0-9]{1,6}", value):
                raise ValueError("bad genre")
        elif name != "kind" and value not in d.FILTERS[name]:
            raise ValueError(name)
    return {**wanted, "page": page}


def valid_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[\w-]{1,64}", value):
        raise ValueError("bad key")
    return value


def byte_range(header, size):
    """'bytes=5-9' -> (5, 9), clipped to the file. None when there is no usable range."""
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", header or "")
    if not m or not (m[1] or m[2]):
        return None
    if not m[1]:  # the last N bytes
        return max(0, size - int(m[2])), size - 1
    return int(m[1]), min(int(m[2] or size), size - 1)


class Handler(BaseHTTPRequestHandler):
    queue = settings = lists = profile = brain = assistant = seasons = series = None  # set by make_server

    def _allowed(self):
        """Only this page may talk to the server, not other sites in the browser."""
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        origin = self.headers.get("Origin")
        # A <video> or frame on another site sends no Origin, but these headers give it
        # away. Following a link to the page itself is fine.
        elsewhere = self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site")
        opened = self.path.split("?")[0] == "/" and self.headers.get("Sec-Fetch-Dest") == "document"
        return (
            self.headers.get("Host") in hosts
            and (origin is None or origin in {f"http://{h}" for h in hosts})
            and (opened or not elsewhere)
        )

    def _send(self, status, body, kind="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_video(self, query):
        """Stream an episode. Ranges are what make seeking work."""
        if not self._allowed():
            return self._send(403, {"error": "forbidden"})
        path = d.episode_path(self.queue.output, query.get("title", ""), query.get("name", ""))
        try:
            file = path.open("rb")
        except OSError:
            return self._send(404, {"error": "文件不在了，可能被移动或删除"})
        with file:
            size = path.stat().st_size
            wanted = byte_range(self.headers.get("Range"), size)
            start, end = wanted or (0, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                return self.end_headers()
            self.send_response(206 if wanted else 200)
            if wanted:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            file.seek(start)
            left = end - start + 1
            try:
                while left and (chunk := file.read(min(left, 1 << 18))):
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except ConnectionError:
                self.close_connection = True  # the player seeked or closed; normal

    def _answer(self, action):
        if not self._allowed():
            return self._send(403, {"error": "forbidden"})
        try:
            self._send(200, action())
        except d.DownloadError as e:
            self._send(502, {"error": str(e)})
        except (KeyError, TypeError, ValueError):
            self._send(400, {"error": "请求格式不对"})
        except Exception as e:
            traceback.print_exc()
            self._send(500, {"error": f"意外错误：{type(e).__name__}"})

    def do_GET(self):
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        output = self.queue.output
        if url.path == "/":
            if not self._allowed():
                return self._send(403, {"error": "forbidden"})
            return self._send(200, INDEX.read_bytes(), "text/html")
        if url.path == "/video":
            return self._send_video(query)
        routes = {
            "/api/info": lambda: {
                "site": d.SITE, "domain": d.DOMAIN, "folder": str(output),
                "kinds": list(d.BROWSE_KINDS), "season": seasons.current(),
                "firstYear": seasons.FIRST_YEAR, "filters": {k: list(v) for k, v in d.FILTERS.items()},
            },
            "/api/browse": lambda: self.lists.browse(valid_browse(query)),
            "/api/search": lambda: d.search(query["q"]),
            "/api/episodes": lambda: [
                {**e, "number": d.episode_number(e["name"]),
                 "have": d.episode_path(output, query["title"], e["name"]).exists()}
                for e in fetch_episodes(valid_key(query["key"]))
            ],
            "/api/state": self.queue.state,
            "/api/disk": lambda: disk(output),
            "/api/library": lambda: library(output),
            "/api/settings": self.settings.reply,
            "/api/recommend": lambda: self.lists.recommend(
                valid_kind(query["kind"]), self.settings.values
            ),
            "/api/season": lambda: self._season(query),
            "/api/season/site": lambda: self._season_on_site(query),
            "/api/series": lambda: self._series(query),
            "/api/profile": self.profile.reply,
            "/api/brain": self.brain.reply,
            "/api/home": self.assistant.home,
            "/api/home/genres": lambda: self.assistant.by_genre(int(query["page"])),
            "/api/ai": lambda: {"stage": self.assistant.stage},
        }  # fmt: skip
        if url.path not in routes:
            return self._send(404, {"error": "not found"})
        self._answer(routes[url.path])

    def do_POST(self):
        if self.headers.get("Content-Type") != "application/json":
            return self._send(415, {"error": "json only"})
        raw = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1_000_000))

        def action():
            body = json.loads(raw)
            if self.path == "/api/download":
                show = {"key": valid_key(body["key"]), "title": str(body["title"])}
                self.queue.add(
                    show,
                    [{"key": valid_key(e["key"]), "name": str(e["name"])} for e in body["episodes"]],
                )
            elif self.path == "/api/pause":
                self.queue.pause(bool(body["paused"]))
            elif self.path == "/api/remove":
                self.queue.remove(body["id"])
            elif self.path == "/api/delete":
                self.queue.delete(str(body["title"]), [str(n) for n in body["episodes"]])
            elif self.path == "/api/retry":
                self.queue.retry(body["id"])
            elif self.path == "/api/clear":
                self.queue.clear_done()
            elif self.path == "/api/settings":
                self.settings.update(body)
                return self.settings.reply()
            elif self.path == "/api/mark":
                change = {k: body[k] for k in ("seen", "stars", "skip", "fav") if k in body}
                self.profile.mark(body["show"], self.lists.known(), **change)
                return self.profile.reply()
            elif self.path == "/api/taste":
                self.profile.taste(body["text"], body["like"])
                return self.profile.reply()
            elif self.path == "/api/portrait":
                self.assistant.portrait()
                return self.profile.reply()
            elif self.path == "/api/brain":
                if "key" in body:
                    self.brain.connect(body["key"])
                else:
                    self.brain.choose(body["use"], body.get("model"))
                return self.brain.reply()
            elif self.path == "/api/ai":
                return self.assistant.reply(body)
            elif self.path == "/api/series/names":
                return self._series(body, ask=True)
            elif self.path == "/api/season/names":
                ids = body["ids"]
                if not isinstance(ids, list) or not all(type(i) is int for i in ids[:200]):
                    raise ValueError("bad ids")
                return self._cards(self.seasons.by_other_names(set(ids[:200])))
            elif self.path == "/api/home":
                return self.assistant.pick_home(
                    body["mode"], [str(t)[:80] for t in body.get("told", [])]
                )
            elif self.path == "/api/open":
                self._show_folder(str(body["title"]))
            else:
                raise ValueError("unknown action")
            return self.queue.state()

        self._answer(action)

    def _season(self, query):
        """One season's shows by score, in the regions the user wants; "top" asks for fewer."""
        top = int(query.get("top", seasons.SHOWS))
        if top < 1:
            raise ValueError("bad top")
        regions = self.settings.values["regions"]
        shows = self.seasons.top(int(query["year"]), int(query["quarter"]))
        return [s for s in shows if s["region"] in regions][:top]

    def _season_on_site(self, query):
        """Where the site has them: {id: card or None}, without those not known yet."""
        season = self.seasons.top(int(query["year"]), int(query["quarter"]))
        return self._cards(self.seasons.on_site(self._season(query), season))

    def _series(self, show, ask=False):
        card = {k: str(show.get(k) or "")[:200] for k in ("title", "kind", "year", "status", "image")}
        if not card["title"]:
            raise ValueError("no title")
        found = self.series.of({**card, "key": valid_key(show["key"])}, ask)
        rows = [r for r in found["parts"] if r["site"]]
        for row, site in zip(rows, self.lists.owned([r["site"] for r in rows])):
            row["site"] = site
        return found

    def _cards(self, found):
        cards = {c["key"]: c for c in self.lists.owned([m for m in found.values() if m])}
        return {i: m and cards[m["key"]] for i, m in found.items()}

    def _show_folder(self, title):
        path = d.episode_path(self.queue.output, title, "").parent
        if not path.exists():
            raise d.DownloadError("文件不在了，可能被移动或删除")
        subprocess.run(["open", str(path)], check=False)

    def log_message(self, *args):
        pass


def make_server(output, port, folder=d.ROOT):
    """folder holds the user's own files: settings.json, profile.json and ai.json."""
    queue = Queue(output)
    settings, profile = Settings(folder / "settings.json"), Profile(folder / "profile.json")
    lists = SiteLists(output, profile)
    brain = ai.Brain(folder / "ai.json")
    season_lists = seasons.Seasons(folder / "seasons.json", brain.ask)
    parts = {
        "queue": queue,
        "settings": settings,
        "profile": profile,
        "lists": lists,
        "brain": brain,
        "seasons": season_lists,
        "series": series.Series(folder / "series.json", season_lists),
        "assistant": ai.Assistant(brain, lists, profile, settings, lambda: library(output)),
    }
    handler = type("BoundHandler", (Handler,), parts)
    return ThreadingHTTPServer(("127.0.0.1", port), handler), queue


def main():
    p = argparse.ArgumentParser(description="动漫下载器网页版")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--output", type=Path, default=d.ROOT / "downloads", help="保存位置")
    p.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    args = p.parse_args()
    try:
        server, queue = make_server(args.output.resolve(), args.port)
    except OSError:
        raise SystemExit(f"端口 {args.port} 被占用，可能已经在运行。换一个：--port 8766") from None
    queue.start()
    url = f"http://127.0.0.1:{args.port}"
    print(f"动漫下载器：{url}（按 Ctrl+C 退出）", flush=True)
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")


if __name__ == "__main__":
    main()
