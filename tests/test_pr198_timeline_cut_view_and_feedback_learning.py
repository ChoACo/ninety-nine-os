"""PR-198: TimelineCutView widget + grouping boundary & recognition feedback learning."""

from __future__ import annotations

import os
from pathlib import Path

from PyQt6.QtWidgets import QApplication

from nnos.hud.views.intake_review import IntakeReviewView
from nnos.hud.widgets.timeline_cut_view import TimelineCutItem, TimelineCutView
from nnos.intelligence.intake_feedback_learner import (
    GroupingBoundaryLearner,
    RecognitionFeedbackLearner,
)

_QAPP: QApplication | None = None


def _ensure_qapp() -> QApplication:
    global _QAPP
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    _QAPP = app
    return app


def test_grouping_boundary_learner_calibrates_and_persists(tmp_path: Path) -> None:
    profile = tmp_path / "boundary_profile.json"
    learner = GroupingBoundaryLearner(profile)

    # Record user splits at ~60s / low sim, and merges at ~20s / high sim
    learner.record_feedback(is_cut=True, time_gap_sec=60.0, visual_similarity=0.42)
    learner.record_feedback(is_cut=True, time_gap_sec=70.0, visual_similarity=0.48)
    learner.record_feedback(is_cut=False, time_gap_sec=20.0, visual_similarity=0.82)
    th = learner.record_feedback(is_cut=False, time_gap_sec=10.0, visual_similarity=0.88)

    assert th.split_samples == 2
    assert th.merge_samples == 2
    assert 35.0 <= th.time_gap_sec <= 45.0
    assert 0.60 <= th.similarity_threshold <= 0.70

    # Reload from disk and verify classification
    reloaded = GroupingBoundaryLearner(profile)
    assert reloaded.classify_boundary(time_gap_sec=80.0, visual_similarity=0.35) == "CUT"
    assert reloaded.classify_boundary(time_gap_sec=5.0, visual_similarity=0.90) == "KEEP"


def test_recognition_feedback_learner_promotes_after_min_hits(tmp_path: Path) -> None:
    profile = tmp_path / "recognition_profile.json"
    learner = RecognitionFeedbackLearner(profile, min_hits_to_promote=2)

    # First correction does not promote yet (guards against 1-off typos)
    r1 = learner.record_correction("brand", "랄프로렌", "폴로 랄프로렌")
    assert r1 is not None and r1["promoted"] is False
    out1, applied1 = learner.apply_learned_corrections({"brand": "랄프로렌", "size": "L"})
    assert out1["brand"] == "랄프로렌"
    assert applied1 == []

    # Second identical correction promotes the rule
    r2 = learner.record_correction("brand", "랄프로렌", "폴로 랄프로렌")
    assert r2 is not None and r2["promoted"] is True

    # Reloaded learner applies promoted rule automatically
    reloaded = RecognitionFeedbackLearner(profile, min_hits_to_promote=2)
    out2, applied2 = reloaded.apply_learned_corrections({"brand": "랄프로렌", "size": "L"})
    assert out2["brand"] == "폴로 랄프로렌"
    assert applied2 == ["brand: 랄프로렌 -> 폴로 랄프로렌"]


def test_timeline_cut_view_splits_merges_and_integrates_with_intake_review() -> None:
    _ensure_qapp()
    view = TimelineCutView()
    items = [
        TimelineCutItem("p1.jpg", "09:00:00", 0, 0.0, 1.0),
        TimelineCutItem("p2.jpg", "09:00:05", 0, 5.0, 0.9),
        TimelineCutItem("p3.jpg", "09:01:20", 1, 75.0, 0.4),
        TimelineCutItem("p4.jpg", "09:01:25", 1, 5.0, 0.88),
    ]
    view.set_items(items)
    assert view.current_groups() == [["p1.jpg", "p2.jpg"], ["p3.jpg", "p4.jpg"]]

    toggled: list[tuple[int, bool, float, float]] = []
    view.boundary_toggled.connect(lambda idx, cut, gap, sim: toggled.append((idx, cut, gap, sim)))

    # Merge boundary 1 (between p2 and p3) -> 1 single group
    view.toggle_boundary(1)
    assert view.current_groups() == [["p1.jpg", "p2.jpg", "p3.jpg", "p4.jpg"]]
    assert toggled[-1] == (1, False, 75.0, 0.4)

    # Split boundary 0 (between p1 and p2) -> 2 groups
    view.toggle_boundary(0)
    assert view.current_groups() == [["p1.jpg"], ["p2.jpg", "p3.jpg", "p4.jpg"]]

    # Reset restores initial 2-2 split
    view.reset_boundaries()
    assert view.current_groups() == [["p1.jpg", "p2.jpg"], ["p3.jpg", "p4.jpg"]]

    # IntakeReviewView mounts TimelineCutView cleanly and emits manual_photo_groups
    intake = IntakeReviewView()
    intake.set_timeline_items(items)
    emitted: list[dict] = []
    intake.intake_requested.connect(lambda payload: emitted.append(payload))
    intake._emit_intake()
    assert emitted and emitted[0]["manual_photo_groups"] == [
        ["p1.jpg", "p2.jpg"],
        ["p3.jpg", "p4.jpg"],
    ]
