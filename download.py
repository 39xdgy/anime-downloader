"""Search a show by title and save its episodes as mp4 files.

    uv run download.py "鬼灭之刃" --episodes 1-3
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin
from urllib.request import Request, urlopen

ROOT = Path(__file__).parent
DOMAIN = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))["domain"]
SITE = f"https://www.{DOMAIN}"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Origin": SITE,
    "Referer": f"{SITE}/",
}
PAGE_TIMEOUT = 30  # seconds to wait for the play page to request what we need
SEGMENT_WORKERS = 4
SEGMENT_TRIES = 4


class DownloadError(Exception):
    """A problem worth showing to the user without a traceback."""


# ---------- plain helpers ----------


def parse_ranges(text):
    """'1-3,5' -> {1, 2, 3, 5}; 'all' -> None."""
    if text.strip().lower() == "all":
        return None
    wanted = set()
    for part in text.split(","):
        m = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+)\s*)?", part)
        if not m:
            raise ValueError(f"看不懂集数 {part!r}，例子：1-3,5 或 all")
        start, end = int(m[1]), int(m[2] or m[1])
        if end < start:
            raise ValueError(f"集数范围反了：{part.strip()}")
        wanted.update(range(start, end + 1))
    return wanted


def episode_number(name):
    """'01' or '第1集' -> 1; names such as '576P' or 'OVA' -> None."""
    m = re.fullmatch(r"第?(\d+)[集话話期]?", name.strip())
    return int(m[1]) if m else None


def select_episodes(episodes, wanted):
    """Pick episodes by number. A film has one entry, so it is always picked."""
    if wanted is None or len(episodes) == 1:
        return episodes
    return [e for e in episodes if episode_number(e["name"]) in wanted]


def safe_name(text):
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", text).strip(" .") or "untitled"


def episode_path(output, title, name):
    folder = safe_name(title)
    return output / folder / f"{folder} - {safe_name(name)}.mp4"


def parse_playlist(text, base_url):
    """Return (segment URLs, total seconds) of an HLS media playlist."""
    key = re.search(r"#EXT-X-KEY:METHOD=([^,\s]+)", text)
    if key and key[1] != "NONE":
        raise DownloadError(f"视频是加密的（{key[1]}），不支持下载")
    lines = [line.strip() for line in text.splitlines()]
    urls = [urljoin(base_url, line) for line in lines if line and not line.startswith("#")]
    seconds = sum(float(s) for s in re.findall(r"#EXTINF:([\d.]+)", text))
    if not urls:
        raise DownloadError("播放列表是空的")
    return urls, seconds


# ---------- network ----------


def fetch(url, tries=SEGMENT_TRIES):
    for attempt in range(1, tries + 1):
        try:
            with urlopen(Request(url, headers=HEADERS), timeout=30) as r:
                body = r.read()
                length = r.headers.get("Content-Length")
                if not body or (length and int(length) != len(body)):
                    raise OSError("incomplete response")
                return body
        except (URLError, OSError) as e:
            if isinstance(e, HTTPError) and e.code in (401, 403, 404, 410):
                raise DownloadError(f"服务器拒绝了请求（HTTP {e.code}），链接可能过期") from e
            if attempt == tries:
                raise DownloadError(f"网络错误，重试 {tries} 次后放弃：{e}") from e
            time.sleep(attempt)


def search(title):
    query = urlencode(
        {"tags": title, "orderby": 4, "page": 1, "size": 20, "desc": 1, "isserial": -1, "v": 1}
    )
    data = json.loads(fetch(f"https://rankv21.{DOMAIN}/v3/list/briefsearch?{query}"))
    info = (data.get("data") or {}).get("info") or []
    return [
        {
            "key": r["contxt"],
            "title": r["title"],
            "kind": r.get("atypeName") or "",
            "year": (r.get("postTime") or "")[:4],
            # Films come back as "720P集全", which is neither a count nor what we can get.
            "status": re.sub(r"^\d+P集全$", "单集", r.get("lastName") or "", flags=re.I),
            # The "…s.gif" thumbnails it returns are mostly 404; the full image is not.
            "image": re.sub(r"s(\.\w+)$", r"\1", r.get("imgPath") or ""),
        }
        for r in (info[0].get("result") or [] if info else [])
    ]


class Site:
    """Opens play pages in headless Chrome and reads what the page itself loads.

    The page signs its own API requests, so nothing here depends on how.
    """

    def __enter__(self):
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(channel="chrome", headless=True)
        except Exception:
            self._pw.stop()
            raise
        return self

    def __exit__(self, *exc):
        self._browser.close()
        self._pw.stop()

    def _watch(self, path, matches, read):
        """Open a page; return the first non-None read(response) among matching URLs."""
        page = self._browser.new_page()
        seen = []
        page.on("response", lambda r: seen.append(r) if matches(r.url) else None)
        try:
            page.goto(SITE + path, wait_until="commit", timeout=PAGE_TIMEOUT * 1000)
            deadline = time.monotonic() + PAGE_TIMEOUT
            while time.monotonic() < deadline:
                while seen:
                    found = read(seen.pop(0))
                    if found is not None:
                        return found
                page.wait_for_timeout(100)
            return None
        finally:
            page.close()

    def episodes(self, show_key):
        """Full episode list. (The search API leaves out the middle of long lists.)"""

        def read(response):
            info = (response.json().get("data") or {}).get("info") or []
            items = info[0].get("playList") if info else None
            return [{"key": e["key"], "name": e["name"]} for e in items] if items else None

        found = self._watch(f"/play/{show_key}", lambda u: "/video/languagesplaylist" in u, read)
        if not found:
            raise DownloadError("没拿到剧集列表，网站可能改版了")
        return found

    def playlist(self, show_key, episode_key):
        """(playlist text, playlist URL) that the player loads for one episode."""

        def read(response):
            if response.status != 200:
                return None
            text = response.text()
            return (text, response.url) if "#EXTINF" in text else None

        found = self._watch(
            f"/play/{show_key}?id={episode_key}",
            lambda u: ".m3u8" in u or "playlist/" in u,
            read,
        )
        if not found:
            raise DownloadError("播放页没有加载视频，这一集可能需要会员或已下架")
        return found


# ---------- saving ----------


def video_seconds(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True,
        text=True,
    )
    try:
        return float(out.stdout)
    except ValueError:
        return 0.0


def print_progress(done, total):
    if sys.stdout.isatty():
        end = "\r" + " " * 30 + "\r" if done == total else ""
        print(f"\r    {done}/{total} 分片{end}", end="", flush=True)


def save_episode(playlist_text, playlist_url, target, progress=print_progress):
    """Download every segment, join them, and only then create `target`.

    `progress(done, total)` runs after each segment; raising from it cancels.
    """
    urls, seconds = parse_playlist(playlist_text, playlist_url)
    target.parent.mkdir(parents=True, exist_ok=True)
    joined = target.with_suffix(".part.ts")
    remuxed = target.with_suffix(".part.mp4")
    pool = ThreadPoolExecutor(SEGMENT_WORKERS)
    try:
        with joined.open("wb") as out:
            # map() keeps the order and re-raises the first failure
            for done, body in enumerate(pool.map(fetch, urls), 1):
                out.write(body)
                progress(done, len(urls))
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(joined), "-c", "copy",
             "-movflags", "+faststart", str(remuxed)],
            capture_output=True,
            text=True,
        )  # fmt: skip
        if result.returncode:
            raise DownloadError(f"ffmpeg 合并失败：{result.stderr.strip()[-300:]}")
        actual = video_seconds(remuxed)
        if abs(actual - seconds) > max(5, seconds * 0.01):
            raise DownloadError(f"时长不对：应为 {seconds:.0f} 秒，实际 {actual:.0f} 秒")
        remuxed.replace(target)
    finally:
        pool.shutdown(cancel_futures=True)
        joined.unlink(missing_ok=True)
        remuxed.unlink(missing_ok=True)


# ---------- command line ----------


def choose(shows, pick):
    for i, s in enumerate(shows, 1):
        print(f"{i:>3}. {s['title']}  [{s['kind']} {s['year']}] {s['status']}")
    if pick is None:
        if not sys.stdin.isatty():
            raise DownloadError("请用 --pick 指定第几个结果")
        answer = input("选哪一个？[1] ").strip() or "1"
        if not answer.isdigit():
            raise DownloadError("请输入数字")
        pick = int(answer)
    if not 1 <= pick <= len(shows):
        raise DownloadError(f"没有第 {pick} 个结果")
    return shows[pick - 1]


def run(args):
    wanted = parse_ranges(args.episodes)
    missing = [tool for tool in ("ffmpeg", "ffprobe") if not shutil.which(tool)]
    if missing:
        raise DownloadError(f"缺少 {'、'.join(missing)}，先运行：brew install ffmpeg")

    shows = search(args.title)
    if not shows:
        raise DownloadError(f"没有搜到「{args.title}」")
    show = choose(shows, args.pick)

    failed = []
    with Site() as site:
        episodes = site.episodes(show["key"])
        print(f"\n{show['title']}：共 {len(episodes)} 集")
        if args.list:
            print("  " + "  ".join(e["name"] for e in episodes))
            return 0
        selected = select_episodes(episodes, wanted)
        if not selected:
            raise DownloadError(f"没有符合 {args.episodes} 的集数，用 --list 看全部")

        for e in selected:
            target = episode_path(args.output, show["title"], e["name"])
            if target.exists():
                print(f"  {e['name']}  已存在，跳过")
                continue
            started = time.monotonic()
            try:
                save_episode(*site.playlist(show["key"], e["key"]), target)
            except DownloadError as err:
                print(f"  {e['name']}  失败：{err}")
                failed.append(e["name"])
                continue
            size = target.stat().st_size / 1e6
            print(f"  {e['name']}  完成  {size:.0f} MB，用时 {time.monotonic() - started:.0f} 秒")
        print(f"\n保存在 {target.parent}")
    if failed:
        print(f"失败 {len(failed)} 集：{'、'.join(failed)}。重新运行同一条命令会只补这些。")
    return 1 if failed else 0


def main():
    p = argparse.ArgumentParser(description="按片名搜索并下载动漫剧集")
    p.add_argument("title", help="片名")
    p.add_argument("--episodes", "-e", default="1", help="集数，如 1-3,5 或 all（默认 1）")
    p.add_argument("--pick", type=int, help="直接选第几个搜索结果，不再询问")
    p.add_argument("--list", action="store_true", help="只列出全部集数，不下载")
    p.add_argument("--output", type=Path, default=ROOT / "downloads", help="保存位置")
    args = p.parse_args()
    try:
        return run(args)
    except (DownloadError, ValueError) as e:
        print(f"错误：{e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已取消", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
