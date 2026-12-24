"""The best rated anime of each season: scores from Bangumi (bgm.tv), matched to the site."""

import html
import json
import re
import threading
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, timedelta
from urllib.error import URLError
from urllib.request import Request, urlopen

import download as d

API = "https://api.bgm.tv/v0/search/subjects"
FIRST_YEAR = 1990
SHOWS = 30  # length of one season's list
VOTES = 300  # fewer people than this and a score says little
FEW_VOTES = 100  # for the season on air now, and for old ones with few votes
EARLY = timedelta(days=10)  # a show that starts this close to the next season belongs to it
KEEP_HOURS = {True: 6, False: 24 * 7}  # by whether the season is still on air
FIND_SECONDS = 12
REGIONS = {"日本": "日本", "中国": "大陆", "韩国": "韩国", "欧美": "欧美", "美国": "欧美"}
DIGITS = "一二三四五六七八九十"
SEASON = re.compile(
    rf"第([0-9]+|[{DIGITS}])(?:[季期]|部(?!分))"  # "第2部分" is half a season, not the second
    r"|season ?([0-9])|([2-9])(?:nd|rd|th) season|(?<=[^\W\d])\s*([2-9])$"
)
# Cut-down extras that share the name, and the good score, of the real show.
EXTRAS = re.compile("短篇|小剧场|迷你|编集版|总集篇")


def current(today=None):
    today = today or date.today()
    return today.year, (today.month + 2) // 3


def span(year, quarter):
    """First day of the season and first day after it."""
    after = (year, quarter * 3 + 1) if quarter < 4 else (year + 1, 1)
    return date(year, quarter * 3 - 2, 1) - EARLY, date(*after, 1) - EARLY


def ask(first, after, votes, offset):
    body = {
        "keyword": "",
        "sort": "score",
        "filter": {
            "type": [2],
            "air_date": [f">={first}", f"<{after}"],
            "rating_count": [f">={votes}"],
            "nsfw": False,
        },
    }
    headers = {"User-Agent": "anime-season-list/1.0", "Content-Type": "application/json"}
    url = f"{API}?limit=20&offset={offset}"
    for last in (False, True):
        try:
            with urlopen(Request(url, json.dumps(body).encode(), headers), timeout=15) as r:
                return json.load(r)
        except (URLError, OSError, ValueError) as e:
            if last:
                raise d.DownloadError("Bangumi 没有回应，过一会儿再试") from e
            time.sleep(1)


def describe(subject):
    tags = subject.get("meta_tags") or []
    aliases = []
    for row in subject.get("infobox") or []:
        if row.get("key") == "别名":
            value = row["value"]
            aliases = [v.get("v", "") for v in value] if isinstance(value, list) else [value]
    return {
        "id": subject["id"],
        "title": html.unescape(subject.get("name_cn") or subject["name"]),
        "aliases": [html.unescape(a) for a in [subject["name"], *aliases] if a],
        "date": subject["date"],
        "score": subject["rating"]["score"],
        "votes": subject["rating"]["total"],
        "region": next((REGIONS[t] for t in REGIONS if t in tags), "其他"),
        "image": (subject.get("images") or {}).get("common") or "",
    }


def top_rated(year, quarter):
    first, after = span(year, quarter)

    def collect(votes):
        shows, offset, total = [], 0, 1
        while offset < total and len(shows) < SHOWS:
            page = ask(first, after, votes, offset)
            total, data = page["total"], page["data"]
            if not data:
                break
            offset += len(data)
            found = [describe(s) for s in data if s.get("platform") in ("TV", "WEB")]
            shows += [s for s in found if not EXTRAS.search(s["title"])]
        return shows

    shows = collect(FEW_VOTES if (year, quarter) == current() else VOTES)
    if len(shows) < 10 and (year, quarter) != current():
        shows = collect(FEW_VOTES)
    shows.sort(key=lambda s: (-s["score"], -s["votes"]))
    return shows[:SHOWS]


# ---------- the same show on the site ----------


def parts(title):
    """'无职转生 第三季 ～副标题～' -> ('无职转生副标题', 3). No season -> 0."""
    title = unicodedata.normalize("NFKC", title).casefold()
    m = SEASON.search(title)
    season = 0
    if m:
        number = next(g for g in m.groups() if g)
        season = int(number) if number.isdecimal() else DIGITS.index(number) + 1
        title = title[: m.start()] + title[m.end() :]
    return "".join(c for c in title if c.isalnum()), season


def alike(a, b):
    """How much of two names is the same characters, 0 to 1; translations reorder words."""
    return 2 * (Counter(a) & Counter(b)).total() / max(1, len(a) + len(b))


def same_show(show, results):
    """The result that is this very season, or None. A wrong season is worse than none."""
    names = [parts(t) for t in (show["title"], *show["aliases"])]
    said = names[0][1]  # in the title itself; other names may count the seasons differently
    season = said or next((s for _, s in names if s), 0)
    names = [n for n, _ in names if n]
    year, best = int(show["date"][:4]), (0, None)
    for r in results:
        if r["kind"] != "动漫":
            continue
        name, theirs = parts(r["title"])
        apart = abs(int(r["year"]) - year) if r["year"].isdecimal() else 1
        close = max(alike(n, name) for n in names)
        if max(season, 1) == max(theirs, 1):
            near = 1 if theirs > 1 else 2  # the site's years are sometimes off
            good = (name in names and apart <= near) or (close >= 0.6 and apart == 0)
        else:  # "寄宿学校篇" there, "第4季" here
            begins = len(name) > 1 and any(n.startswith(name) for n in names)
            good = not said and theirs > 1 and apart == 0 and (begins or close >= 0.8)
        score = close + (name in names) + (apart == 0) + (season == theirs) / 2
        if good and score > best[0]:
            best = (score, r)
    return best[1]


def find(show):
    """Look the show up on the site under its usual name, then under shorter or other ones."""
    title = show["title"]
    # The site finds nothing for "摇曳露营△", so stop at the first symbol.
    head = re.split(r"第[0-9" + DIGITS + r"]+[季期部]|[^\w・]", title.strip("【[ "))[0]
    other = [a for a in show["aliases"] if re.search(r"[\u4e00-\u9fff]", a)
             and not re.search(r"[\u3040-\u30ff]", a)]  # fmt: skip
    asked = [title, *([head] if len(head) > 1 else []), *other[:2]]
    for query in dict.fromkeys(asked):
        match = same_show(show, d.search(query))
        if match:
            return match
    return None


class Seasons:
    """Season lists are kept in a file: Bangumi can take ten seconds to answer."""

    def __init__(self, path):
        self.path = path
        self._found = {}
        try:
            self._lists = dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, TypeError, ValueError):
            self._lists = {}
        self._lock = threading.Lock()
        self._busy = {}  # one lock per season, so two requests do not fetch it twice
        self._pool = ThreadPoolExecutor(8)

    def top(self, year, quarter):
        now = current()
        if not (FIRST_YEAR, 1) <= (year, quarter) <= now or not 1 <= quarter <= 4:
            raise ValueError("no such season")
        with self._lock:
            busy = self._busy.setdefault((year, quarter), threading.Lock())
        with busy:
            name = f"{year}-{quarter}"
            at, shows = self._lists.get(name, (0, None))
            if shows is None or time.time() - at > KEEP_HOURS[(year, quarter) == now] * 3600:
                try:
                    shows = top_rated(year, quarter)
                except d.DownloadError:
                    if shows is None:
                        raise
                    return shows  # an older list is better than none
                with self._lock:
                    self._lists[name] = (time.time(), shows)
                    draft = self.path.with_suffix(".tmp")
                    draft.write_text(json.dumps(self._lists, ensure_ascii=False), encoding="utf-8")
                    draft.replace(self.path)
        return shows

    def on_site(self, shows):
        """{id: the site's card, or None if it is not there}; left out if not known in time."""
        with self._lock:
            for s in shows:
                job = self._found.get(s["id"])
                if job is None or (job.done() and job.exception()):
                    self._found[s["id"]] = self._pool.submit(find, s)
            jobs = {s["id"]: self._found[s["id"]] for s in shows}
        wait(jobs.values(), timeout=FIND_SECONDS)
        found = {i: j.result() for i, j in jobs.items() if j.done() and not j.exception()}
        # One show on the site is one entry here: the one whose name is closest.
        owner = {}
        for s in shows:
            if match := found.get(s["id"]):
                close = alike(parts(s["title"])[0], parts(match["title"])[0])
                if close > owner.get(match["key"], (-1, 0))[0]:
                    owner[match["key"]] = (close, s["id"])
        return {i: m if m and owner[m["key"]][1] == i else None for i, m in found.items()}
