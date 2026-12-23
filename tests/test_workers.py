import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import workers  # noqa: E402


def test_same_moment_from_two_models_scores_higher():
    a = {"start": 100, "end": 130, "score": 7, "why_uk": "a"}
    b = {"start": 105, "end": 128, "score": 7, "why_uk": "b"}
    alone = {"start": 500, "end": 520, "score": 7, "why_uk": "c"}
    best, other = workers.merge({"one": [a, alone], "two": [b]})
    assert (best["start"], best["score"], best["by"]) == (100, 8, ["one", "two"])
    assert other["score"] == 7


def test_answer_wrapped_in_text_is_parsed():
    assert workers.as_list('Sure:\n```json\n[{"start": 1}]\n```') == [{"start": 1}]
    assert workers.as_list("nothing good here") == []
