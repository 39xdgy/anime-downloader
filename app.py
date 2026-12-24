"""Local web UI for download.py.

    uv run app.py
"""

import argparse
import itertools
import json
import re
import subprocess
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import download as d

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
    "searchKinds": False,
}


class Cancelled(Exception):
    pass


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
            elif name not in DEFAULTS or not isinstance(value, bool):
                raise ValueError(name)
            values[name] = value
        return values

    def update(self, changes):
        with self._lock:
            values = self._checked(changes)
            temp = self.path.with_suffix(".tmp")
            temp.write_text(json.dumps(values, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(self.path)
            self.values = values

    def reply(self):
        return {"values": self.values, "choices": CHOICES}


class SiteLists:
    """Recommendations and category pages, each fetched at most once every few hours."""

    def __init__(self):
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

    def browse(self, wanted, output):
        kind = wanted["kind"]

        def load():
            page = fetch_browse(**wanted, need_genres=kind not in self._genres)
            if page.get("genres"):
                self._genres[kind] = page["genres"]
            return page

        page = self._cached(json.dumps(wanted, sort_keys=True), load)
        owned = {s["title"] for s in library(output)}
        return {
            "total": page["total"],
            "genres": self._genres.get(kind, []),
            "shows": [{**s, "have": d.safe_name(s["title"]) in owned} for s in page["shows"]],
        }

    def recommend(self, kind, settings, output):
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
        owned = {s["title"] for s in library(output)}
        result = {}
        for name in wanted:
            shows = [
                {**s, "image": posters.get(s["key"], ""), "have": d.safe_name(s["title"]) in owned,
                 "rank": i}
                for i, s in enumerate(found.get(name, []), 1)
                if region_of(s["region"]) in settings["regions"]
            ]  # fmt: skip
            result[name] = [s for s in shows if not (settings["hideOwned"] and s["have"])]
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
    queue = settings = lists = None  # set by make_server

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
                "kinds": list(d.BROWSE_KINDS), "filters": {k: list(v) for k, v in d.FILTERS.items()},
            },
            "/api/browse": lambda: self.lists.browse(valid_browse(query), output),
            "/api/search": lambda: d.search(query["q"]),
            "/api/episodes": lambda: [
                {**e, "number": d.episode_number(e["name"]),
                 "have": d.episode_path(output, query["title"], e["name"]).exists()}
                for e in fetch_episodes(valid_key(query["key"]))
            ],
            "/api/state": self.queue.state,
            "/api/library": lambda: library(output),
            "/api/settings": self.settings.reply,
            "/api/recommend": lambda: self.lists.recommend(
                valid_kind(query["kind"]), self.settings.values, output
            ),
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
            elif self.path == "/api/retry":
                self.queue.retry(body["id"])
            elif self.path == "/api/clear":
                self.queue.clear_done()
            elif self.path == "/api/settings":
                self.settings.update(body)
                return self.settings.reply()
            elif self.path == "/api/open":
                self._show_folder(str(body["title"]))
            else:
                raise ValueError("unknown action")
            return self.queue.state()

        self._answer(action)

    def _show_folder(self, title):
        path = d.episode_path(self.queue.output, title, "").parent
        if not path.exists():
            raise d.DownloadError("文件不在了，可能被移动或删除")
        subprocess.run(["open", str(path)], check=False)

    def log_message(self, *args):
        pass


def make_server(output, port, settings_path=d.ROOT / "settings.json"):
    queue = Queue(output)
    parts = {
        "queue": queue,
        "settings": Settings(settings_path),
        "lists": SiteLists(),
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
