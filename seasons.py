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

API = "https://api.bgm.tv/v0"
FIRST_YEAR = 1990
SHOWS = 30  # length of one season's list
VOTES = 300  # fewer people than this and a score says little
FEW_VOTES = 100  # for the season on air now, and for old ones with few votes
EARLY = timedelta(days=10)  # a show that starts this close to the next season belongs to it
KEEP_HOURS = {True: 6, False: 24 * 7}  # by whether the season is still on air
FIND_SECONDS = 12
SITE_HOURS = 6  # how long the site's answer for one show is reused
REGIONS = {"日本": "日本", "中国": "大陆", "韩国": "韩国", "欧美": "欧美", "美国": "欧美"}
DIGITS = "一二三四五六七八九十"
FORMAL = str.maketrans("贰叁肆伍陆柒捌玖", "二三四五六七八九")
SEASON = re.compile(
    rf"第([0-9]+|[{DIGITS}])(?:[季期]|部(?!分))"  # "第2部分" is half a season, not the second
    r"|\s([贰叁肆伍陆柒捌玖])$|([0-9]{1,2})期|season ?([0-9])|([2-9])(?:nd|rd|th) season|(?<=[^\W\d])\s*([2-9])$"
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


def bangumi(path, body=None):
    headers = {"User-Agent": "anime-season-list/1.0", "Content-Type": "application/json"}
    data = json.dumps(body).encode() if body else None
    for last in (False, True):
        try:
            with urlopen(Request(API + path, data, headers), timeout=15) as r:
                return json.load(r)
        except (URLError, OSError, ValueError) as e:
            if last:
                raise d.DownloadError("Bangumi 没有回应，过一会儿再试") from e
            time.sleep(1)


def ask(first, after, votes, offset):
    wanted = {
        "type": [2],
        "air_date": [f">={first}", f"<{after}"],
        "rating_count": [f">={votes}"],
        "nsfw": False,
    }
    body = {"keyword": "", "sort": "score", "filter": wanted}
    return bangumi(f"/search/subjects?limit=20&offset={offset}", body)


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
        "date": subject.get("date") or "",  # not known for some that are still to come
        "platform": subject.get("platform") or "",
        "episodes": subject.get("eps") or 0,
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
        number = number.translate(FORMAL)
        season = int(number) if number.isdecimal() else DIGITS.index(number) + 1
        title = title[: m.start()] + title[m.end() :]
    return "".join(c for c in title if c.isalnum()), season


def alike(a, b):
    """How much of two names is the same characters, 0 to 1; translations reorder words."""
    return 2 * (Counter(a) & Counter(b)).total() / max(1, len(a) + len(b))


def match(show, r):
    """How well the site's r fits this very season, 0 for not at all. A wrong season is
    worse than none."""
    if not show["date"]:
        return 0
    title, said = parts(show["title"])
    guesses = [parts(t) for t in show.get("guesses", [])]  # a model's: only for the same year
    names = [(title, said), *[parts(t) for t in show["aliases"]], *guesses]
    # What the title says about the season counts; other names may count differently.
    names = [(n, s or said) for n, s in names if n and (not said or s in (0, said))]
    season = said or next((s for _, s in names if s), 0)
    name, theirs = parts(r["title"])
    year = str(r.get("year") or "")
    apart = abs(int(year) - int(show["date"][:4])) if year.isdecimal() else 1
    cinema = show.get("platform") == "剧场版"
    film = r["kind"] == "电影"  # the site files single web releases there too
    single = cinema or (show.get("episodes") == 1 and apart == 0)
    if r["kind"] not in ("动漫", "电影") or (film and not single):
        return 0
    # "剧场版 某片" there, "某片剧场版" here; but a series is never the film of that name.
    if "剧场版" in name and not cinema:
        return 0
    bare, bares = name.replace("剧场版", ""), [(n.replace("剧场版", ""), s) for n, s in names]
    close = max((max(alike(n, name), alike(b, bare)) for (n, _), (b, _) in zip(names, bares)), default=0)
    same = [n for n, b in zip(names, bares) if b[0] == bare and max(n[1], 1) == max(theirs, 1)]
    # The site's years are sometimes off. A season's number in the title says more than they do.
    near = 3 if said > 1 else 1 if theirs > 1 or cinema else 2
    good = bool(same) and apart <= (0 if all(n in guesses for n in same) else near)
    if cinema and film and apart == 0 and len(bare) > 3:  # "某片——副标题" there
        good = good or any(n.startswith(bare) for n, _ in bares)
    if not good and apart == 0:
        if max(season, 1) == max(theirs, 1):
            good = close >= (0.75 if film or cinema else 0.6)
        elif theirs:  # "寄宿学校篇" there, "第4季" here
            begins = len(name) > 1 and any(n.startswith(name) for n, _ in names)
            series = show.get("platform", "TV") in ("TV", "WEB")
            good = not said and series and theirs > 1 and (begins or close >= 0.8)
        else:  # "第二季 副标题" there, "2副标题" here
            good = close >= 0.9 and str(season) in name
    if not good:
        return 0
    return close + bool(same) + (apart == 0) + (season == theirs) / 2 - (film != cinema) / 4


def same_show(show, results):
    """The result that is this very season, or None."""
    best = max(results, key=lambda r: match(show, r), default=None)
    return best if best and match(show, best) else None


def find(show):
    """Look the show up on the site under its usual name, then under shorter or other ones."""
    title = show["title"]
    # The site finds nothing for "摇曳露营△", so stop at the first symbol.
    head = re.split(r"第[0-9" + DIGITS + r"]+[季期部]|[^\w・]", title.strip("【[ "))[0]
    other = [a for a in show["aliases"] if re.search(r"[\u4e00-\u9fff]", a)
             and not re.search(r"[\u3040-\u30ff]", a)]  # fmt: skip
    asked = [title, *([head] if len(head) > 1 else []), *other[:2], *show.get("guesses", [])]
    for query in dict.fromkeys(asked):
        match = same_show(show, d.search(query))
        if match:
            return match
    return None


# ---------- other names, from the model ----------

NAMES = """你熟悉动画在中文世界的各种译名。下面这些动画在一个中国大陆的视频网站上没搜到，可能是因为网站用了别的译名。
给每部列出最多 5 个网站可能用的其他片名，最可能的在前：大陆引进名、台湾和香港译名、字幕组译名、按原名直译的名字。
- 写简体中文；如果中文观众常直接用外文名，也可以写外文名。
- 续作写成“片名第2季”这样。
- 不要重复已经给出的名字。想不出就留空，不要编。
- id 照抄。"""
NAMES_FORM = {
    "type": "object", "additionalProperties": False, "required": ["shows"],
    "properties": {"shows": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["id", "names"],
        "properties": {
            "id": {"type": "string"}, "names": {"type": "array", "items": {"type": "string"}},
        },
    }}},
}  # fmt: skip
AT_ONCE = 15  # shows in one question


def guess_names(ask, shows):
    """{id: other names it may go by}, with a list, maybe empty, for every show asked about."""
    lines = [
        f"id {s['id']}：{s['title']}；其他名字：{'、'.join(s['aliases'][:5])}；{s['date']} 开播"
        for s in shows
    ]
    answer = ask(NAMES, "\n".join(lines), NAMES_FORM)
    told = {a["id"].removeprefix("id").strip(): a["names"] for a in answer["shows"]}
    return {
        s["id"]: [n.strip()[:60] for n in told.get(str(s["id"]), []) if n.strip()][:5]
        for s in shows
    }


class Seasons:
    """Season lists are kept in a file: Bangumi can take ten seconds to answer."""

    def __init__(self, path, ask):
        self.path, self._ask = path, ask  # ask: puts one question to the model
        self._found = {}  # id -> (when, the search for it on the site)
        try:
            self._lists = dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, TypeError, ValueError):
            self._lists = {}
        self._names = self._lists.pop("names", {})  # id -> what the model came up with
        self._lists = {
            k: v for k, v in self._lists.items() if all("platform" in s for s in v[1])
        }  # fmt: skip
        self._lock = threading.Lock()
        self._asking = threading.Lock()
        self._busy = {}  # one lock per season, so two requests do not fetch it twice
        self._pool = ThreadPoolExecutor(8)

    def _save(self):
        draft = self.path.with_suffix(".tmp")
        text = json.dumps({**self._lists, "names": self._names}, ensure_ascii=False)
        draft.write_text(text, encoding="utf-8")
        draft.replace(self.path)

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
                    self._save()
        return shows

    def _search(self, show):
        """Start looking for a show, unless that was done lately. Call with the lock held."""
        at, job = self._found.get(show["id"], (0, None))
        old = time.time() - at > SITE_HOURS * 3600
        if job is None or (job.done() and (old or job.exception())):
            guesses = self._names.get(str(show["id"]), [])
            job = self._pool.submit(find, {**show, "guesses": guesses})
            self._found[show["id"]] = (time.time(), job)
        return job

    def on_site(self, shows, season=()):
        """{id: the site's card, or None if it is not there}; left out if not known in time.

        season is the whole list these come from. In it, no two may be the same card.
        """
        with self._lock:
            wait_for = [self._search(s) for s in shows]
        wait(wait_for, timeout=FIND_SECONDS)
        with self._lock:
            jobs = {
                s["id"]: self._found[s["id"]][1] for s in (*shows, *season) if s["id"] in self._found
            }
        found = {i: j.result() for i, j in jobs.items() if j.done() and not j.exception()}
        # The one whose name is closest gets the card.
        owner = {}
        for s in season:
            if card := found.get(s["id"]):
                close = alike(parts(s["title"])[0], parts(card["title"])[0])
                if close > owner.get(card["key"], (-1, 0))[0]:
                    owner[card["key"]] = (close, s["id"])
        mine = lambda i, card: not season or owner[card["key"]][1] == i  # noqa: E731
        ids = [s["id"] for s in shows if s["id"] in found]
        return {i: found[i] if found[i] and mine(i, found[i]) else None for i in ids}

    def unasked(self, shows):
        return [s for s in shows if str(s["id"]) not in self._names]

    def learn_names(self, shows):
        """Ask the model, once for each show, what else it may be called; then look again."""
        with self._asking:
            new = self.unasked(shows)
            for i in range(0, len(new), AT_ONCE):
                names = guess_names(self._ask, new[i : i + AT_ONCE])
                with self._lock:
                    self._names |= {str(i): n for i, n in names.items()}
                    self._save()
                    for i, n in names.items():
                        if n:
                            self._found.pop(i, None)

    def by_other_names(self, ids):
        """on_site for listed shows that were not found, after asking for their other names."""
        with self._lock:
            seasons = [shows for _, shows in self._lists.values()]
        self.learn_names({s["id"]: s for shows in seasons for s in shows if s["id"] in ids}.values())
        found = {}
        for shows in seasons:
            if some := [s for s in shows if s["id"] in ids]:
                found |= self.on_site(some, shows)
        return found

    def ids_of(self, key):
        """Shows known to be this one on the site."""
        with self._lock:
            jobs = [(i, j) for i, (_, j) in self._found.items() if j.done() and not j.exception()]
        return [i for i, j in jobs if (j.result() or {}).get("key") == key]
