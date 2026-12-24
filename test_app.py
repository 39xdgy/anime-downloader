import http.client
import json
import subprocess
import threading
import time

import pytest

import app
import download as d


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
    monkeypatch.setattr(
        app, "fetch_episodes", lambda key: [{"key": f"k{i}", "name": f"0{i}"} for i in range(1, 5)]
    )
    monkeypatch.setattr(d, "hot_lists", lambda: {
        "动漫": [card("a", "仙逆", "大陆", ""), card("b", "海贼王", "日本", "")]
    })  # fmt: skip
    monkeypatch.setattr(app, "fetch_recommendations", lambda kind: {
        "guess": [card("b", "海贼王", "日本"), card("c", "A/B", "日本"), card("e", "X", "泰国")],
        "new": [card("a", "仙逆", "大陆")],
    })  # fmt: skip
    srv, queue = app.make_server(tmp_path / "out", 0, tmp_path / "settings.json")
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
    eps = json.loads(call(server, "GET", "/api/episodes?key=s&title=A/B")[1])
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
    assert call(server, "GET", "/api/episodes?key=../x&title=a")[0] == 400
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
    for bad in ({"kinds": ["游戏"]}, {"kinds": "动漫"}, {"hideOwned": 1}, {"other": True}, [1]):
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
    private = ["downloads/片名/片名 - 01.mp4", "downloads/x.txt", "a.mp4", "a.ts", "settings.json"]
    done = subprocess.run(
        ["git", "-c", "core.quotePath=false", "check-ignore", "--no-index", *private],
        cwd=d.ROOT, capture_output=True, text=True,
    )  # fmt: skip
    assert done.stdout.splitlines() == private
