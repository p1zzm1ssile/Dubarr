"""Dubarr telling Plex and Emby about a changed file, against stand-ins for their APIs."""

import pytest
import requests

import utils.config as config
from core.engine import Engine
from core.store import Store
from services.connections import Emby, Plex


class FakeResponse:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status
        self.content = b"x"

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(response=self)


SECTIONS = {"MediaContainer": {"Directory": [
    {"key": 1, "title": "Movies", "Location": [{"path": "/data/media/movies"}]},
    {"key": 2, "title": "TV Shows", "Location": [{"path": "/data/media/tv"}]},
]}}


def video(key, file):
    return {"ratingKey": key, "Media": [{"Part": [{"file": file}]}]}


# Plex's "By folder" view: each folder lists its folders and films
FOLDERS = {
    "/library/sections/1/folder": {"Metadata": [
        {"title": "Film (2020)", "key": "/library/sections/1/folder?parent=101"}]},
    "/library/sections/1/folder?parent=101": {"Metadata": [
        video("500", "/data/media/movies/Film (2020)/Film (2020).mkv")]},
    "/library/sections/2/folder": {"Directory": [{"title": "Show", "key": "/library/sections/2/folder?parent=201"}]},
    "/library/sections/2/folder?parent=201": {"Directory": [
        {"title": "Season 01", "key": "/library/sections/2/folder?parent=202"}]},
    "/library/sections/2/folder?parent=202": {"Metadata": [
        video("601", "/data/media/tv/Show/Season 01/Show S01E01.mkv"),
        video("602", "/data/media/tv/Show/Season 01/Show S01E02.mkv")]},
}


@pytest.fixture
def servers(monkeypatch):
    calls = []

    def request(method, url, headers=None, params=None, json=None, timeout=None, **kwargs):
        calls.append((method, url, dict(headers or {}), dict(params or {}), json))
        if url.endswith("/library/sections"):
            return FakeResponse(SECTIONS)
        if url.endswith("/identity"):
            return FakeResponse({"MediaContainer": {"version": "1.41.3"}})
        for suffix, answer in FOLDERS.items():
            if url.endswith(suffix):
                return FakeResponse({"MediaContainer": answer})
        if url.endswith("/System/Info"):
            return FakeResponse({"Version": "4.8.10"})
        return FakeResponse({})

    monkeypatch.setattr(requests, "request", request)
    for key, value in {"plex_enabled": True, "plex_url": "http://plex:32400", "plex_api_key": "plextoken",
                       "plex_paths": [("/data/media/movies", "/movies"), ("/data/media/tv", "/tv")],
                       "emby_enabled": True, "emby_url": "http://emby:8096", "emby_api_key": "embykey",
                       "emby_paths": [], "radarr_enabled": False, "sonarr_enabled": False,
                       "bazarr_enabled": False, "jellyfin_enabled": False,
                       "library_list": [{"path": "/movies", "audio": ["eng"], "subtitles": ["eng"]},
                                        {"path": "/tv", "audio": ["eng"], "subtitles": ["eng"]},
                                        {"path": "/anime", "audio": ["jpn"], "subtitles": ["eng"]}]}.items():
        monkeypatch.setattr(config, key, value)
    return calls


def scans(calls):
    return [(url.split("32400", 1)[1], params) for method, url, headers, params, _ in calls if "/refresh" in url]


def test_plex_scans_the_folder_of_a_changed_file(servers):
    engine = Engine(Store(":memory:"))
    done = set()
    engine.notify_now("/movies/Film (2020)/Film (2020).mkv", done)
    # Two episodes of one season: the folder is only scanned once
    engine.notify_now("/tv/Show/Season 01/Show S01E01.mkv", done)
    engine.notify_now("/tv/Show/Season 01/Show S01E02.mkv", done)
    assert scans(servers) == [
        ("/library/sections/1/refresh", {"path": "/data/media/movies/Film (2020)"}),
        ("/library/sections/2/refresh", {"path": "/data/media/tv/Show/Season 01"}),
    ]
    assert all(h["X-Plex-Token"] == "plextoken" for m, u, h, p, j in servers if "plex" in u)
    # Each file is then analyzed, since a scan doesn't always read the tracks of a file changed in place
    assert [u.split("32400", 1)[1] for m, u, h, p, j in servers if m == "PUT"] == [
        "/library/metadata/500/analyze", "/library/metadata/601/analyze", "/library/metadata/602/analyze"]


def test_a_file_plex_does_not_list_yet_is_left_to_the_scan(servers):
    engine = Engine(Store(":memory:"))
    engine.notify_now("/movies/New Film (2024)/New Film (2024).mkv")
    assert scans(servers) == [("/library/sections/1/refresh", {"path": "/data/media/movies/New Film (2024)"})]
    assert not [u for m, u, h, p, j in servers if m == "PUT"]


def test_a_folder_plex_does_not_hold_is_said_once(servers):
    engine = Engine(Store(":memory:"))
    engine.notify_now("/anime/Show/Show S01E01.mkv")
    engine.notify_now("/anime/Show/Show S01E02.mkv")
    assert scans(servers) == []
    assert not [u for m, u, h, p, j in servers if m == "PUT" or "/folder" in u]
    alerts = [a for a in engine.alerts() if a["service"] == "Plex"]
    assert len(alerts) == 1 and "/anime" in alerts[0]["message"]


def test_emby_is_told_like_jellyfin(servers):
    engine = Engine(Store(":memory:"))
    engine.notify_now("/movies/Film/Film.mkv")
    told = [(u, h, j) for m, u, h, p, j in servers if "emby" in u]
    assert told == [("http://emby:8096/Library/Media/Updated", {"X-Emby-Token": "embykey"},
                     {"Updates": [{"Path": "/movies/Film/Film.mkv", "UpdateType": "Modified"}]})]
    assert Emby(config).add_tag("/movies/Film/Film.mkv", "original-language-only") is None


def test_plex_turned_off_is_left_alone(servers, monkeypatch):
    monkeypatch.setattr(config, "plex_enabled", False)
    Engine(Store(":memory:")).notify_now("/movies/Film/Film.mkv")
    assert scans(servers) == []


def test_plex_rejecting_the_token(servers, monkeypatch):
    monkeypatch.setattr(requests, "request", lambda *a, **k: FakeResponse({}, 401))
    with pytest.raises(Exception, match="Plex rejected the token"):
        Plex(config).version()


def test_test_connection_names_libraries_plex_does_not_hold(servers, monkeypatch):
    from utils.web import test_connection
    monkeypatch.setitem(config.values, "libraries", [{"path": "/movies", "audio": "", "subtitles": ""},
                                                      {"path": "/anime", "audio": "", "subtitles": ""}])
    answer = test_connection("plex", {"plex_url": "http://plex:32400", "plex_api_key": "plextoken",
                                      "plex_path_map": "/data/media/movies=/movies"})
    assert not answer["ok"]
    assert "Connected to Plex 1.41.3 (2 libraries)" in answer["message"]
    assert "holds /anime, so" in answer["message"]
