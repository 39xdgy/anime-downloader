"""Local web UI for download.py.

    uv run app.py
"""

import argparse
import itertools
import json
import re
import subprocess
import threading
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import download as d

INDEX = d.ROOT / "web" / "index.html"


class Cancelled(Exception):
    pass


def fetch_episodes(show_key):
    with d.Site() as site:
        return site.episodes(show_key)


def fetch_and_save(item, target, progress):
    with d.Site() as site:
        playlist = site.playlist(item["showKey"], item["key"])
    d.save_episode(*playlist, target, progress)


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


def valid_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[\w-]{1,64}", value):
        raise ValueError("bad key")
    return value


class Handler(BaseHTTPRequestHandler):
    queue = None  # set by make_server

    def _allowed(self):
        """Only this page may talk to the server, not other sites in the browser."""
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        origin = self.headers.get("Origin")
        return self.headers.get("Host") in hosts and (
            origin is None or origin in {f"http://{h}" for h in hosts}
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
        routes = {
            "/api/info": lambda: {"site": d.SITE, "domain": d.DOMAIN, "folder": str(output)},
            "/api/search": lambda: d.search(query["q"]),
            "/api/episodes": lambda: [
                {**e, "number": d.episode_number(e["name"]),
                 "have": d.episode_path(output, query["title"], e["name"]).exists()}
                for e in fetch_episodes(valid_key(query["key"]))
            ],
            "/api/state": self.queue.state,
            "/api/library": lambda: library(output),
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
            elif self.path == "/api/open":
                self._open(str(body["title"]), body.get("name"))
            else:
                raise ValueError("unknown action")
            return self.queue.state()

        self._answer(action)

    def _open(self, title, name):
        """Play one episode, or show the folder when no episode is named."""
        path = d.episode_path(self.queue.output, title, str(name or ""))
        path = path if name else path.parent
        if not path.exists():
            raise d.DownloadError("文件不在了，可能被移动或删除")
        subprocess.run(["open", str(path)], check=False)

    def log_message(self, *args):
        pass


def make_server(output, port):
    queue = Queue(output)
    handler = type("BoundHandler", (Handler,), {"queue": queue})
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
