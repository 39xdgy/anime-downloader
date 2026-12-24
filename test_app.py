import http.client
import json
import threading
import time

import pytest

import app
import download as d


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
    srv, queue = app.make_server(tmp_path, 0)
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
    assert call(server, "POST", "/api/clear", {}, Origin="https://evil.test")[0] == 403
    assert call(server, "POST", "/api/clear", {}, **{"Content-Type": "text/plain"})[0] == 415


def test_bad_input(server):
    assert call(server, "GET", "/api/episodes?key=../x&title=a")[0] == 400
    assert call(server, "POST", "/api/download", {"key": "s"})[0] == 400
    assert call(server, "POST", "/api/open", {"title": "../..", "name": None})[0] == 502
