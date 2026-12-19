import importlib.util
import sys
from pathlib import Path

import numpy as np
import pytest

spec = importlib.util.spec_from_file_location(
    "voiceprint", Path(__file__).resolve().parents[1] / "voiceprint" / "voiceprint.py")
vp = importlib.util.module_from_spec(spec)
sys.modules["voiceprint"] = vp   # dataclasses look their module up there
spec.loader.exec_module(vp)


def test_who_comes_from_the_labels():
    assert vp.who_of("pos", "hey taco in preroll") == "keith"
    assert vp.who_of("pos", "user: Lynda hey taco") == "lynda"
    assert vp.who_of("neg", "user: Lynda talking") == "lynda"    # her voice, no wake word
    assert vp.who_of("neg", "user: TV") == "tv"
    assert vp.who_of("neg", "other speech") == "other"
    assert vp.who_of("pos", "user said hey taco in kitchen (heard from next room)") == "keith"
    assert vp.who_of("skip", "no words") is None


def test_day_folds_never_share_a_day_and_cover_all():
    days = ["20261101", "20261101", "20261102", "20261103", "20261104", "20261105"]
    folds = vp.day_folds(days, 2)
    assert len(folds) == 2 and not (folds[0] & folds[1])
    assert folds[0] | folds[1] == set(days)
    assert vp.day_folds(["20261101"], 5) == [{"20261101"}]     # never more folds than days


def test_threshold_allows_at_most_the_false_rate():
    imp = list(np.linspace(0.0, 0.5, 100))                     # 2% may pass: the top 2
    t, ok, bad = vp.threshold_for([0.6, 0.7, 0.45, 0.2], imp, 0.02)
    assert bad <= 0.02 and t > imp[-3]
    assert ok == 0.5                                            # 0.6 and 0.7 pass
    t, ok, bad = vp.threshold_for([0.9], [0.1], 0.02)           # too few impostors to spare one
    assert t > 0.1 and ok == 1.0 and bad == 0.0


def _voice(rng, base, n):
    return [base + rng.normal(0, 0.15, base.shape) for _ in range(n)]


def test_cv_scores_separate_voices_without_scoring_a_day_against_itself():
    rng = np.random.default_rng(1)
    keith, lynda, tv = (rng.normal(0, 1, 32) for _ in range(3))
    clips, embs = [], {}
    for i, e in enumerate(_voice(rng, keith, 20)):
        clips.append(vp.Clip(f"wake/k{i}", "kitchen", "keith", f"202611{i % 10:02d}"))
        embs[f"wake/k{i}"] = e
    for i, e in enumerate(_voice(rng, lynda, 4)):
        clips.append(vp.Clip(f"wake/l{i}", "kitchen", "lynda", "20261101"))
        embs[f"wake/l{i}"] = e
    for i, e in enumerate(_voice(rng, tv, 5)):
        clips.append(vp.Clip(f"near_miss/t{i}", "kitchen", "tv", "20261102"))
        embs[f"near_miss/t{i}"] = e
    rows = vp.cv_scores(clips, embs, k=5)
    assert len(rows) == len(clips)                             # every clip scored once
    by = {r["clip"]: r for r in rows}
    assert min(by[f"wake/k{i}"]["room_score"] for i in range(20)) > 0.8
    assert max(by[f"near_miss/t{i}"]["all"] for i in range(5)) < 0.5
    for i in range(4):                                         # lynda: closer to herself
        assert by[f"wake/l{i}"]["best_other"] > by[f"wake/l{i}"]["all"]


def test_centroid_of_nothing_is_none_and_unit_length_otherwise():
    assert vp.centroid([]) is None
    c = vp.centroid([np.array([3.0, 0.0]), np.array([0.0, 1.0])])
    assert np.linalg.norm(c) == pytest.approx(1.0)
