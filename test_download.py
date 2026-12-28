import shutil
import subprocess

import pytest

import download as d


def test_parse_ranges():
    assert d.parse_ranges("1-3, 5") == {1, 2, 3, 5}
    assert d.parse_ranges("all") is None
    for bad in ("", "a", "3-1", "1--2"):
        with pytest.raises(ValueError):
            d.parse_ranges(bad)


def test_episode_number():
    assert [d.episode_number(n) for n in ("01", "第12集", "576P", "OVA")] == [1, 12, None, None]


def test_select_episodes():
    eps = [{"name": n} for n in ("01", "02", "OVA")]
    assert d.select_episodes(eps, {2}) == [{"name": "02"}]
    assert d.select_episodes(eps, None) == eps
    assert d.select_episodes([{"name": "576P"}], {1}) == [{"name": "576P"}]


def test_safe_name():
    assert d.safe_name("Fate/Zero: 第1季?") == "Fate_Zero_ 第1季_"
    assert d.safe_name("..") == "untitled"


def test_parse_playlist():
    text = "#EXTM3U\n#EXTINF:10.5,\na.ts?x=1\n#EXTINF:4.5,\nb.ts\n#EXT-X-ENDLIST\n"
    urls, seconds = d.parse_playlist(text, "https://h/v/list.m3u8?k=1")
    assert urls == ["https://h/v/a.ts?x=1", "https://h/v/b.ts"]
    assert seconds == 15


def test_encrypted_or_empty_playlist_is_refused():
    with pytest.raises(d.DownloadError):
        d.parse_playlist('#EXT-X-KEY:METHOD=AES-128,URI="k"\n#EXTINF:1,\na.ts', "https://h/")
    with pytest.raises(d.DownloadError):
        d.parse_playlist("#EXTM3U\n", "https://h/")


@pytest.fixture
def segments(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=64x64:r=10:d=20", "-g", "10",
         "-f", "segment", "-segment_time", "5", str(tmp_path / "s%d.ts")],
        check=True,
    )  # fmt: skip
    return {f"https://h/s{i}.ts": (tmp_path / f"s{i}.ts").read_bytes() for i in range(4)}


PLAYLIST = "#EXTM3U\n" + "".join(f"#EXTINF:5,\ns{i}.ts\n" for i in range(4))


def test_save_episode(tmp_path, segments, monkeypatch):
    monkeypatch.setattr(d, "fetch", segments.__getitem__)
    target = tmp_path / "out" / "a.mp4"
    d.save_episode(PLAYLIST, "https://h/l.m3u8", target)
    assert d.video_seconds(target) == pytest.approx(20, abs=0.5)
    assert [p.name for p in target.parent.iterdir()] == ["a.mp4"]


def test_failed_segment_leaves_nothing_behind(tmp_path, segments, monkeypatch):
    def fetch(url):
        if url.endswith("s2.ts"):
            raise d.DownloadError("boom")
        return segments[url]

    monkeypatch.setattr(d, "fetch", fetch)
    target = tmp_path / "out" / "a.mp4"
    with pytest.raises(d.DownloadError):
        d.save_episode(PLAYLIST, "https://h/l.m3u8", target)
    assert list(target.parent.iterdir()) == []


class Reply:
    def __init__(self, url, info):
        self.url, self.info = url, info

    def json(self):
        return {"data": {"info": self.info}}


def test_show(monkeypatch):
    """The description is a bonus: without it the episodes still come."""
    detail = Reply("/v3/video/detail", [{"contxt": "第一段&amp;。\u3000\u3000第二 <b>段</b>"}])
    broken = Reply("/v3/video/detail", [])
    empty = Reply("/v3/video/languagesplaylist", [])
    listed = Reply("/v3/video/languagesplaylist", [{"playList": [{"key": "k", "name": "01", "x": 1}]}])

    def watch(*replies):
        def _watch(self, path, matches, read, enough):
            assert all(matches(r.url) for r in replies) and not enough()
            return next((f for r in replies if (f := read(r)) is not None), None)

        monkeypatch.setattr(d.Site, "_watch", _watch)
        return d.Site().show("k")

    episodes = [{"key": "k", "name": "01"}]
    assert watch(detail, empty, listed)["about"].split("\n")[0] == "第一段&。"
    assert watch(listed, detail)["episodes"] == episodes
    for replies in ((broken, listed), (listed,)):
        found = watch(*replies)
        assert (found["about"], found["episodes"]) == ("", episodes)
    with pytest.raises(d.DownloadError):
        watch(detail)
