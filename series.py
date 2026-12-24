"""Everything that belongs to one series, in the order it came out: seasons, films, extras."""

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import seasons
from seasons import bangumi, describe, parts

KEEP_DAYS = 7
STORY = {"前传", "续集", "主线故事"}  # leads on to the next part of the story
# What else to show -> how many people must have rated it to be worth a line.
EXTRA = {"番外篇": 300, "总集篇": 900, "衍生": 1000, "不同演绎": 1000}
SMALL = re.compile("Q版|小剧场|关西腔|预告|MV|PV")
MOST = 40  # parts of one story


class Series:
    def __init__(self, path, lists):
        self.path, self.lists = path, lists  # lists: a seasons.Seasons, to find shows on the site
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            self._subject, self._trees = dict(saved["subject"]), dict(saved["trees"])
        except (OSError, TypeError, ValueError, KeyError):
            self._subject, self._trees = {}, {}  # site key -> Bangumi id -> (when, parts)
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(6)

    def _save(self):
        draft = self.path.with_suffix(".tmp")
        text = json.dumps({"subject": self._subject, "trees": self._trees}, ensure_ascii=False)
        draft.write_text(text, encoding="utf-8")
        draft.replace(self.path)

    def _find_subject(self, card):
        """The Bangumi id for a show on the site, or for another part of the same series."""
        known = self.lists.ids_of(card["key"])
        if known:
            return known[0]
        base = re.split(r"第\d+[季部]", card["title"])[0].strip() or card["title"]
        results = {}
        for query in dict.fromkeys([card["title"], base]):
            body = {"keyword": query, "sort": "match", "filter": {"type": [2]}}
            for s in bangumi("/search/subjects?limit=20", body)["data"]:
                results[s["id"]] = describe(s)
            best = max(results.values(), key=lambda s: seasons.match(s, card), default=None)
            if best and seasons.match(best, card):
                return best["id"]
        # Not this very season, but the way to it goes through any other.
        same = [s for s in results.values() if s["date"] and parts(s["title"])[0] == parts(base)[0]]
        return max(same, key=lambda s: s["votes"])["id"] if same and card["kind"] == "动漫" else None

    def _walk(self, start):
        story, extra, todo = [start], {}, [start]
        while todo and len(story) < MOST:
            around = list(self._pool.map(lambda i: bangumi(f"/subjects/{i}/subjects"), todo))
            todo = []
            for r in (r for rows in around for r in rows if r["type"] == 2):
                if r["relation"] in EXTRA:
                    if extra.get(r["id"]) != "总集篇":
                        extra[r["id"]] = r["relation"]
                elif r["relation"] in STORY and r["id"] not in story:
                    story.append(r["id"])
                    # Television recaps are chained to each other, not to the story.
                    if extra.get(r["id"]) != "总集篇":
                        todo.append(r["id"])
        ids = list(dict.fromkeys([*story, *extra]))
        found = []
        for i, subject in zip(ids, self._pool.map(lambda i: bangumi(f"/subjects/{i}"), ids)):
            part = describe(subject)
            role = "" if i in story and extra.get(i) != "总集篇" else extra[i]
            if seasons.EXTRAS.search(part["title"]):
                role = "总集篇"
            if i != start and role and (part["votes"] < EXTRA[role] or SMALL.search(part["title"])):
                continue
            found.append({**part, "role": role})
        return sorted(found, key=lambda s: s["date"] or "9999")

    def _tree(self, card):
        """All parts of the series this show on the site is in, or [] if it is not known."""
        key = card["key"]
        if key not in self._subject:
            start = self._find_subject(card)
            if not start:
                return []
            with self._lock:
                self._subject[key] = start
        start = self._subject[key]
        trees = [t for t in self._trees.values() if any(p["id"] == start for p in t[1])]
        at, tree = max(trees, key=lambda t: t[0], default=(0, None))
        if tree is None or time.time() - at > KEEP_DAYS * 86400:
            try:
                tree = self._walk(start)
            except seasons.d.DownloadError:
                if tree is None:
                    raise
                return tree  # an older one is better than none
            with self._lock:
                self._trees = {
                    k: t for k, t in self._trees.items() if all(p["id"] != start for p in t[1])
                }
                self._trees[str(start)] = (time.time(), tree)
                self._save()
        return tree

    def of(self, card, ask=False):
        """{"parts": in the order they came out, "more": whether asking the model may help}"""
        tree = self._tree(card)
        today = time.strftime("%Y-%m-%d")
        out = [p for p in tree if p["date"] and p["date"] <= today]
        found = self.lists.on_site(out)
        missing = [p for p in out if found.get(p["id"], 0) is None]
        if ask and missing:
            self.lists.learn_names(missing)
            found |= self.lists.on_site(missing)
        story = {m["key"] for p in out if not p["role"] and (m := found.get(p["id"]))}
        rows = []
        for p in tree:
            site = found.get(p["id"])
            if site and p["role"] and site["key"] in story:
                site = None  # an extra that only looks like the show itself
            row = {k: p[k] for k in ("id", "title", "date", "platform", "episodes", "role", "image")}
            row |= {"site": site, "out": p in out, "late": p in out and p["id"] not in found}
            before = next((r for r in reversed(rows) if not r["role"]), None)
            if site and not p["role"] and before and (before["site"] or {}).get("key") == site["key"]:
                before["episodes"] += p["episodes"]  # two halves there, one show here
                before["title"] = site["title"]
                before["ids"].append(p["id"])
                continue
            rows.append({**row, "ids": [p["id"]]})
        here = [r for r in rows if r["site"] and r["site"]["key"] == card["key"]]
        if not here:
            here = [r for r in rows if self._subject.get(card["key"]) in r["ids"]][:1]
            for r in here:
                r["site"] = card
        for r in rows:
            r["here"] = r in here
        return {"parts": rows, "more": bool(self.lists.unasked(missing))}
