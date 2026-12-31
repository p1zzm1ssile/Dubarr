"""The checks on a cleaned copy before it replaces the original."""

import pytest

from core.plan import Plan
from core.probe import MediaInfo, Track
from core.remux import RemuxError, verify

MB = 1_000_000


def film(size, audio=("eng", "fra")):
    tracks = [Track(0, "video", "hevc")] + [Track(i + 1, "audio", "aac", lang) for i, lang in enumerate(audio)]
    return MediaInfo("/f.mkv", "matroska", 2500.0, size, tracks)


def plan(saved):
    return Plan("change", "", keep=[0, 1], saved_bytes=saved)


def test_a_full_copy_passes_even_when_the_files_statistics_were_far_out():
    # The file said the French track took 62 MB; really it was a few. Every track and the length are right
    verify(film(520 * MB), film(516 * MB, audio=("eng",)), plan(66 * MB))


def test_a_copy_far_smaller_than_expected_fails():
    with pytest.raises(RemuxError):
        verify(film(520 * MB), film(200 * MB, audio=("eng",)), plan(66 * MB))


def test_statistics_bigger_than_the_file_dont_let_a_tiny_copy_through():
    with pytest.raises(RemuxError, match="far smaller"):
        verify(film(300 * MB), film(2 * MB, audio=("eng",)), plan(820 * MB))


def test_a_copy_bigger_than_the_original_fails():
    with pytest.raises(RemuxError, match="bigger"):
        verify(film(300 * MB), film(320 * MB, audio=("eng",)), plan(10 * MB))


def test_a_track_that_changed_says_how():
    with pytest.raises(RemuxError, match="eng aac became und aac"):
        verify(film(300 * MB), film(290 * MB, audio=("und",)), plan(10 * MB))
