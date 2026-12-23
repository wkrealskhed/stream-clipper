import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import clipper  # noqa: E402


def test_hms_and_parse_time_are_inverse():
    assert clipper.hms(3725) == "01:02:05"
    assert clipper.parse_time("01:02:05") == 3725
    assert clipper.parse_time(None) is None


@pytest.mark.parametrize("url", ["https://www.twitch.tv/videos/123456789", "123456789"])
def test_vod_id(url):
    assert clipper.vod_id(url) == "123456789"


def test_vod_id_rejects_other_links():
    with pytest.raises(SystemExit):
        clipper.vod_id("https://example.com/watch")


def test_subtitles_split_on_pause_and_do_not_overlap():
    words = [(0.0, 0.4, "one"), (0.4, 0.8, "two"), (3.0, 3.4, "three")]
    subs = clipper.parse_srt_text(clipper.make_srt(words))
    assert [s[2] for s in subs] == ["one two", "three"]
    assert all(a[1] <= b[0] for a, b in zip(subs, subs[1:]))


def test_vertical_layout_without_webcam():
    vf, seam = clipper.layout_vf({}, 1920, 1080, 0.5)
    assert "scale=1080:1920" in vf
    assert seam is None


def test_vertical_layout_with_webcam_splits_frame_in_half():
    _, seam = clipper.layout_vf({"cam": [12, 292, 466, 252], "face": 0.5}, 1920, 1080, 0.5)
    assert seam == 960
