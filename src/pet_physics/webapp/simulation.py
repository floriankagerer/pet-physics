"""Runs the PET-Physics simulation of one order for the web app and records it for playback in the browser."""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Literal

import mujoco
import numpy as np

from pet_physics.conversion.bed_bpp.configuration_factory_from_bed_bpp import (
    create_model_configuration_from_packing_plan,
)
from pet_physics.data_model.evaluation.pose.threshold_pose_delta import ThresholdPoseDelta
from pet_physics.data_model.evaluation.stability_check import StabilityCheck
from pet_physics.data_model.evaluation.stability_check_configuration import StabilityCheckConfiguration
from pet_physics.data_model.model_configuration import ModelConfiguration
from pet_physics.data_model.packing.orientation import Orientation
from pet_physics.evaluation.pose.evaluator_pose_delta import EvaluatorPoseDelta
from pet_physics.modeling.model_generation.model_generator import ModelGenerator
from pet_physics.modeling.model_generation.model_generator_configuration import RigidNewton
from pet_physics.simulation import load_mujoco_model_from_string
from pet_physics.simulation.callbacks.base_callback import BaseCallback
from pet_physics.simulation.callbacks.recorder_callback import RecorderCallback
from pet_physics.simulation.pet_physics_core import PETPhysicsCore
from pet_physics.simulation.physical_quantities.collection_body_quantities import CollectionBodyQuantities
from pet_physics.simulation.physical_quantities.recorders.pose_recorder import PoseRecorder
from pet_physics.webapp.plans import OrderPlan

CheckType = Literal["one_by_one", "static"]

# The stability thresholds of the stability-evaluation demo (examples/demo_stability_evaluation.py).
STABILITY_THRESHOLD = ThresholdPoseDelta(
    max_x_delta_m=0.02, max_y_delta_m=0.02, max_z_delta_m=0.02, max_tiltedness_degrees=20
)
BOX_SIZE_REDUCTION_MM = 0.1


SHAKE_PAUSE_S = 1.0
"""Simulated seconds the pallet stands still after each move of a shake."""
SHAKE_SETTLE_S = 1.0
"""Simulated seconds after the last move, before the boxes' positions are judged."""


@dataclass(frozen=True)
class SimulationSettings:
    """What to simulate and how to record it.

    Attributes:
        check_type: "one_by_one" teleports the boxes onto the pallet one at a time, in packing order; "static" starts
            with every box in place.
        teleport_interval_s: Simulated seconds between two teleports ("one_by_one").
        settle_time_s: Simulated seconds after the last teleport ("one_by_one").
        static_duration_s: Simulated seconds of a "static" run.
        fps: Recorded frames per simulated second.
        shake_g: After the boxes are packed and have settled, the pallet is moved about: each move accelerates it in a
            random horizontal direction at this share of gravity, then brakes it to a stop at the same rate (0 = no
            moves). 0.2 is a brisk forklift or conveyor start.
        shake_moves: The number of such moves.
        shake_move_s: Simulated seconds of each acceleration, and of each braking; a pause of `SHAKE_PAUSE_S` follows.
        shake_seed: Seed of the random directions, so that two plans see the same moves.
    """

    check_type: CheckType = "one_by_one"
    teleport_interval_s: float = 0.7
    settle_time_s: float = 5.0
    static_duration_s: float = 10.0
    fps: int = 20
    shake_g: float = 0.0
    shake_moves: int = 8
    shake_move_s: float = 0.5
    shake_seed: int = 1

    @classmethod
    def from_request(cls, values: dict) -> SimulationSettings:
        """Builds settings from a request body, keeping the defaults for missing keys and checking the ranges."""
        defaults = cls()
        settings = cls(
            check_type=values.get("check_type", defaults.check_type),
            teleport_interval_s=float(values.get("teleport_interval_s", defaults.teleport_interval_s)),
            settle_time_s=float(values.get("settle_time_s", defaults.settle_time_s)),
            static_duration_s=float(values.get("static_duration_s", defaults.static_duration_s)),
            fps=int(values.get("fps", defaults.fps)),
            shake_g=float(values.get("shake_g", defaults.shake_g)),
            shake_moves=int(values.get("shake_moves", defaults.shake_moves)),
            shake_move_s=float(values.get("shake_move_s", defaults.shake_move_s)),
            shake_seed=int(values.get("shake_seed", defaults.shake_seed)),
        )
        if not 0 <= settings.shake_g <= 1:
            raise ValueError("shake_g must be between 0 and 1")
        if not 1 <= settings.shake_moves <= 100 or not 0.05 <= settings.shake_move_s <= 5:
            raise ValueError("shake_moves must be within [1, 100] and shake_move_s within [0.05, 5]")
        if settings.check_type not in ("one_by_one", "static"):
            raise ValueError("check_type must be 'one_by_one' or 'static'")
        if not 0.1 <= settings.teleport_interval_s <= 10:
            raise ValueError("teleport_interval_s must be between 0.1 and 10")
        if not 0 <= settings.settle_time_s <= 120 or not 0.5 <= settings.static_duration_s <= 120:
            raise ValueError("settle_time_s must be within [0, 120] and static_duration_s within [0.5, 120]")
        if not 1 <= settings.fps <= 60:
            raise ValueError("fps must be between 1 and 60")
        return settings

    def stability_check(self) -> StabilityCheck:
        """The PET-Physics stability check for these settings."""
        return StabilityCheck(
            check_type=self.check_type,
            check_configuration=StabilityCheckConfiguration(
                parameters={
                    "total_simulation_time_seconds": self.static_duration_s + self.shake_time_s(),
                    "box_size_reduction_absolute_mm": BOX_SIZE_REDUCTION_MM,
                }
            ),
        )

    def packing_time_s(self, n_boxes: int) -> float:
        """The simulated time until `n_boxes` boxes are packed and have settled; the shake, if any, starts then."""
        if self.check_type == "static":
            return self.static_duration_s
        return (n_boxes + 1) * self.teleport_interval_s + self.settle_time_s

    def shake_time_s(self) -> float:
        """The simulated time of the shake (0 without one)."""
        if self.shake_g <= 0:
            return 0.0
        return self.shake_moves * (2 * self.shake_move_s + SHAKE_PAUSE_S) + SHAKE_SETTLE_S

    def total_time_s(self, n_boxes: int) -> float:
        """The simulated time of a run with `n_boxes` boxes."""
        return self.packing_time_s(n_boxes) + self.shake_time_s()


class SimulationCancelled(Exception):
    """Raised when a simulation is cancelled before it finishes."""


def build_model(order: OrderPlan, check_type: CheckType) -> tuple[ModelConfiguration, mujoco.MjModel]:
    """Converts an order's plan into a PET-Physics model configuration and the MuJoCo model for it."""
    settings = SimulationSettings(check_type=check_type)
    configuration = create_model_configuration_from_packing_plan(order.packing_plan, settings.stability_check())
    xml = ModelGenerator().generate(RigidNewton(), configuration).to_xml_string()
    return configuration, load_mujoco_model_from_string(xml)


def describe_boxes(order: OrderPlan) -> list[dict]:
    """The boxes of an order's plan as the browser draws them: item data, planned placement, size and colour.

    Positions and sizes are in metres in the simulation's frame (pallet corner at the origin, z up); `center` is the
    planned position of the box centre, which is also the MuJoCo body position.
    """
    configuration, model = build_model(order, "static")
    boxes = []
    for action, teleport in zip(order.packing_plan.actions, configuration.teleports):
        body_id = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, teleport.name)
        geom_id = int(model.body_geomadr[body_id])
        item = action.item
        length, width, height = Orientation(action.orientation).get_item_size(item)
        boxes.append(
            {
                "name": teleport.name,
                "item": item.to_dict(),
                "orientation": int(action.orientation),
                "flb_mm": list(action.flb_coordinates.xyz),
                "size_mm": [length, width, height],
                "size": [2 * float(s) for s in model.geom_size[geom_id]],
                "center": [float(c) for c in teleport.target_position],
                "rgba": [float(c) for c in model.geom_rgba[geom_id]],
            }
        )
    return boxes


class FrameRecorder(BaseCallback):
    """Records every box's pose `fps` times per simulated second, and the frame at which each box is teleported onto
    the pallet. Also reports progress and stops the run when asked to."""

    def __init__(
        self,
        body_names: list[str],
        fps: int,
        all_visible_from_start: bool,
        progress: Callable[[float], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__()
        self._names = body_names
        self._fps = fps
        self._all_visible = all_visible_from_start
        self._progress = progress
        self._cancelled = cancelled
        self._ids: list[int] = []
        self.times: list[float] = []
        self.frames: list[np.ndarray] = []
        self.appear_frame: dict[str, int] = {}
        self.was_cancelled = False

    def init_callback(self, core: PETPhysicsCore) -> list[int]:
        self._core = core
        self._ids = [mujoco.mj_name2id(core.model, mujoco.mjtObj.mjOBJ_BODY, n) for n in self._names]
        every = max(1, round(1.0 / self._fps / core.mj_model_timestep))
        return self.call_on_every_nth_mj_step(every)

    def _pending_names(self) -> set[str]:
        pending = set()
        for entry in self.core.body_teleporter.body_teleports:
            for teleport in entry if isinstance(entry, list) else [entry]:
                pending.add(teleport.name)
        return pending

    def call(self) -> bool:
        data = self.core.data
        pending = set() if self._all_visible else self._pending_names()
        for name in self._names:
            if name not in pending and name not in self.appear_frame:
                self.appear_frame[name] = len(self.frames)
        frame = np.empty((len(self._ids), 7))
        frame[:, :3] = data.xpos[self._ids]
        frame[:, 3:] = data.xquat[self._ids]
        self.frames.append(frame)
        self.times.append(float(data.time))
        if self._progress is not None:
            self._progress(min(1.0, data.time / self.core.total_simulation_time))
        if self._cancelled is not None and self._cancelled():
            self.was_cancelled = True
            return True
        return False

    def post_run(self) -> None:
        pass

    def reset(self) -> None:
        self.times.clear()
        self.frames.clear()
        self.appear_frame.clear()
        self.was_cancelled = False


class PalletShaker(BaseCallback):
    """Moves the pallet about after the boxes are packed: `SimulationSettings.shake_moves` moves, each an acceleration
    in a random horizontal direction followed by an equal braking and a pause.

    The simulation stays in the pallet's own frame, where the boxes are judged against their planned places: there a
    pallet accelerating at `a` is every box being pushed with `-a`, which is added to gravity. `offsets` records where
    the pallet is (metres, x and y) at each step, for showing the movement.
    """

    def __init__(self, settings: SimulationSettings, start_s: float) -> None:
        super().__init__()
        self._settings = settings
        self._start = start_s
        angles = np.random.default_rng(settings.shake_seed).uniform(0.0, 2 * np.pi, settings.shake_moves)
        self._directions = np.stack([np.cos(angles), np.sin(angles)], axis=1)
        self._g = 9.81
        self._velocity = np.zeros(2)
        self._position = np.zeros(2)
        self.times: list[float] = []
        self.offsets: list[np.ndarray] = []

    def acceleration(self, time_s: float) -> np.ndarray:
        """The pallet's horizontal acceleration (m/s^2) at a simulated time."""
        settings = self._settings
        t = time_s - self._start
        period = 2 * settings.shake_move_s + SHAKE_PAUSE_S
        move = int(t // period) if t >= 0 else -1
        if move < 0 or move >= settings.shake_moves:
            return np.zeros(2)
        phase = t - move * period
        if phase < settings.shake_move_s:
            return settings.shake_g * self._g * self._directions[move]
        if phase < 2 * settings.shake_move_s:
            return -settings.shake_g * self._g * self._directions[move]
        return np.zeros(2)

    def init_callback(self, core: PETPhysicsCore) -> list[int]:
        self._core = core
        self._g = float(abs(core.model.opt.gravity[2]))
        return self.call_on_every_nth_mj_step(1)

    def call(self) -> bool:
        model, time_s = self.core.model, float(self.core.data.time)
        acceleration = self.acceleration(time_s)
        model.opt.gravity[0] = -acceleration[0]
        model.opt.gravity[1] = -acceleration[1]
        step = self.core.mj_model_timestep
        self._velocity = self._velocity + acceleration * step
        if not acceleration.any() and time_s > self._start:
            self._velocity = np.zeros(2)  # at rest between moves (rounding would let it drift)
        self._position = self._position + self._velocity * step
        self.times.append(time_s)
        self.offsets.append(self._position.copy())
        return False

    def post_run(self) -> None:
        pass

    def reset(self) -> None:
        self._velocity = np.zeros(2)
        self._position = np.zeros(2)
        self.times.clear()
        self.offsets.clear()


def run_simulation(
    order: OrderPlan,
    settings: SimulationSettings,
    progress: Callable[[float], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict:
    """Simulates an order's plan with PET-Physics and returns the recording and the stability verdict.

    Returns:
        A JSON-ready dict: `bodies` (names, in the order of `describe_boxes`), `times` (simulated seconds per frame),
        `poses` (base64 of little-endian float32, frames x bodies x [x, y, z, qw, qx, qy, qz], relative to the
        pallet), `appear_frame` (per body, the first frame it is on the pallet), `base_offset` (with a shake: per frame,
        where the pallet is, [x, y] in metres; otherwise None), and `evaluation` (PET-Physics' pose-delta verdict: whether the
        plan is stable, the thresholds, and per box the final position delta and largest tilt).

    Raises:
        SimulationCancelled: If `cancelled()` returned True during the run.
    """
    configuration, model = build_model(order, settings.check_type)
    names = [t.name for t in configuration.teleports]
    stability_check = settings.stability_check()
    total_time = settings.total_time_s(len(names))
    recorder = FrameRecorder(names, settings.fps, settings.check_type == "static", progress, cancelled)
    quantities = CollectionBodyQuantities()
    callbacks: list[BaseCallback] = [recorder, RecorderCallback(PoseRecorder, quantities)]
    shaker = PalletShaker(settings, settings.packing_time_s(len(names))) if settings.shake_g > 0 else None
    if shaker is not None:
        callbacks.append(shaker)
    core = PETPhysicsCore(
        model,
        stability_check,
        configuration.teleports,
        total_time,
        settings.teleport_interval_s,
        callbacks,
    )
    core.init_for_run(1 / 5)
    core.run()
    if recorder.was_cancelled:
        raise SimulationCancelled()

    deltas = EvaluatorPoseDelta(configuration.teleports).evaluate(quantities)
    is_stable, _ = deltas.are_records_within_threshold(STABILITY_THRESHOLD)
    limits = np.array(
        [STABILITY_THRESHOLD.max_x_delta_m, STABILITY_THRESHOLD.max_y_delta_m, STABILITY_THRESHOLD.max_z_delta_m]
    )
    per_box = {}
    for record in deltas.values():
        delta = np.asarray(record.final_position_delta, dtype=float)
        per_box[record.name] = {
            "delta_mm": (delta * 1000).round(1).tolist(),
            "max_tilt_deg": round(float(record.max_body_tiltedness), 2),
            "within_threshold": bool(
                np.all(np.abs(delta) <= limits) and record.max_body_tiltedness <= STABILITY_THRESHOLD.max_tiltedness_degrees
            ),
        }

    poses = np.stack(recorder.frames) if recorder.frames else np.zeros((0, len(names), 7))
    return {
        "order_id": order.id,
        "settings": asdict(settings),
        "bodies": names,
        "times": [round(t, 4) for t in recorder.times],
        "poses": base64.b64encode(poses.astype("<f4").tobytes()).decode("ascii"),
        "appear_frame": [recorder.appear_frame.get(n, len(recorder.frames)) for n in names],
        "base_offset": (
            None
            if shaker is None or not shaker.times
            else np.stack(
                [np.interp(recorder.times, shaker.times, np.asarray(shaker.offsets)[:, k]) for k in (0, 1)], axis=1
            )
            .round(4)
            .tolist()
        ),
        "mj_steps": core.n_mj_steps,
        "evaluation": {
            "is_stable": bool(is_stable),
            "threshold": {
                "max_delta_mm": (limits * 1000).tolist(),
                "max_tilt_deg": STABILITY_THRESHOLD.max_tiltedness_degrees,
            },
            "boxes": [per_box.get(n) for n in names],
        },
    }
