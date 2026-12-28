import http.client
import json
import shutil
import subprocess
import threading
import time
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import quote

import pytest

import ai
import app
import download as d
import seasons
import series


@pytest.fixture(autouse=True)
def no_real_omlx(tmp_path, monkeypatch):
    monkeypatch.setattr(ai, "OMLX", tmp_path / "omlx.json")  # never the user's own


def card(key, title, region, image="p.gif"):
    return {"key": key, "title": title, "kind": "动漫", "year": "2026", "region": region,
            "status": "", "image": image}  # fmt: skip


@pytest.fixture
def server(tmp_path, monkeypatch):
    def save(item, target, progress):
        for i in range(1, 4):
            progress(i, 3)
            time.sleep(0.02)
        if item["name"] == "03":
            raise d.DownloadError("网络错误")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x" * 10)

    monkeypatch.setattr(app, "fetch_and_save", save)
    monkeypatch.setattr(app, "fetch_show", lambda key: {
        "about": "讲的是什么",
        "episodes": [{"key": f"k{i}", "name": f"0{i}"} for i in range(1, 5)],
    })  # fmt: skip
    monkeypatch.setattr(d, "hot_lists", lambda: {
        "动漫": [card("a", "仙逆", "大陆", ""), card("b", "海贼王", "日本", "")]
    })  # fmt: skip
    monkeypatch.setattr(app, "fetch_recommendations", lambda kind: {
        "guess": [card("b", "海贼王", "日本"), card("c", "A/B", "日本"), card("e", "X", "泰国")],
        "new": [card("a", "仙逆", "大陆")],
    })  # fmt: skip
    srv, queue = app.make_server(tmp_path / "out", 0, tmp_path)
    queue.start()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def call(srv, method, path, body=None, **headers):
    port = srv.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    if body is not None:
        headers.setdefault("Content-Type", "application/json")
        body = json.dumps(body)
    conn.request(method, path, body, headers)
    r = conn.getresponse()
    return r.status, r.read()


def wait_idle(srv):
    for _ in range(200):
        items = json.loads(call(srv, "GET", "/api/state")[1])["items"]
        if all(i["status"] in ("done", "fail") for i in items):
            return {i["name"]: i["status"] for i in items}
        time.sleep(0.02)
    raise AssertionError("queue did not finish")


def job(*names):
    return {"key": "s", "title": "A/B", "episodes": [{"key": f"k{n}", "name": f"0{n}"} for n in names]}


def test_download_then_library(server):
    assert call(server, "POST", "/api/download", job(1, 2, 3))[0] == 200
    assert wait_idle(server) == {"01": "done", "02": "done", "03": "fail"}
    lib = json.loads(call(server, "GET", "/api/library")[1])
    assert lib == [{"title": "A_B", "episodes": ["01", "02"], "size": 20}]
    found = json.loads(call(server, "GET", "/api/show?key=s&title=A/B")[1])
    eps = found["episodes"]
    assert found["about"] == "讲的是什么"
    assert [e["have"] for e in eps] == [True, True, False, False]
    assert eps[0]["number"] == 1


def test_pause_remove_and_duplicates(server):
    call(server, "POST", "/api/pause", {"paused": True})
    call(server, "POST", "/api/download", job(1, 2))
    state = json.loads(call(server, "POST", "/api/download", job(2, 4))[1])
    assert [i["name"] for i in state["items"]] == ["01", "02", "04"]
    call(server, "POST", "/api/remove", {"id": state["items"][0]["id"]})
    call(server, "POST", "/api/pause", {"paused": False})
    assert wait_idle(server) == {"02": "done", "04": "done"}


def test_other_sites_are_refused(server):
    assert call(server, "GET", "/api/state", Host="evil.test")[0] == 403
    assert call(server, "GET", "/", Host="evil.test")[0] == 403
    link = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "document"}
    assert call(server, "GET", "/", **link)[0] == 200
    assert call(server, "GET", "/api/state", **link)[0] == 403
    assert call(server, "GET", "/", **{**link, "Sec-Fetch-Dest": "iframe"})[0] == 403
    assert call(server, "POST", "/api/clear", {}, Origin="https://evil.test")[0] == 403
    assert call(server, "POST", "/api/clear", {}, **{"Content-Type": "text/plain"})[0] == 415


def test_bad_input(server):
    assert call(server, "GET", "/api/show?key=../x&title=a")[0] == 400
    assert call(server, "POST", "/api/download", {"key": "s"})[0] == 400
    assert call(server, "POST", "/api/open", {"title": "../.."})[0] == 502


def recommend(srv, **settings):
    assert call(srv, "POST", "/api/settings", settings)[0] == 200
    lists = json.loads(call(srv, "GET", "/api/recommend?kind=%E5%8A%A8%E6%BC%AB")[1])
    return {name: [s["title"] for s in shows] for name, shows in lists.items()}


def test_recommendations_follow_settings(server):
    everything = {"hot": ["仙逆", "海贼王"], "new": ["仙逆"], "guess": ["海贼王", "A/B", "X"]}
    assert recommend(server) == everything
    assert recommend(server, regions=["日本"]) == {
        "hot": ["海贼王"], "new": [], "guess": ["海贼王", "A/B"]
    }  # fmt: skip
    assert recommend(server, lists=["guess"], regions=["其他"]) == {"guess": ["X"]}
    call(server, "POST", "/api/download", job(1))
    wait_idle(server)
    assert recommend(server, regions=["日本"], hideOwned=True) == {"guess": ["海贼王"]}
    assert recommend(server, hideOwned=False) == {"guess": ["海贼王", "A/B"]}


def test_hot_list_borrows_posters_and_keeps_rank(server):
    call(server, "POST", "/api/settings", {"regions": ["日本"]})
    lists = json.loads(call(server, "GET", "/api/recommend?kind=%E5%8A%A8%E6%BC%AB")[1])
    assert [(s["rank"], s["image"]) for s in lists["hot"]] == [(2, "p.gif")]


def test_one_failing_source_does_not_hide_the_other(server, monkeypatch):
    def broken(kind):
        raise d.DownloadError("网络错误")

    monkeypatch.setattr(app, "fetch_recommendations", broken)
    assert recommend(server)["hot"] == ["仙逆", "海贼王"]
    call(server, "POST", "/api/settings", {"lists": ["guess"]})
    assert call(server, "GET", "/api/recommend?kind=%E5%8A%A8%E6%BC%AB")[0] == 502


def test_settings_are_saved_and_checked(tmp_path):
    path = tmp_path / "settings.json"
    app.Settings(path).update({"kinds": ["电影", "动漫"], "searchKinds": True})
    again = app.Settings(path)
    assert again.values["kinds"] == ["动漫", "电影"] and again.values["searchKinds"] is True
    for bad in ({"kinds": ["游戏"]}, {"kinds": "动漫"}, {"hideOwned": 1}, {"hideAway": "yes"}, {"other": True}, [1]):
        with pytest.raises((TypeError, ValueError)):
            again.update(bad)
    path.write_text("broken")
    assert app.Settings(path).values == app.DEFAULTS


def test_show_status():
    assert d.show_status("720P集全") == d.show_status("1080p") == "单集"
    assert d.show_status("05", "周四") == "更新到 05，周四更新"
    assert d.show_status("00集全") == "单集" and d.show_status("人物志·唐妙兴集全") == "全集"
    assert d.show_status("12集全") == "12集全" and d.show_status(None) == ""


def test_browse_path():
    assert d.browse_path("动漫") == "/list/anime?orderBy=2"
    path = d.browse_path("动漫", "119", region="日本", status="连载中", sort="评分", page=2)
    assert path == "/list/anime-119?region=%E6%97%A5%E6%9C%AC&status=1&orderBy=3&page=2"


def test_browse(server, monkeypatch):
    asked = []

    def fetch(need_genres, **wanted):
        asked.append((need_genres, wanted))
        page = {"total": 1, "shows": [card("c", "A/B", "日本")]}
        return page | ({"genres": [{"id": "119", "name": "校园"}]} if need_genres else {})

    monkeypatch.setattr(app, "fetch_browse", fetch)
    anime, japan = "/api/browse?kind=%E5%8A%A8%E6%BC%AB", "&region=%E6%97%A5%E6%9C%AC"
    first = json.loads(call(server, "GET", anime)[1])
    again = json.loads(call(server, "GET", anime + "&genre=")[1])
    second = json.loads(call(server, "GET", anime + japan + "&genre=119&page=2")[1])
    assert first == again and first["genres"] == second["genres"] == [{"id": "119", "name": "校园"}]
    assert first["shows"][0]["have"] is False
    assert asked == [
        (True, {"kind": "动漫", "page": 1}),
        (False, {"kind": "动漫", "region": "日本", "genre": "119", "page": 2}),
    ]
    for bad in ("", "&genre=x", "&region=x", "&page=0", "&page=x", "&other=1"):
        url = (anime if bad else "/api/browse?kind=x") + bad
        assert call(server, "GET", url)[0] == 400


def test_video_can_be_streamed_and_seeked(server, tmp_path):
    folder = tmp_path / "out" / "A_B"
    folder.mkdir(parents=True)
    (folder / "A_B - 01.mp4").write_bytes(b"0123456789")
    url = "/video?title=A/B&name=01"
    assert call(server, "GET", url) == (200, b"0123456789")
    for asked, body in {"0-": b"0123456789", "2-4": b"234", "7-99": b"789", "-3": b"789"}.items():
        assert call(server, "GET", url, Range=f"bytes={asked}") == (206, body)
    assert call(server, "GET", url, Range="bytes=10-")[0] == 416
    assert call(server, "GET", "/video?title=A/B&name=02")[0] == 404
    assert call(server, "GET", "/video?title=../..&name=../../settings")[0] == 404
    assert call(server, "GET", url, **{"Sec-Fetch-Site": "cross-site"})[0] == 403


def test_downloads_and_settings_stay_out_of_git():
    private = ["downloads/片名/片名 - 01.mp4", "downloads/x.txt", "a.mp4", "a.ts", "settings.json",
               "profile.json", "profile.broken.json", "ai.json", "ai.tmp"]
    done = subprocess.run(
        ["git", "-c", "core.quotePath=false", "check-ignore", "--no-index", *private],
        cwd=d.ROOT, capture_output=True, text=True,
    )  # fmt: skip
    assert done.stdout.splitlines() == private


# ---------- the user's record and the AI version ----------


def post(srv, path, body):
    status, reply = call(srv, "POST", path, body)
    return status, json.loads(reply)


def test_marks_are_kept(server, tmp_path):
    show = {"title": "虫师", "key": "k", "kind": "动漫", "genre": "奇幻", "year": "2005"}
    marks = post(server, "/api/mark", {"show": show, "stars": 5})[1]["marks"]
    assert marks["虫师"]["seen"] and marks["虫师"]["stars"] == 5
    # A mark made from the library knows only the title and must not lose the rest.
    marks = post(server, "/api/mark", {"show": {"title": "虫 师"}, "stars": 0})[1]["marks"]
    assert marks["虫师"]["genre"] == "奇幻" and marks["虫师"]["stars"] is None
    assert app.Profile(tmp_path / "profile.json").values["marks"] == marks
    post(server, "/api/mark", {"show": show, "stars": 4})
    assert post(server, "/api/mark", {"show": show, "seen": False})[1]["marks"] == {}
    for bad in ({"stars": 6}, {"stars": True}, {"seen": 1}, {}):
        assert post(server, "/api/mark", {"show": show, **bad})[0] == 400
    assert post(server, "/api/mark", {"show": {"title": "！"}, "seen": True})[0] == 400


def test_marks_shape_recommendations(server):
    post(server, "/api/mark", {"show": {"title": "仙逆"}, "skip": True})
    post(server, "/api/mark", {"show": {"title": "海贼王"}, "seen": True})
    assert recommend(server) == {"hot": ["海贼王"], "new": [], "guess": ["海贼王", "A/B", "X"]}
    assert recommend(server, hideSeen=True) == {"hot": [], "new": [], "guess": ["A/B", "X"]}


def test_taste(server):
    assert post(server, "/api/taste", {"text": "慢节奏", "like": True})[1]["likes"] == ["慢节奏"]
    moved = post(server, "/api/taste", {"text": "慢节奏", "like": False})[1]
    assert moved["likes"] == [] and moved["dislikes"] == ["慢节奏"]
    assert post(server, "/api/taste", {"text": "慢节奏", "like": None})[1]["dislikes"] == []
    assert post(server, "/api/taste", {"text": " ", "like": True})[0] == 400


def test_damaged_profile_is_set_aside(tmp_path):
    (tmp_path / "profile.json").write_text("{broken")
    assert app.Profile(tmp_path / "profile.json").values["marks"] == {}
    assert (tmp_path / "profile.broken.json").read_text() == "{broken"


def pick(title, fits=True, kind="动漫"):
    return {"title": title, "kind": kind, "genre": "奇幻", "reason": "好看", "fits": fits}


def answer(**parts):
    return {"reply": "好", "conditions": [], "picks": [], "near": [], "actions": [], **parts}


def found(title, kind="动漫", key=None):
    return {"key": key or title, "title": title, "kind": kind, "year": "2008", "status": "",
            "image": "p.gif"}  # fmt: skip


@pytest.fixture
def claude(monkeypatch):
    """Stands in for Claude and the site's search. Holds the answers to give and what was asked."""
    asked, answers = [], []

    def ask(system, prompt, schema):
        asked.append(prompt)
        return answers.pop(0)

    site = [found("夏目友人帐第7季"), found("夏目友人帐第1季"), found("天空之城", "电视剧"),
            found("天空之城", "电影", "film"), found("冰菓")]  # fmt: skip
    monkeypatch.setattr(ai, "ask_claude", ask)
    monkeypatch.setattr(d, "search", lambda title: [s for s in site if title in s["title"]])
    return asked, answers


def test_ai_only_shows_what_the_site_has(server, claude):
    asked, answers = claude
    post(server, "/api/mark", {"show": {"title": "冰菓"}, "stars": 2})
    picks = [pick("夏目友人帐"), pick("天空之城"), pick("没有这部"), pick("冰菓"), pick("错的", False)]
    answers.append(answer(picks=picks, conditions=["奇幻"]))
    status, r = post(server, "/api/ai", {"message": "想看奇幻的"})
    assert status == 200 and r["missing"] == ["没有这部"] and r["asked"]
    # first season, the film and not the drama of the same name, nothing already watched
    assert [(s["title"], s["key"]) for s in r["picks"]] == [
        ("夏目友人帐第1季", "夏目友人帐第1季"), ("天空之城", "film")
    ]  # fmt: skip
    assert "冰菓 2星" in asked[0] and "用户：想看奇幻的" in asked[0]
    assert post(server, "/api/ai", {"message": " "})[0] == 400


def test_ai_can_look_at_the_sites_own_list(server, claude, monkeypatch):
    asked, answers = claude
    monkeypatch.setattr(app, "fetch_browse", lambda need_genres, **wanted: {
        "total": 1, "shows": [card("n", "新番甲", "日本")], "genres": [{"id": "9", "name": "奇幻"}],
    })  # fmt: skip
    answers += [
        answer(lookup={"kind": "动漫", "sort": "人气", "year": "今年", "genre": "奇幻"}),
        answer(picks=[pick("新番甲")]),
    ]
    r = post(server, "/api/ai", {"message": "有什么新番"})[1]
    assert [s["key"] for s in r["picks"]] == ["n"] and "新番甲" in asked[1]


def test_ai_actions_and_portrait(server, claude, tmp_path):
    _, answers = claude
    answers.append(answer(
        actions=[{"type": "mark", "title": "夏目友人帐", "stars": 5}, {"type": "open", "view": "library"}],
        remember=[{"like": True, "text": "治愈"}],
    ))  # fmt: skip
    r = post(server, "/api/ai", {"message": "看过夏目，九分"})[1]
    assert r["actions"][0]["show"]["title"] == "夏目友人帐第1季" and r["remember"] == [{"like": True, "text": "治愈"}]
    assert not (tmp_path / "profile.json").exists()  # nothing is recorded behind the user's back
    assert post(server, "/api/portrait", {})[0] == 502
    for title in ("甲", "乙", "丙"):
        post(server, "/api/mark", {"show": {"title": title}, "stars": 4})
    answers.append({"summary": "你喜欢安静的", "likes": ["慢"], "dislikes": []})
    assert post(server, "/api/portrait", {})[1]["portrait"]["fresh"] is True
    assert post(server, "/api/mark", {"show": {"title": "甲"}, "stars": 1})[1]["portrait"]["fresh"] is False


def test_claude_gets_no_tools(monkeypatch):
    def run(args, **options):
        assert args[args.index("--tools") + 1] == "" and "--safe-mode" in args
        assert "秘密" not in " ".join(args) and options["input"] == "秘密"
        return subprocess.CompletedProcess(args, 1, '{"is_error": true, "result": "未登录"}', "")

    monkeypatch.setattr(ai, "command", lambda: "claude")
    monkeypatch.setattr(ai.subprocess, "run", run)
    with pytest.raises(d.DownloadError, match="未登录"):
        ai.ask_claude("s", "秘密", {})


def test_a_stuck_search_does_not_hold_up_the_answer(server, claude, monkeypatch):
    _, answers = claude
    search, free = d.search, threading.Event()

    def sometimes(title):
        if title == "卡住":
            free.wait(5)
        if title == "断网":
            raise d.DownloadError("网络错误")
        return search(title)

    monkeypatch.setattr(d, "search", sometimes)
    monkeypatch.setattr(ai, "CHECK_SECONDS", 0.3)
    answers += [answer(picks=[pick("冰菓"), pick("卡住"), pick("断网")]), answer(picks=[pick("断网")])]
    r = post(server, "/api/ai", {"message": "x"})[1]
    free.set()
    assert [s["title"] for s in r["picks"]] == ["冰菓"]
    assert r["missing"] == [] and r["unchecked"] == ["卡住", "断网"]
    assert post(server, "/api/ai", {"message": "x"})[0] == 502


@pytest.fixture
def local(monkeypatch):
    """A stand-in for the model server on this computer. Its answer can be swapped."""
    state = {"content": answer(reply="本地"), "bodies": []}

    class Fake(BaseHTTPRequestHandler):
        def _reply(self, value):
            ok = self.headers["Authorization"] == "Bearer good"
            self.send_response(200 if ok else 401)
            self.end_headers()
            self.wfile.write(json.dumps(value if ok else {}).encode())

        def do_GET(self):
            self._reply({"data": [{"id": "bge-m3"}, {"id": "Qwen4-A"}, {"id": "Qwen4-B"}]})

        def do_POST(self):
            state["bodies"].append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            text = json.dumps(state["content"])
            self._reply({"choices": [{"message": {"content": text}}]})

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(ai, "LOCAL", f"http://127.0.0.1:{srv.server_address[1]}")
    yield state
    srv.shutdown()


def test_switching_to_the_local_model(server, claude, local, tmp_path):
    asked, _ = claude
    assert post(server, "/api/brain", {"use": "local"})[0] == 400  # no key yet
    assert post(server, "/api/brain", {"key": "wrong"})[0] == 502
    assert not (tmp_path / "ai.json").exists()
    status, brain = post(server, "/api/brain", {"key": " good "})
    assert status == 200 and brain["use"] == "local" and brain["model"] == "Qwen4-A"
    assert "good" not in call(server, "GET", "/api/brain")[1].decode()
    assert (tmp_path / "ai.json").stat().st_mode & 0o777 == 0o600
    post(server, "/api/brain", {"use": "local", "model": "Qwen4-B"})
    assert post(server, "/api/ai", {"message": "你好"})[1]["reply"] == "本地"
    assert local["bodies"][0]["model"] == "Qwen4-B" and asked == []  # nothing went to Claude
    form = local["bodies"][0]["response_format"]["json_schema"]["schema"]["properties"]
    assert form["picks"]["maxItems"] == 15 and "maxItems" not in str(ai.ANSWER)
    local["content"] = {"reply": "少了东西"}
    assert post(server, "/api/ai", {"message": "你好"})[0] == 502
    post(server, "/api/brain", {"use": "claude"})
    assert ai.Brain(tmp_path / "ai.json").values["key"] == "good"


def test_omlx_key_is_found_and_not_copied(server, claude, local, tmp_path, monkeypatch):
    port = int(ai.LOCAL.rsplit(":", 1)[1])
    omlx = {"server": {"port": port}, "auth": {"api_key": "good"}}
    (tmp_path / "omlx.json").write_text(json.dumps(omlx))
    assert json.loads(call(server, "GET", "/api/brain")[1])["ready"]["local"] is True
    status, brain = post(server, "/api/brain", {"use": "local"})
    assert status == 200 and brain["model"] == "Qwen4-A"
    assert post(server, "/api/ai", {"message": "你好"})[1]["reply"] == "本地"
    assert "good" not in (tmp_path / "ai.json").read_text()
    # Only for the oMLX on this computer, never sent to some other address.
    monkeypatch.setattr(ai, "LOCAL", f"http://example.com:{port}/v1")
    assert ai.omlx_key() == ""
    monkeypatch.setattr(ai, "LOCAL", "http://127.0.0.1:1/v1")
    assert ai.omlx_key() == ""


def test_an_anime_called_tv_is_still_found():
    anime, drama = card("1", "死亡笔记", "日本"), {**card("2", "死亡笔记", "日本"), "kind": "电视剧"}
    wanted = {"title": "死亡笔记", "kind": "电视剧"}
    assert ai.best_match(wanted, [anime])["key"] == anime["key"]
    assert ai.best_match(wanted, [anime, drama])["key"] == drama["key"]
    assert ai.best_match({**wanted, "kind": "动漫"}, [drama]) is None


def test_scores_and_same_named_films():
    said = {"我看过夏目，9分": 5, "8 分": 4, "7.5分": 4, "4分": None, "90分钟": None, "9分和6分": None}
    assert {text: ai.stars_from(text) for text in said} == said
    film = {**card("1", "怪物", "日本"), "kind": "电影", "year": "2024"}
    assert ai.best_match({"title": "怪物", "kind": "动漫", "year": "2004"}, [film]) is None
    assert ai.best_match({"title": "怪物", "kind": "动漫", "year": "2023"}, [film]) == film
    assert ai.best_match({"title": "怪物", "kind": "动漫"}, [film]) == film


def test_only_shows_the_user_talked_about_are_marked(server, claude):
    _, answers = claude
    marks = [{"type": "mark", "title": t, "stars": 4} for t in ("夏目友人帐", "冰菓")]
    answers += [answer(actions=[dict(m) for m in marks]) for _ in range(3)]

    def marked(message, **more):
        r = post(server, "/api/ai", {"message": message, **more})[1]
        return [(a["title"], a["stars"]) for a in r["actions"]]

    assert marked("想看推理片") == []
    assert marked("看过夏目，9分") == [("夏目友人帐", 5)]
    assert marked("第一部看过", shown=["冰菓"]) == [("冰菓", 4)]


def test_another_batch_never_repeats(server, claude, monkeypatch):
    asked, answers = claude
    wanted = []

    def fetch(need_genres, **filters):
        wanted.append(filters)
        shows = [found("夏目友人帐第7季"), found("冰菓")]
        return {"total": 2, "genres": [{"id": "9", "name": "魔幻"}], "shows": shows}

    monkeypatch.setattr(app, "fetch_browse", fetch)
    said = {"message": "想看奇幻的", "conditions": ["奇幻", "不要战斗"], "told": ["夏目友人帐第1季"]}
    act = [{"type": "mark", "title": "冰菓", "stars": 1}]
    answers += [answer(reply="又", picks=[pick("夏目友人帐"), pick("冰菓")], near=[], actions=act)]
    r = post(server, "/api/ai", {**said, "more": True})[1]
    assert [s["title"] for s in r["picks"]] == ["冰菓"]
    assert r["conditions"] == said["conditions"] and r["actions"] == []
    assert "不要再给：夏目友人帐第1季" in asked[-1]
    assert wanted[-1]["genre"] == "9" and "冰菓" in asked[-1] and "第7季" not in asked[-1]


def test_favorites(tmp_path):
    profile = app.Profile(tmp_path / "p.json")
    show = {"title": "冰菓"}
    profile.mark(show, {}, fav=True)
    first = profile.values["marks"]["冰菓"]
    assert first["fav"] and not first["seen"]
    profile.mark(show, {}, stars=4)
    profile.mark(show, {}, fav=True)
    assert app.Profile(tmp_path / "p.json").values["marks"]["冰菓"]["fav"] == first["fav"]
    profile.mark(show, {}, fav=False)
    assert profile.values["marks"]["冰菓"]["stars"] == 4
    profile.mark({"title": "虫师"}, {}, fav=True)
    profile.mark({"title": "虫师"}, {}, skip=True)
    assert not profile.values["marks"]["虫师"]["fav"]
    profile.mark({"title": "虫师"}, {}, fav=True)
    assert not profile.values["marks"]["虫师"]["skip"]
    profile.mark({"title": "虫师"}, {}, fav=False)
    assert "虫师" not in profile.values["marks"]


@pytest.fixture
def trashed(monkeypatch):
    gone = []

    def trash(paths):
        for path in paths:
            gone.append(path.name)
            shutil.rmtree(path) if path.is_dir() else path.unlink()

    monkeypatch.setattr(app, "trash", trash)
    return gone


def test_deleting_downloads(tmp_path, trashed):
    queue = app.Queue(tmp_path)
    for name in ("01", "02", "03"):
        path = d.episode_path(tmp_path, "虫师", name)
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"x")
    queue.add({"title": "虫师", "key": "s"}, [{"key": "a", "name": "01"}, {"key": "b", "name": "02"}])
    for item in queue.items:
        item["status"] = "done"
    for title, names in (("虫师", ["09"]), ("虫师", []), ("别的", ["01"]), ("..", ["01"])):
        with pytest.raises(d.DownloadError):
            queue.delete(title, names)
    assert trashed == []
    queue.delete("虫师", ["01"])
    assert trashed == ["虫师 - 01.mp4"] and [i["name"] for i in queue.items] == ["02"]
    queue.add({"title": "虫师", "key": "s"}, [{"key": "c", "name": "04"}])
    queue.delete("虫师", ["02"])  # something is still on its way into the folder
    queue.items.clear()
    (tmp_path / "虫师" / "笔记.txt").write_text("我的")
    queue.delete("虫师", ["03"])
    assert (tmp_path / "虫师" / "笔记.txt").exists()
    path.write_bytes(b"x")
    (tmp_path / "虫师" / "笔记.txt").unlink()
    queue.delete("虫师", ["03"])
    assert trashed[-1] == "虫师" and not (tmp_path / "虫师").exists()


def test_a_failed_trash_keeps_the_file(tmp_path, monkeypatch):
    path = d.episode_path(tmp_path, "虫师", "01")
    path.parent.mkdir()
    path.write_bytes(b"x")

    def broken(*args, **more):
        raise OSError

    monkeypatch.setattr(app.subprocess, "run", broken)
    with pytest.raises(d.DownloadError):
        app.Queue(tmp_path).delete("虫师", ["01"])
    assert path.exists()


def test_home_follows_the_profile(server, claude, monkeypatch):
    asked, answers = claude
    profile = server.RequestHandlerClass.profile
    home = lambda: json.loads(call(server, "GET", "/api/home")[1])  # noqa: E731
    genres = [{"id": "9", "name": "魔幻"}, {"id": "8", "name": "格斗"}]

    def fetch(need_genres, **filters):
        listed = {
            "9": [{**found("夏目友人帐第7季"), "genre": "魔幻"}, {**found("冰菓"), "genre": "魔幻"},
                  {**found("打架"), "genre": "魔幻 格斗"}],
        }  # fmt: skip
        return {"total": 1, "genres": genres, "shows": listed.get(filters.get("genre"), [])}

    monkeypatch.setattr(app, "fetch_browse", fetch)
    assert home()["known"] is False and post(server, "/api/home", {"mode": "auto"})[0] == 502
    profile.mark({"title": "夏目友人帐第1季", "genre": "奇幻"}, {}, stars=5)
    profile.mark({"title": "某格斗片", "genre": "格斗"}, {}, stars=1)
    profile.taste("慢节奏", True)
    assert home() == {"known": True, "picks": [], "reply": "", "stale": True}
    shows = json.loads(call(server, "GET", "/api/home/genres?page=1")[1])["shows"]
    assert [(s["title"], s["note"]) for s in shows] == [("冰菓", "和《夏目友人帐第1季》一样是魔幻类")]

    three = [pick("夏目友人帐"), pick("冰菓"), pick("天空之城", kind="电影")]
    answers += [answer(reply="安静的", picks=three)] * 2
    r = post(server, "/api/home", {"mode": "auto"})[1]
    assert [s["title"] for s in r["picks"]] == ["冰菓", "天空之城"] and r["reply"] == "安静的"
    assert "慢节奏" in asked[-1] and "夏目友人帐第1季 5星" in asked[-1]
    assert "home" not in json.loads(call(server, "GET", "/api/profile")[1])
    assert post(server, "/api/home", {"mode": "fresh"})[0] == 502  # nothing it has not given yet

    # Picking again waits until the profile has changed enough, and some time has passed.
    saved = profile.values["home"]
    keep = saved["picks"] + [{**saved["picks"][0], "title": f"片{i}"} for i in range(3)]
    profile.set_home({**saved, "picks": keep})
    assert home()["stale"] is False
    for title in ("甲", "乙", "冰菓"):
        profile.mark({"title": title}, {}, stars=4)
    assert home()["stale"] is False and "冰菓" not in [s["title"] for s in home()["picks"]]
    profile.set_home({**profile.values["home"], "at": time.time() - 4000})
    assert home()["stale"] is True


def test_how_much_goes_into_the_profile(server, claude):
    asked, answers = claude
    offered = [{"like": True, "text": t} for t in ("治愈", "治愈", "慢节奏", " ", "冰菓")]
    server.RequestHandlerClass.profile.mark({"title": "冰菓"}, {}, seen=True)

    def chat(level):
        assert post(server, "/api/settings", {"record": level})[0] == 200
        answers.append(answer(remember=[dict(o) for o in offered]))
        return [r["text"] for r in post(server, "/api/ai", {"message": "想看治愈的"})[1]["remember"]]

    assert chat(0) == [] and ai.RECORD[0] in asked[-1]  # even if the model does not listen
    assert chat(4) == ["治愈", "慢节奏"] and ai.RECORD[4] in asked[-1]
    post(server, "/api/taste", {"text": "治愈", "like": False})
    assert chat(2) == ["慢节奏"]
    for bad in (-1, 5, True, "2", 1.5):
        assert post(server, "/api/settings", {"record": bad})[0] == 400


def subject(i, title, score, votes=500, day="2023-10-02", platform="TV", tags=("日本",), **more):
    return {"id": i, "name": more.pop("name", title), "name_cn": title, "date": day,
            "platform": platform, "meta_tags": list(tags), "infobox": [],
            "rating": {"score": score, "total": votes}, "images": {"common": f"{i}.jpg"}, **more}  # fmt: skip


def on_site(title, year="2023", kind="动漫"):
    return {"key": title, "title": title, "kind": kind, "year": year, "status": "", "image": ""}


def test_season_dates():
    assert [str(x) for x in seasons.span(2023, 4)] == ["2023-09-21", "2023-12-22"]
    assert [str(x) for x in seasons.span(2024, 1)] == ["2023-12-22", "2024-03-22"]
    assert seasons.current(date(2026, 12, 31)) == (2026, 4)
    assert seasons.current(date(2027, 1, 1)) == (2027, 1)


def test_the_right_season_or_none():
    def match(title, *results, day="2023-10-02", aliases=()):
        show = {"title": title, "aliases": list(aliases), "date": day}
        return (seasons.same_show(show, list(results)) or {}).get("title")

    # The names a model came up with count too, but only for the same year.
    kaguya = on_site("超时空辉夜姬", "2026", "电影")
    show = {"title": "超辉夜姬！", "aliases": ["超かぐや姫！"], "date": "2026-01-22", "episodes": 1}
    assert seasons.same_show(show, [kaguya]) == kaguya
    assert seasons.same_show({**show, "episodes": 12}, [kaguya]) is None  # a film of the same name
    bar = {"title": "调酒师 神之杯", "aliases": [], "date": "2024-04-03", "guesses": ["王牌酒保"]}
    assert seasons.same_show(bar, [on_site("王牌酒保", "2024")])
    assert seasons.same_show(bar, [on_site("王牌酒保", "2023")]) is None
    assert seasons.same_show({**bar, "guesses": []}, [on_site("王牌酒保", "2024")]) is None
    assert match("网球并不可笑嘛 4期", on_site("网球并不可笑嘛第2季", "2015"), day="2015-04-06") is None

    first, second = on_site("间谍过家家", "2022"), on_site("间谍过家家第2季")
    assert match("间谍过家家 第二季", first, second) == "间谍过家家第2季"
    assert match("间谍过家家 第二季", first) is None
    assert match("瑞克和莫蒂 第七季", on_site("瑞克与莫蒂第7季")) == "瑞克与莫蒂第7季"
    middle = on_site("无职转生到了异世界就拿出真本事第3季")
    assert match("无职转生 第三季 ～到了异世界就拿出真本事～", middle) == middle["title"]
    # A subtitle here is a season number there, but only if it is from the same year.
    school = on_site("黑执事第4季", "2024")
    assert match("黑执事 -寄宿学校篇-", school, day="2024-04-13") == "黑执事第4季"
    assert match("黑执事 -寄宿学校篇-", school) is None
    assert match("银魂°", on_site("银魂", "2008"), day="2015-04-08") is None
    assert match("虫师", on_site("虫师", kind="电影")) is None
    assert seasons.parts("石纪元 新世界 第2部分")[1] == 0


def test_season_list(server, monkeypatch):
    asked = []
    pages = [
        subject(1, "葬送的芙莉莲", 8.5), subject(2, "某剧场版", 8.4, platform="剧场版"),
        subject(3, "芙莉莲 迷你短篇", 8.3), subject(4, "少人评", 8.0, 300), subject(5, "多人评", 8.0, 900),
        subject(6, "凡人修仙传 新年番", 7.8, platform="WEB", tags=("中国",)),
    ]  # fmt: skip

    def ask(first, after, votes, offset):
        asked.append((str(first), votes, offset))
        return {"total": len(pages), "data": pages[offset : offset + 4]}

    site = {"葬送的芙莉莲": [on_site("葬送的芙莉莲")], "多人评": []}

    def search(title):
        if title not in site:
            raise d.DownloadError("网络错误")
        return site[title]

    monkeypatch.setattr(seasons, "ask", ask)
    monkeypatch.setattr(d, "search", search)

    def get(path):
        status, body = call(server, "GET", path)
        return status, json.loads(body)

    q = "year=2023&quarter=4"
    status, shows = get(f"/api/season?{q}")
    assert status == 200 and [s["title"] for s in shows] == ["葬送的芙莉莲", "多人评", "少人评", "凡人修仙传 新年番"]
    assert len(get(f"/api/season?{q}&top=3")[1]) == 3
    assert ("2023-09-21", 300, 0) in asked and len(asked) == 4  # kept, not asked again

    found = get(f"/api/season/site?{q}")[1]
    assert found["1"]["title"] == "葬送的芙莉莲" and found["1"]["have"] is False
    assert found["5"] is None and "4" not in found  # not there, and not known
    site["少人评"] = [on_site("少人评")]
    assert get(f"/api/season/site?{q}")[1]["4"]["title"] == "少人评"  # a failed search is tried again

    post(server, "/api/settings", {"regions": ["大陆"]})
    assert [s["id"] for s in get(f"/api/season?{q}")[1]] == [6]
    for bad in ("year=2023&quarter=5", "year=2099&quarter=1", "year=1980&quarter=1", "year=x&quarter=1", q + "&top=0"):
        assert get(f"/api/season?{bad}")[0] == 400


def test_one_site_show_belongs_to_one_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(d, "search", lambda title: [on_site("葬送的芙莉莲")])
    shows = [seasons.describe(subject(1, "葬送的芙莉莲 ●●的魔法", 9)), seasons.describe(subject(2, "葬送的芙莉莲", 8))]
    found = seasons.Seasons(tmp_path / "s.json", None).on_site(shows, shows)
    assert found[1] is None and found[2]["title"] == "葬送的芙莉莲"


def test_season_lists_outlive_a_restart_and_an_outage(tmp_path, monkeypatch):
    path, lists = tmp_path / "s.json", [[{"id": 1, "platform": "TV"}], [{"id": 2, "platform": "TV"}]]
    monkeypatch.setattr(seasons, "top_rated", lambda *_: lists.pop(0))
    assert seasons.Seasons(path, None).top(2023, 4) == [{"id": 1, "platform": "TV"}]
    assert seasons.Seasons(path, None).top(2023, 4) == [{"id": 1, "platform": "TV"}] and len(lists) == 1

    def down(*_):
        raise d.DownloadError("Bangumi 没有回应")

    monkeypatch.setattr(seasons, "top_rated", down)
    monkeypatch.setattr(seasons, "KEEP_HOURS", {True: 0, False: 0})
    assert seasons.Seasons(path, None).top(2023, 4) == [{"id": 1, "platform": "TV"}]
    with pytest.raises(d.DownloadError):
        seasons.Seasons(path, None).top(2022, 4)
    path.write_text("broken")
    with pytest.raises(d.DownloadError):
        seasons.Seasons(path, None).top(2023, 4)


def test_disk_space(server, monkeypatch):
    asked = []
    usage = shutil._ntuple_diskusage(1000, 660, 340)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: asked.append(p) or usage)
    status, body = call(server, "GET", "/api/disk")
    assert status == 200 and json.loads(body) == {"free": 340, "total": 1000}
    assert asked[0].exists()  # the downloads folder itself is only made with the first download


def test_other_names_are_asked_for_once(server, claude, monkeypatch, tmp_path):
    asked, answers = claude
    pages = [subject(1, "葬送的芙莉莲", 8.5), subject(2, "调酒师 神之杯", 8), subject(3, "没有的片", 7),
             subject(4, "葬送的芙莉莲 ●●的魔法", 6)]  # fmt: skip
    monkeypatch.setattr(seasons, "ask", lambda *a: {"total": 4, "data": pages})
    site = {"王牌酒保": [on_site("王牌酒保")], "葬送的芙莉莲": [on_site("葬送的芙莉莲")]}
    monkeypatch.setattr(d, "search", lambda title: site.get(title, []))
    q = "year=2023&quarter=4"
    call(server, "GET", f"/api/season?{q}")
    found = json.loads(call(server, "GET", f"/api/season/site?{q}")[1])
    assert found["1"] and not found["2"] and not found["3"] and not found["4"]

    names = [{"id": "2", "names": ["王牌酒保", ""]}, {"id": "id 3", "names": ["也没有"]},
             {"id": "4", "names": ["葬送的芙莉莲"]}, {"id": "99", "names": ["别的"]}]  # fmt: skip
    answers.append({"shows": names})
    status, body = post(server, "/api/season/names", {"ids": [2, 3, 4, 99]})
    assert status == 200 and set(body) == {"2", "3", "4"}
    assert body["2"]["title"] == "王牌酒保" and body["3"] is None
    assert body["4"] is None  # that one belongs to the show itself
    assert "没有的片" in asked[-1] and "芙莉莲" in asked[-1] and len(asked) == 1
    assert post(server, "/api/season/names", {"ids": [2, 3]})[1]["2"] and len(asked) == 1
    assert json.loads(call(server, "GET", f"/api/season/site?{q}")[1])["2"]["title"] == "王牌酒保"
    again = seasons.Seasons(tmp_path / "seasons.json", None)  # after a restart
    assert again.on_site(again.top(2023, 4), again.top(2023, 4))[2]["title"] == "王牌酒保"
    for bad in ("2", [True], ["2"], None):
        assert post(server, "/api/season/names", {"ids": bad})[0] == 400


def test_series_timeline(server, claude, monkeypatch):
    asked, answers = claude
    shows = {
        1: subject(1, "雾之国物语", 8, day="2020-01-05", eps=12),
        2: subject(2, "雾之国物语 第二季", 8, day="2021-01-05", eps=12),
        3: subject(3, "雾之国物语 第二季 第2部分", 8, day="2021-07-05", eps=10),
        4: subject(4, "剧场版 雾之国物语 之歌", 8, 2000, "2022-05-01", "剧场版", eps=1),
        5: subject(5, "雾之国物语 总集", 7, 1000, "2020-06-01", "剧场版", eps=1),
        6: subject(6, "雾之国物语 预告", 7, 5000, "2019-06-01", "OVA", eps=1),
        7: subject(7, "雾之国物语 第三季", 0, 3, "", eps=0),
        8: subject(8, "别的世界", 9, 9000, "2020-02-01"),
        9: subject(9, "雾之国物语 冷门番外", 7, 20, "2020-08-01", "OVA", eps=1),
    }  # fmt: skip
    links = {1: [("续集", 2), ("总集篇", 5), ("番外篇", 6), ("不同世界观", 8), ("番外篇", 9)],
             2: [("前传", 1), ("续集", 3)], 3: [("前传", 2), ("衍生", 4), ("续集", 7)]}  # fmt: skip
    calls = []

    def bangumi(path, body=None):
        calls.append(path)
        if body:
            return {"data": [s for s in shows.values() if s["name_cn"].startswith(body["keyword"][:2])]}
        number = int(path.split("/")[2])
        if path.endswith("/subjects"):
            return [{"id": i, "relation": r, "type": 2} for r, i in links.get(number, [])]
        return shows[number]

    monkeypatch.setattr(series, "bangumi", bangumi)
    site = [on_site("雾之国物语", "2020"), on_site("雾之国物语第2季", "2021"), on_site("歌之电影", "2022", "电影")]
    site = [{**s, "key": f"k{i}"} for i, s in enumerate(site)]
    monkeypatch.setattr(d, "search", lambda t: [s for s in site if s["title"][:2] == t[:2]])

    query = "key=k1&title=" + quote("雾之国物语第2季") + "&year=2021&kind=" + quote("动漫")
    status, body = call(server, "GET", f"/api/series?{query}")
    found = json.loads(body)
    rows = [(p["title"], p["role"], (p["site"] or {}).get("key"), p["here"]) for p in found["parts"]]
    assert status == 200 and rows == [
        ("雾之国物语", "", "k0", False),
        ("雾之国物语 总集", "总集篇", None, False),
        ("雾之国物语第2季", "", "k1", True),  # both halves are one show on the site
        ("剧场版 雾之国物语 之歌", "衍生", None, False),
        ("雾之国物语 第三季", "", None, False),
    ]
    assert found["parts"][2]["episodes"] == 22 and not found["parts"][4]["out"] and found["more"]

    answers.append({"shows": [{"id": "4", "names": ["歌之电影"]}, {"id": "5", "names": []}]})
    status, found = post(server, "/api/series/names", {"key": "k1", "title": "雾之国物语第2季", "year": "2021", "kind": "动漫"})
    assert status == 200 and found["parts"][3]["site"]["key"] == "k2" and not found["more"]
    assert "第三季" not in asked[-1]  # not out yet, so not looked for

    count = len(calls)
    call(server, "GET", "/api/series?key=k0&year=2020&kind=" + quote("动漫") + "&title=" + quote("雾之国物语"))
    assert len(calls) == count  # the same series: nothing new to fetch
    query = "key=zz&title=" + quote("没有这部") + "&kind=" + quote("动漫")
    assert json.loads(call(server, "GET", f"/api/series?{query}")[1]) == {"parts": [], "more": False}
    assert call(server, "GET", "/api/series?key=../x&title=a")[0] == 400


@pytest.fixture
def outside(server, tmp_path):
    """The same program as another device sees it."""
    ours = server.RequestHandlerClass.lan
    ours.attach(server.RequestHandlerClass, 0)
    ours.turn(True)
    yield ours._server
    ours.turn(False)


def test_other_devices_need_the_code(server, outside, tmp_path):
    port = outside.server_address[1]
    home = {"Host": f"192.168.1.5:{port}"}

    page = call(outside, "GET", "/", **home)
    assert page[0] == 200 and "配对码" in page[1].decode() and "季度榜" not in page[1].decode()
    for path in ("/api/state", "/api/lan", "/video?title=a&name=1"):
        assert call(outside, "GET", path, **home)[0] == 401
    assert call(outside, "POST", "/api/delete", {"title": "A/B", "episodes": ["01"]}, **home)[0] == 401
    for bad in ("evil.com", "8.8.8.8", "192.168.1.5.evil.com"):
        assert call(outside, "GET", "/", Host=f"{bad}:{port}")[0] == 403
        assert call(outside, "POST", "/api/pair", {"code": "1"}, Host=f"{bad}:{port}")[0] == 403
    away = {**home, "Origin": "http://evil.com"}
    code = post(server, "/api/lan", {"code": "new"})[1]["code"]
    assert call(outside, "POST", "/api/pair", {"code": code}, **away)[0] == 403
    assert call(server, "POST", "/api/pair", {"code": code})[0] == 403  # nothing to pair here

    def pair(code):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        body = json.dumps({"code": code, "name": "iPad"})
        conn.request("POST", "/api/pair", body, {**home, "Content-Type": "application/json"})
        r = conn.getresponse()
        return r.status, (r.getheader("Set-Cookie") or "").split(";")[0]

    assert pair("nope")[0] == 403
    status, cookie = pair(code)
    assert status == 200 and pair(code)[0] == 403  # works once
    mine = {**home, "Cookie": cookie}
    assert "季度榜" in call(outside, "GET", "/", **mine)[1].decode()
    info = json.loads(call(outside, "GET", "/api/info", **mine)[1])
    assert info["outside"] and str(tmp_path) not in json.dumps(info)
    assert call(outside, "GET", "/api/state", **{**mine, "Host": f"evil.com:{port}"})[0] == 403
    # Some things stay with the Mac.
    assert call(outside, "GET", "/api/lan", **mine)[0] == 502
    for path, body in (("/api/lan", {"code": "new"}), ("/api/open", {"title": "a"}), ("/api/brain", {"key": "k"})):
        assert call(outside, "POST", path, body, **mine)[0] == 502

    saved = (tmp_path / "lan.json").read_text()
    assert cookie.split("=")[1] not in saved
    again = app.lan.Lan(tmp_path / "lan.json")  # a restart
    assert again.on and again.knows(cookie.split("=")[1]) and not again.knows("") and not again.knows(None)

    device = json.loads(call(server, "GET", "/api/lan")[1])["devices"][0]
    assert device["name"] == "iPad"
    post(server, "/api/lan", {"forget": device["id"]})
    assert call(outside, "GET", "/api/state", **mine)[0] == 401


def test_codes_run_out(server, outside, monkeypatch):
    ours = server.RequestHandlerClass.lan
    code = ours.reply()["code"]
    for _ in range(app.lan.TRIES):
        assert ours.pair("nope", "") is None
    assert ours.pair(code, "") is None
    assert ours.reply()["locked"] and ours.reply()["code"] is None  # looking is not enough
    code = post(server, "/api/lan", {"code": "new"})[1]["code"]
    start = time.monotonic()
    monkeypatch.setattr(app.lan.time, "monotonic", lambda: start + app.lan.CODE_MINUTES * 60 + 1)
    assert ours.pair(code, "") is None and ours.pair(ours.reply()["code"], "")
    post(server, "/api/lan", {"on": False})
    assert ours.reply()["code"] is None and ours.pair("", "") is None


def test_progress_is_shared(server, tmp_path):
    post(server, "/api/progress", {"watched": {"某片": {"01": [100, 1400]}}, "now": {"title": "某片", "name": "01"}})
    old = {"某片": {"01": [5, 1400], "02": [9, 1400]}, "别的": {"正片": [1, 2]}}
    post(server, "/api/progress", {"watched": old, "now": {"title": "别的", "name": "正片"}, "old": True})
    found = json.loads(call(server, "GET", "/api/progress")[1])
    assert found["watched"] == {"某片": {"01": [100, 1400], "02": [9, 1400]}, "别的": {"正片": [1, 2]}}
    assert found["now"]["title"] == "某片"
    assert json.loads(call(server, "GET", "/api/state")[1])["changes"]["progress"] == 2
    assert app.Progress(tmp_path / "progress.json").values["now"]["name"] == "01"
    for bad in ({"watched": {"a": {"1": "x"}}}, {"watched": []}, {}):
        assert call(server, "POST", "/api/progress", bad)[0] == 400
