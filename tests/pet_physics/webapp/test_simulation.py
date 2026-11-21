"""Tests the simulation and recording of an order for the web app (`pet_physics.webapp.simulation`)."""

import base64

import numpy as np
import pytest

from pet_physics.data_model.packing.action import Action
from pet_physics.data_model.packing.packing_plan import PackingPlan
from pet_physics.webapp.plans import OrderPlan
from pet_physics.webapp.simulation import SimulationCancelled, SimulationSettings, describe_boxes, run_simulation


def _two_box_stack() -> OrderPlan:
    def action(sequence: int, z: int) -> Action:
        item = {
            "article": f"article-{sequence}",
            "id": f"0000{sequence}",
            "product_group": "test",
            "length/mm": 600,
            "width/mm": 400,
            "height/mm": 300,
            "weight/kg": 8.0,
            "sequence": sequence,
        }
        return Action.from_dict({"item": item, "orientation": 0, "flb_coordinates": [0, 0, z]})

    return OrderPlan(id="stack", packing_plan=PackingPlan(id="stack", actions=[action(1, 0), action(2, 300)]), n_items=2)


FAST = SimulationSettings(teleport_interval_s=0.5, settle_time_s=0.5, fps=10)


def test_settings_from_request() -> None:
    """Missing keys keep their defaults; bad values are rejected."""
    settings = SimulationSettings.from_request({"check_type": "static", "static_duration_s": 3})
    assert settings.check_type == "static"
    assert settings.static_duration_s == 3.0
    assert settings.teleport_interval_s == SimulationSettings().teleport_interval_s
    for bad in ({"check_type": "wiggle"}, {"teleport_interval_s": 0}, {"fps": 100}, {"settle_time_s": -1}):
        with pytest.raises(ValueError):
            SimulationSettings.from_request(bad)


def test_describe_boxes() -> None:
    """Boxes are described at their planned centre, in metres, with the full (reduced) box size."""
    boxes = describe_boxes(_two_box_stack())
    assert [b["center"] for b in boxes] == [pytest.approx([0.29995, 0.19995, 0.14995]), pytest.approx([0.29995, 0.19995, 0.44995])]
    assert boxes[0]["size"] == pytest.approx([0.5999, 0.3999, 0.2999])
    assert boxes[0]["size_mm"] == [600, 400, 300]
    assert len(boxes[0]["rgba"]) == 4


def test_one_by_one_recording() -> None:
    """A stable two-box stack: one frame per 1/fps seconds, the boxes appear in order, and both stay in place."""
    progress = []
    result = run_simulation(_two_box_stack(), FAST, progress.append)
    n_frames, n_bodies = len(result["times"]), len(result["bodies"])
    poses = np.frombuffer(base64.b64decode(result["poses"]), dtype="<f4").reshape(n_frames, n_bodies, 7)
    assert n_bodies == 2
    assert n_frames == pytest.approx(FAST.total_time_s(2) * FAST.fps, abs=2)
    first, second = result["appear_frame"]
    assert 0 < first < second < n_frames
    assert poses[-1, 1, 2] == pytest.approx(0.45, abs=0.01)   # the top box ends on the bottom one
    assert result["evaluation"]["is_stable"] is True
    assert all(box["within_threshold"] for box in result["evaluation"]["boxes"])
    assert progress and progress[-1] == pytest.approx(1.0, abs=0.05)


def test_static_recording() -> None:
    """In a static run every box is on the pallet from the first frame."""
    result = run_simulation(_two_box_stack(), SimulationSettings(check_type="static", static_duration_s=1, fps=10))
    assert result["appear_frame"] == [0, 0]
    assert result["evaluation"]["is_stable"] is True


def test_cancel() -> None:
    """A run that is asked to stop raises SimulationCancelled."""
    with pytest.raises(SimulationCancelled):
        run_simulation(_two_box_stack(), FAST, cancelled=lambda: True)


def _thin_stack() -> OrderPlan:
    """Six boxes 200 mm deep along x, 1200 mm tall together: slender in x, squat in y."""

    def action(sequence: int) -> Action:
        item = {
            "article": "thin", "id": f"0000{sequence}", "product_group": "test", "length/mm": 200, "width/mm": 600,
            "height/mm": 200, "weight/kg": 4.0, "sequence": sequence,
        }  # fmt: skip
        return Action.from_dict({"item": item, "orientation": 0, "flb_coordinates": [400, 100, 200 * (sequence - 1)]})

    return OrderPlan(id="thin", packing_plan=PackingPlan(id="thin", actions=[action(i) for i in range(1, 7)]), n_items=6)


def test_shake_topples_a_slender_stack() -> None:
    """Moving the pallet about topples a stack six times as tall as it is deep; a single box stays where it is."""
    still = SimulationSettings(check_type="static", static_duration_s=2, fps=10)
    assert run_simulation(_thin_stack(), still)["evaluation"]["is_stable"]
    assert run_simulation(_thin_stack(), still)["base_offset"] is None
    shaken = SimulationSettings(check_type="static", static_duration_s=2, fps=10, shake_g=0.3, shake_moves=6)
    result = run_simulation(_thin_stack(), shaken)
    assert not result["evaluation"]["is_stable"]
    # The pallet moved and came to rest again; the recording covers the packing, the moves and the settling.
    offsets = np.asarray(result["base_offset"])
    assert offsets.shape == (len(result["times"]), 2)
    assert np.abs(offsets).max() > 0.05 and np.allclose(offsets[0], 0)
    assert result["times"][-1] == pytest.approx(shaken.total_time_s(6), abs=0.2)
    assert shaken.total_time_s(6) == pytest.approx(2 + 6 * (2 * 0.5 + 1.0) + 1.0)

    low = OrderPlan(id="low", packing_plan=PackingPlan(id="low", actions=_thin_stack().packing_plan.actions[:1]), n_items=1)
    assert run_simulation(low, shaken)["evaluation"]["is_stable"]
    with pytest.raises(ValueError):
        SimulationSettings.from_request({"shake_g": 2})
    with pytest.raises(ValueError):
        SimulationSettings.from_request({"shake_moves": 0})
