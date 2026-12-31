import time
import datetime

import pytest

import utils.config as config
from core.engine import in_window, next_working, working_hours
from services.connections import webhook_paths
from utils import languages
from utils.paths import inside, to_local, to_remote


def test_language_aliases():
    for value in ("fre", "fra", "fr", "French", "français", "fr-CA"):
        assert languages.normalise(value) == "fra"
    assert languages.normalise("") == "und"
    assert languages.normalise("qaa") == "und"
    assert languages.normalise("xyz") == "und"
    assert languages.normalise("mul") == "mul"


def test_language_list():
    assert languages.parse_list("English, jpn, fr, eng") == ["eng", "jpn", "fra"]
    with pytest.raises(ValueError, match="recognise: Klingonese"):
        languages.parse_list("eng, Klingonese")
    assert languages.describe(["kor", "spa"]) == "Korean + Spanish"


def test_path_mapping():
    pairs = [("/data/media", "/media"), ("/data/media/movies", "/movies")]
    assert to_local("/data/media/movies/A/a.mkv", pairs) == "/movies/A/a.mkv"
    assert to_local("/data/media/tv/B/b.mkv", pairs) == "/media/tv/B/b.mkv"
    assert to_local("/elsewhere/c.mkv", pairs) == "/elsewhere/c.mkv"
    assert to_remote("/movies/A/a.mkv", pairs) == "/data/media/movies/A/a.mkv"
    # A folder that only starts with the same letters isn't a match
    assert to_local("/data/mediaextra/x.mkv", pairs) == "/data/mediaextra/x.mkv"
    assert inside("/movies/A/a.mkv", "/movies/")
    assert not inside("/movies2/a.mkv", "/movies")


def test_time_window():
    at = lambda h: datetime.datetime(2026, 1, 1, h)
    assert in_window(0, 0, at(13))
    assert in_window(1, 7, at(1)) and in_window(1, 7, at(6)) and not in_window(1, 7, at(7))
    # Across midnight
    assert in_window(22, 6, at(23)) and in_window(22, 6, at(2)) and not in_window(22, 6, at(12))


def test_working_days(monkeypatch):
    # 2027-01-01 is a Friday
    at = lambda day, h: datetime.datetime(2027, 1, day, h)
    weekend = config.DAYS["Saturday and Sunday"]
    assert in_window(0, 0, at(2, 13), weekend) and not in_window(0, 0, at(1, 13), weekend)
    assert in_window(1, 7, at(3, 2), weekend) and not in_window(1, 7, at(4, 2), weekend)
    # Hours past midnight belong to the night they start
    nights = config.DAYS["Friday and Saturday nights"]
    assert in_window(22, 6, at(1, 23), nights) and in_window(22, 6, at(2, 5), nights)
    assert in_window(22, 6, at(3, 5), nights) and not in_window(22, 6, at(3, 23), nights)
    assert not in_window(22, 6, at(1, 5), nights)  # Thursday night

    monkeypatch.setattr(config, "active_from", 1)
    monkeypatch.setattr(config, "active_until", 7)
    monkeypatch.setattr(config, "active_days", "Monday to Friday")
    assert working_hours(at(1, 3)) and not working_hours(at(2, 3))
    # From Friday afternoon the next working hour is Monday at 1
    assert next_working(at(1, 15).timestamp()) == at(4, 1).timestamp()
    inside = at(4, 3).replace(minute=20).timestamp()
    assert next_working(inside) == inside
    monkeypatch.setattr(config, "active_days", "Not a choice")  # falls back to every day
    assert working_hours(at(2, 3))


def test_webhook_paths():
    radarr = {"eventType": "Download", "movie": {"folderPath": "/movies/Film (2020)"},
              "movieFile": {"relativePath": "Film.mkv"}}
    assert webhook_paths(radarr, "radarr") == ["/movies/Film (2020)/Film.mkv"]
    radarr["movieFile"]["path"] = "/movies/Film (2020)/Film.mkv"
    assert webhook_paths(radarr, "radarr") == ["/movies/Film (2020)/Film.mkv"]
    sonarr = {"eventType": "Download", "series": {"path": "/tv/Show"},
              "episodeFiles": [{"relativePath": "S01/E1.mkv"}, {"path": "/tv/Show/S01/E2.mkv"}]}
    assert webhook_paths(sonarr, "sonarr") == ["/tv/Show/S01/E1.mkv", "/tv/Show/S01/E2.mkv"]


def test_library_settings():
    libs = config.coerce(config.FIELDS_BY_KEY["libraries"], [
        {"path": "/movies/", "audio": "", "subtitles": ""},
        {"path": "/anime", "audio": "Japanese, English", "subtitles": "en"},
        {"path": "", "audio": "", "subtitles": ""},
    ])
    assert libs == [{"path": "/movies", "audio": "", "subtitles": ""},
                    {"path": "/anime", "audio": "jpn,eng", "subtitles": "eng"}]
    for bad in ([{"path": "movies"}], [{"path": "/"}], [{"path": "/a"}, {"path": "/a/"}], [{"path": "/a", "audio": "zz"}]):
        with pytest.raises(ValueError):
            config.coerce(config.FIELDS_BY_KEY["libraries"], bad)


def test_language_and_path_map_settings():
    assert config.coerce(config.FIELDS_BY_KEY["audio_languages"], "English, Japanese") == "eng,jpn"
    with pytest.raises(ValueError):
        config.coerce(config.FIELDS_BY_KEY["audio_languages"], "")
    with pytest.raises(ValueError):
        config.coerce(config.FIELDS_BY_KEY["radarr_path_map"], "/data/movies")
    assert config.coerce(config.FIELDS_BY_KEY["radarr_path_map"], "/data/movies=/movies") == "/data/movies=/movies"


def test_another_sample_comes_from_elsewhere():
    from core.probe import MediaInfo
    from core.tagging import SAMPLE_POSITIONS, sample_start
    film = MediaInfo(path="/m/film.mkv", container="matroska", duration=6000, size=1)
    starts = [sample_start(film, part=n) for n in range(len(SAMPLE_POSITIONS))]
    assert starts[0] == 1500  # a quarter of the way in, as before
    assert len(set(starts)) == len(starts)
    assert sample_start(film, part=len(SAMPLE_POSITIONS)) == 1500  # round again
    assert sample_start(MediaInfo(path="/m/short.mkv", container="matroska", duration=60, size=1), part=3) == 0


def test_total_saved_adds_up_every_run(tmp_path):
    from core.store import Store
    store = Store(str(tmp_path / "db"))
    for run_size in (3, 5):  # two scans
        run = store.start_run("scheduled")
        h = store.add_history(run, f"/movies/{run_size}.mkv", None, run_size * 1000, "Removed", [])
        store.update_history(h, new_size=1000, state="done")
    gone = store.add_history(None, "/movies/sub.srt", None, 50, "Removed a subtitle file", [])
    store.update_history(gone, state="purged")
    back = store.add_history(None, "/movies/back.mkv", None, 9000, "Removed", [])
    store.update_history(back, new_size=1000, state="restored")
    assert store.total_saved() == {"files": 3, "saved_bytes": 2000 + 4000 + 50}
    assert store.total_saved(since=time.time() + 60) == {"files": 0, "saved_bytes": 0}
    _, rows = store.history()
    assert {r["path"]: r["saved"] for r in rows} == {
        "/movies/3.mkv": 2000, "/movies/5.mkv": 4000, "/movies/sub.srt": 50, "/movies/back.mkv": 0}
