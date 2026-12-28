"""Search a show by title and save its episodes as mp4 files.

    uv run download.py "鬼灭之刃" --episodes 1-3
"""

import argparse
import html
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
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).parent
CONFIG = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))
DOMAIN = CONFIG["domain"]
SITE = f"https://www.{DOMAIN}"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Origin": SITE,
    "Referer": f"{SITE}/",
}
PAGE_TIMEOUT = 30  # seconds to wait for the play page to request what we need
SEGMENT_WORKERS = 4
# What the site can recommend: name -> (its page, its category id)
KINDS = {
    "动漫": ("anime", "0,1,6"),
    "电影": ("movie", "0,1,3"),
    "电视剧": ("drama", "0,1,4"),
    "综艺": ("variety", "0,1,5"),
}
# The site's category page, minus video quality (logged out you get the free one anyway).
BROWSE_KINDS = KINDS | {"短剧": ("short", "0,1,8"), "纪录片": ("documentary", "0,1,7")}
FILTERS = {
    "region": ["大陆", "香港", "台湾", "日本", "韩国", "欧美", "英国", "泰国", "其它"],
    "language": ["国语", "粤语", "英语", "韩语", "日语", "西班牙语", "法语", "德语", "意大利语",
                 "泰国语", "其它"],
    "year": ["今年", "去年", "更早", "90年代", "80年代", "怀旧"],
    "status": {"全集": "0", "连载中": "1"},
    "sort": {"人气": "2", "评分": "3", "更新时间": "1", "添加时间": "0"},
}  # fmt: skip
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


def tidy(text):
    """The site's description as plain text, one paragraph a line."""
    text = html.unescape(re.sub(r"<[^>]*>", "\n", text or ""))
    lines = (re.sub(r"\s+", " ", line).strip() for line in re.split(r"[\r\n]+|\u3000{2,}", text))
    return "\n".join(line for line in lines if line)


def show_status(name, weekday=""):
    """The site's newest-episode name as something readable."""
    name = name or ""
    if re.fullmatch(r"(\d+P|0+)(集全)?", name, re.I):
        return "单集"  # films: "720P集全" is neither a count nor what we can get
    if name.endswith("集全") and not re.fullmatch(r"\d{1,4}集全", name):
        return "全集"  # the last entry is a named extra, not a number
    if re.fullmatch(r"\d{1,4}", name):
        return f"更新到 {name}" + (f"，{weekday}更新" if weekday else "")
    return name


def show_card(r, kind):
    """One show as the site's lists describe it."""
    return {
        "key": r["key"],
        "title": r["title"],
        "kind": kind,
        "genre": (r.get("cidMapper") or "").replace(",", " "),
        "year": str(r.get("year") or ""),
        "region": r.get("regional") or "",
        "score": r.get("score") or "",
        "status": show_status(r.get("lastName"), r.get("updateweekly")),
        "image": r.get("image") or "",
    }


def browse_path(kind, genre="", region="", language="", year="", status="", sort="人气", page=1):
    """Address of the site's category page with these filters."""
    query = {"region": region, "language": language, "year": year,
             "status": FILTERS["status"].get(status, ""),
             "orderBy": FILTERS["sort"][sort], "page": page if page > 1 else ""}  # fmt: skip
    path = f"/list/{BROWSE_KINDS[kind][0]}" + (f"-{genre}" if genre else "")
    return path + "?" + urlencode({k: v for k, v in query.items() if v != ""})


def hot_lists():
    """{kind: this week's top 10}. The site gives no posters here."""
    query = "cinema=1&pageSize=10&v=1&cacheable=1"
    data = json.loads(fetch(f"https://rankv21.{DOMAIN}/api/list/getAllHotVideoTop?{query}"))
    ranks = {r["cid"]: r["rankList"] for r in (data.get("data") or {}).get("info") or []}
    return {
        kind: [
            {"key": r["link"], "title": r["title"], "kind": kind, "year": str(r.get("year") or ""),
             "region": r.get("regional") or "", "status": "", "image": ""}
            for r in ranks.get(cid) or []
        ]
        for kind, (_, cid) in KINDS.items()
    }  # fmt: skip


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
            "status": show_status(r.get("lastName")),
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

    def _watch(self, path, matches, read, enough=lambda: False):
        """Open a page; return the first non-None read(response) among matching URLs.

        Gives up when enough() says there is no point in waiting longer.
        """
        page = self._browser.new_page()
        seen = []
        page.on("response", lambda r: seen.append(r) if matches(r.url) else None)
        try:
            page.goto(SITE + path, wait_until="commit", timeout=PAGE_TIMEOUT * 1000)
            deadline = time.monotonic() + PAGE_TIMEOUT
            while time.monotonic() < deadline and not enough():
                while seen:
                    found = read(seen.pop(0))
                    if found is not None:
                        return found
                page.wait_for_timeout(100)
            return None
        finally:
            page.close()

    def show(self, show_key):
        """{"about": what it is about, or "", "episodes": all of them}

        (The search API leaves out the middle of long lists.)
        """
        found = {}

        def read(response):
            if "/video/detail" in response.url:
                try:
                    found["about"] = tidy(response.json()["data"]["info"][0]["contxt"])
                except Exception:
                    found["about"] = ""  # nice to have; the episodes matter more
            else:
                info = (response.json().get("data") or {}).get("info") or []
                if items := info[0].get("playList") if info else None:
                    found["episodes"] = [{"key": e["key"], "name": e["name"]} for e in items]
                    found["at"] = time.monotonic()
            return found if "about" in found and "episodes" in found else None

        self._watch(
            f"/play/{show_key}",
            lambda u: "/video/languagesplaylist" in u or "/video/detail" in u,
            read,
            lambda: "at" in found and time.monotonic() > found["at"] + 3,
        )
        if "episodes" not in found:
            raise DownloadError("没拿到剧集列表，网站可能改版了")
        return {"about": found.get("about", ""), "episodes": found["episodes"]}

    def episodes(self, show_key):
        return self.show(show_key)["episodes"]

    def recommendations(self, kind):
        """{"guess": …, "new": …}: the public lists on the site's page for this kind."""
        names = {"/List/GuessYouLike": "guess", "/list/GetLastAdd": "new"}
        lists = {}

        def read(response):
            name = next(n for part, n in names.items() if part in response.url)
            info = (response.json().get("data") or {}).get("info") or []
            lists[name] = [show_card(r, kind) for r in info]
            return lists if len(lists) == len(names) else None

        self._watch(f"/{KINDS[kind][0]}", lambda u: any(part in u for part in names), read)
        if not any(lists.values()):
            raise DownloadError("没拿到推荐，网站可能改版了")
        return lists

    def browse(self, kind, genre="", page=1, need_genres=True, **filters):
        """One page of the site's category listing: {"total", "shows", "genres"}."""
        cid = BROWSE_KINDS[kind][1] + (f",{genre}" if genre else "")
        found = {}

        def read(response):
            info = (response.json().get("data") or {}).get("info") or []
            if "/list/AllVideoType" in response.url:
                found["genres"] = [{"id": str(g["id"]), "name": g["className"]} for g in info]
            else:
                asked = dict(parse_qsl(urlsplit(response.url).query))
                if asked.get("cid") != cid or asked.get("page") != str(page):
                    return None  # the page's first request, before it applied our filters
                found["total"] = info[0]["recordcount"] if info else 0
                found["shows"] = [show_card(r, kind) for r in info[0]["result"]] if info else []
            return found if "shows" in found and ("genres" in found or not need_genres) else None

        self._watch(
            browse_path(kind, genre, page=page, **filters),
            lambda u: "/api/list/Search" in u or "/list/AllVideoType" in u,
            read,
        )
        if "shows" not in found:
            raise DownloadError("没拿到分类列表，网站可能改版了")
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
