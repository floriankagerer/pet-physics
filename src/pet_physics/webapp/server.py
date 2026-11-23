"""HTTP server of the web app: the static page plus a small JSON API. Several plan files can be loaded side by side
(e.g., the plans of two solver settings for the same orders); each is a "plan" with a short id.

    GET  /api/plans                                  the loaded plans: id, label, file, its modification time, number
                                                     of (incomplete) orders; and whether they can be read again
    POST /api/reload                                 read the plan files again (see catalog.PlanSources): new files in
                                                     the plan directories, files that changed; returns the plans as
                                                     /api/plans does and the ids added, changed and removed, and the
                                                     files skipped
    GET  /api/plans/<plan>/orders                    summaries of the plan's orders
    GET  /api/plans/<plan>/orders/<id>               the order's planned boxes (item data, placement, size, colour) and
                                                     each box's verdict under genpack's slenderness rule
    POST /api/plans/<plan>/orders/<id>/simulate      start (or reuse) a simulation; body: SimulationSettings fields
    POST /api/plans/<plan>/orders/<id>/edit          store the order with its boxes moved by hand as a plan of its own;
                                                     body: {"placements": [{"sequence": item number,
                                                     "flb_mm": [x, y, z], "orientation": 0|1}]}; items of the order
                                                     that are not named are set aside; nothing is checked: boxes
                                                     may overlap, hang in the air or stand beside the pallet
    GET  /api/jobs/<job>                             status and progress of a simulation
    GET  /api/jobs/<job>/result                      the recording and the stability verdict (see `run_simulation`)
    POST /api/jobs/<job>/cancel                      stop a queued or running simulation

Simulations run in a thread pool; finished ones are kept, so asking again for the same plan, order and settings returns
the recording at once.
"""

from __future__ import annotations

import json
import mimetypes
import re
import threading
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import structlog

from pet_physics.data_model.packing.action import Action
from pet_physics.data_model.packing.orientation import Orientation
from pet_physics.data_model.packing.packing_plan import PackingPlan
from pet_physics.data_model.packing.position_3d import Position3D
from pet_physics.webapp.plans import PARTIAL_SUFFIX, OrderPlan
from pet_physics.webapp.slenderness import SlendernessError, check_slenderness
from pet_physics.webapp.simulation import SimulationCancelled, SimulationSettings, describe_boxes, run_simulation

logger = structlog.get_logger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
EDIT_PREFIX = "edit-"  # id prefix of the plan that holds the orders edited by hand from another plan


class EditError(ValueError):
    """Raised when the placements of boxes moved by hand cannot be read (not when they make a poor packing)."""


@dataclass
class PlanSet:
    """One loaded plan file.

    Attributes:
        id: The short id used in URLs.
        label: The name shown in the page.
        path: The file it was read from.
        orders: Its plans by order id.
        mtime: The file's modification time when it was read (seconds since the epoch), None for plans not read from a
            file as they are (hand edits).
    """

    id: str
    label: str
    path: str
    orders: dict[str, OrderPlan]
    mtime: float | None = None


@dataclass
class Job:
    """One simulation request."""

    id: str
    plan_id: str
    order_id: str
    settings: SimulationSettings
    status: str = "queued"  # queued | running | done | failed | cancelled
    progress: float = 0.0
    error: str | None = None
    result: dict | None = None
    cancel: threading.Event = field(default_factory=threading.Event)

    def summary(self) -> dict:
        return {
            "id": self.id,
            "plan_id": self.plan_id,
            "order_id": self.order_id,
            "status": self.status,
            "progress": round(self.progress, 4),
            "error": self.error,
        }


class App:
    """The state behind the HTTP handler: the plans, the box descriptions, and the simulation jobs."""

    def __init__(
        self,
        plan_sets: list[PlanSet],
        bin_size_mm: tuple[float, float, float],
        workers: int = 2,
        slenderness_checker: Path | None = None,
        edits_dir: Path | None = None,
        sources=None,
    ):
        """`sources`: where the plans came from (a catalog.PlanSources), for `reload`; None: they cannot be read
        again."""
        if len({p.id for p in plan_sets}) != len(plan_sets):
            raise ValueError("plan ids must be unique")
        self.plan_sets = {p.id: p for p in plan_sets}
        self.sources = sources
        self._reloading = threading.Lock()
        self.bin_size_mm = bin_size_mm
        self._pool = ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="simulation")
        self._lock = threading.Lock()
        self._jobs: dict[str, Job] = {}
        self._by_key: dict[tuple[str, str, SimulationSettings], str] = {}
        self._boxes: dict[tuple[str, str], list[dict]] = {}
        self.slenderness_checker = slenderness_checker
        self._slenderness: dict[tuple[str, str], dict] = {}
        self.edits_dir = edits_dir

    def has_order(self, plan_id: str, order_id: str) -> bool:
        return plan_id in self.plan_sets and order_id in self.plan_sets[plan_id].orders

    def order_plan(self, plan_id: str, order_id: str) -> OrderPlan:
        return self.plan_sets[plan_id].orders[order_id]

    def plan_summaries(self) -> list[dict]:
        return [
            {
                "id": p.id,
                "label": p.label,
                "path": p.path,
                "modified": p.mtime,
                "n_orders": len(p.orders),
                "n_incomplete": sum(1 for o in p.orders.values() if o.unpacked),
                "in_progress": p.path.endswith(PARTIAL_SUFFIX),
            }
            for p in self.plan_sets.values()
        ]

    def reload(self) -> dict:
        """Reads the plan files again: files new in the plan directories are added, files that changed are read
        anew, files that are gone are dropped. Hand edits made in this run stay, as long as their source plan is still
        there; edits saved in the edits directory come back for plans that are new.

        Returns:
            `{"added": [ids], "changed": [ids], "removed": [ids], "skipped": ["path: reason", ...]}`.

        Raises:
            ValueError: If the app was not given its sources.
        """
        if self.sources is None:
            raise ValueError("this server was not told where its plans come from, so it cannot read them again")
        with self._reloading:
            known = dict(self.plan_sets)
            loaded = self.sources.load(known)
            fresh = {p.id: p for p in loaded.sets}
            edits = {
                pid: p for pid, p in known.items() if pid.startswith(EDIT_PREFIX) and pid[len(EDIT_PREFIX):] in fresh
            }
            for restored in self.sources.saved_edits(loaded.sets):
                edits.setdefault(restored.id, restored)
            plan_sets = {**fresh, **edits}
            added = [pid for pid in plan_sets if pid not in known]
            changed = [pid for pid in plan_sets if pid in known and known[pid] is not plan_sets[pid]]
            removed = [pid for pid in known if pid not in plan_sets]
            with self._lock:
                self.plan_sets = plan_sets
                # What was worked out for a plan that changed or went no longer holds.
                stale = set(changed) | set(removed)
                for cache in (self._boxes, self._slenderness, self._by_key):
                    for key in [k for k in cache if k[0] in stale]:
                        del cache[key]
        return {"added": added, "changed": changed, "removed": removed, "skipped": loaded.skipped}

    def order_summaries(self, plan_id: str) -> list[dict]:
        out = []
        for plan in self.plan_sets[plan_id].orders.values():
            n_packed = len(plan.packing_plan.actions)
            out.append(
                {
                    "id": plan.id,
                    "n_items": plan.n_items,
                    "n_packed": n_packed,
                    "n_unpacked": len(plan.unpacked),
                    "volume_share": (plan.packed_volume_mm3 + plan.unpacked_volume_mm3) / self._bin_volume(),
                    "packed_volume_share": plan.packed_volume_mm3 / self._bin_volume(),
                    "top_mm": plan.top_mm,
                }
            )
        return out

    def _bin_volume(self) -> float:
        length, width, height = self.bin_size_mm
        return length * width * height

    def order_detail(self, plan_id: str, order_id: str) -> dict:
        plan = self.order_plan(plan_id, order_id)
        with self._lock:
            boxes = self._boxes.get((plan_id, order_id))
        if boxes is None:
            boxes = describe_boxes(plan) if plan.packing_plan.actions else []
            with self._lock:
                self._boxes[(plan_id, order_id)] = boxes
        return {
            "id": plan.id,
            "plan_id": plan_id,
            "bin_size_mm": list(self.bin_size_mm),
            "n_items": plan.n_items,
            "boxes": boxes,
            "unpacked": plan.unpacked,
            "slenderness": self._slenderness_of(plan_id, order_id),
            "metadata": {k: v for k, v in plan.metadata.items() if isinstance(v, (int, float, str, bool))},
        }

    def _slenderness_of(self, plan_id: str, order_id: str) -> dict:
        """The verdict of genpack's slenderness rule on each box (see `check_slenderness`), worked out on first use.

        Without a checker, or if it fails, `{"error": reason}`.
        """
        if self.slenderness_checker is None:
            return {"error": "Start the web app with --slenderness-checker (genpack's check_plan) to colour by it."}
        with self._lock:
            known = self._slenderness.get((plan_id, order_id))
        if known is None:
            try:
                known = check_slenderness(self.slenderness_checker, self.order_plan(plan_id, order_id))
            except SlendernessError as error:
                return {"error": str(error)}
            with self._lock:
                self._slenderness[(plan_id, order_id)] = known
        return known

    def edit(self, plan_id: str, order_id: str, placements: list[dict]) -> dict:
        """Stores an order with its boxes moved by hand as a plan of its own, which is then shown, coloured and
        simulated like any other.

        Args:
            plan_id: The plan the boxes were moved in (an edited plan can be edited further).
            order_id: The order.
            placements: The boxes on the pallet, `{"sequence": item number, "flb_mm": [x, y, z], "orientation": 0 | 1}`
                each. Any item of the order may be named, whether the plan packed it or left it out; the items not
                named are set aside (left out of the edited plan).

        Returns:
            `{"plan_id": id of the edited plan, "order_id": ..., "saved": path of the genpack-format file or None}`.

        The placements are taken as they are: boxes may overlap, hang in the air or stand beside the pallet. What
        such a packing does is for the simulation to show.

        Raises:
            EditError: If a placement is malformed or names an item the order does not have, or one twice.
        """
        source = self.order_plan(plan_id, order_id)
        if not isinstance(placements, list):
            raise EditError("expected a list of placements")
        # Every item of the order by its number: the packed ones as they are, the others from their order records.
        packed = {action.item.sequence: action for action in source.packing_plan.actions}
        left_out = {int(record["sequence"]): record for record in source.unpacked}
        moved: list[Action] = []
        placed: set[int] = set()
        for placement in placements:
            try:
                sequence = int(placement["sequence"])
                x, y, z = (float(v) for v in placement["flb_mm"])
                orientation = Orientation(int(placement["orientation"]))
            except (KeyError, TypeError, ValueError) as error:
                raise EditError(f"malformed placement: {error}") from error
            if orientation not in (Orientation.LWH, Orientation.WLH):
                raise EditError("boxes stay upright: orientation must be 0 or 1")
            if sequence in placed:
                raise EditError(f"item #{sequence} is placed twice")
            if sequence in packed:
                item = packed[sequence].item
            elif sequence in left_out:
                record = {k: v for k, v in left_out[sequence].items() if k != "key"}
                item = Action.from_dict({"item": record, "orientation": 0, "flb_coordinates": [0, 0, 0]}).item
            else:
                raise EditError(f"the order has no item #{sequence}")
            placed.add(sequence)
            moved.append(Action(item=item, orientation=orientation, flb_coordinates=Position3D(x, y, z)))
        # What is not on the pallet is set aside: the items left out before, and the packed ones taken off now.
        unpacked = [record for sequence, record in left_out.items() if sequence not in placed]
        for sequence, action in packed.items():
            if sequence not in placed:
                item = action.item
                unpacked.append(
                    {
                        "article": item.article, "id": item.id, "product_group": item.product_group,
                        "length/mm": item.length_mm, "width/mm": item.width_mm, "height/mm": item.height_mm,
                        "weight/kg": item.weight_kg, "sequence": item.sequence, "key": str(item.sequence),
                    }  # fmt: skip
                )
        unpacked.sort(key=lambda record: int(record["sequence"]))
        # Bottom-up, so that each box is teleported after the boxes it rests on (as for genpack plans).
        moved.sort(key=lambda a: (a.flb_coordinates.z, a.flb_coordinates.y, a.flb_coordinates.x))
        edited = OrderPlan(
            id=order_id,
            packing_plan=PackingPlan(id=order_id, actions=moved),
            n_items=source.n_items,
            unpacked=unpacked,
            metadata=dict(source.metadata, edited_by_hand=True),
        )
        base = plan_id[len(EDIT_PREFIX):] if plan_id.startswith(EDIT_PREFIX) else plan_id
        edit_id = EDIT_PREFIX + base
        saved = self._save_edit(edit_id, edited)
        with self._lock:
            if edit_id not in self.plan_sets:
                label = self.plan_sets[base].label if base in self.plan_sets else base
                self.plan_sets[edit_id] = PlanSet(edit_id, f"edited by hand: {label}", saved or "", {})
            self.plan_sets[edit_id].orders[order_id] = edited
            # Whatever was worked out for the previous version of this order no longer holds.
            self._boxes.pop((edit_id, order_id), None)
            self._slenderness.pop((edit_id, order_id), None)
            for key in [k for k in self._by_key if k[0] == edit_id and k[1] == order_id]:
                del self._by_key[key]
        return {"plan_id": edit_id, "order_id": order_id, "saved": saved}

    def _save_edit(self, edit_id: str, order: OrderPlan) -> str | None:
        """Writes an edited order in genpack's plan format (items by their number in the order) to the edits
        directory, if there is one; the path, or None."""
        if self.edits_dir is None:
            return None
        placements = []
        for action in order.packing_plan.actions:
            orientation = Orientation(action.orientation)
            size_x, size_y, size_z = orientation.get_item_size(action.item)
            placements.append(
                {
                    "item_id": action.item.sequence,
                    "x": action.flb_coordinates.x,
                    "y": action.flb_coordinates.y,
                    "z": action.flb_coordinates.z,
                    "length": size_x,
                    "width": size_y,
                    "height": size_z,
                    "rotation": 90 if orientation is Orientation.WLH else 0,
                }
            )
        unpacked = [int(item["key"]) for item in order.unpacked if str(item.get("key", "")).isdigit()]
        self.edits_dir.mkdir(parents=True, exist_ok=True)
        path = self.edits_dir / f"{edit_id}__{order.id}.json"
        path.write_text(json.dumps({order.id: {"packing_plan": placements, "unpacked": unpacked}}, indent=1))
        return str(path)

    def simulate(self, plan_id: str, order_id: str, settings: SimulationSettings) -> Job:
        key = (plan_id, order_id, settings)
        with self._lock:
            known = self._by_key.get(key)
            if known is not None and self._jobs[known].status in ("queued", "running", "done"):
                return self._jobs[known]
            job = Job(id=uuid.uuid4().hex[:12], plan_id=plan_id, order_id=order_id, settings=settings)
            self._jobs[job.id] = job
            self._by_key[key] = job.id
        self._pool.submit(self._run, job)
        return job

    def _run(self, job: Job) -> None:
        if job.cancel.is_set():
            job.status = "cancelled"
            return
        job.status = "running"
        try:

            def progress(value: float) -> None:
                job.progress = value

            order = self.order_plan(job.plan_id, job.order_id)
            job.result = run_simulation(order, job.settings, progress, job.cancel.is_set)
            job.result["plan_id"] = job.plan_id
            job.progress = 1.0
            job.status = "done"
        except SimulationCancelled:
            job.status = "cancelled"
        except Exception as error:  # reported to the browser
            logger.error("simulation failed", plan=job.plan_id, order=job.order_id, error=str(error))
            traceback.print_exc()
            job.error = f"{type(error).__name__}: {error}"
            job.status = "failed"

    def job(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def shutdown(self) -> None:
        with self._lock:
            for job in self._jobs.values():
                job.cancel.set()
        self._pool.shutdown(wait=False, cancel_futures=True)


ROUTES = [
    ("GET", re.compile(r"^/api/plans$"), "plans"),
    ("POST", re.compile(r"^/api/reload$"), "reload"),
    ("GET", re.compile(r"^/api/plans/(?P<plan>[^/]+)/orders$"), "orders"),
    ("GET", re.compile(r"^/api/plans/(?P<plan>[^/]+)/orders/(?P<order>[^/]+)$"), "order"),
    ("POST", re.compile(r"^/api/plans/(?P<plan>[^/]+)/orders/(?P<order>[^/]+)/simulate$"), "simulate"),
    ("POST", re.compile(r"^/api/plans/(?P<plan>[^/]+)/orders/(?P<order>[^/]+)/edit$"), "edit"),
    ("GET", re.compile(r"^/api/jobs/(?P<job>[0-9a-f]+)$"), "job"),
    ("GET", re.compile(r"^/api/jobs/(?P<job>[0-9a-f]+)/result$"), "result"),
    ("POST", re.compile(r"^/api/jobs/(?P<job>[0-9a-f]+)/cancel$"), "cancel"),
]


def make_handler(app: App) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "PETPhysicsWeb/0.1"

        def log_message(self, format: str, *args) -> None:  # noqa: A002 - signature of the base class
            if not self.path.startswith("/api/jobs/") or "result" in self.path:
                super().log_message(format, *args)

        def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, payload: object, status: HTTPStatus = HTTPStatus.OK) -> None:
            self._send(status, json.dumps(payload).encode(), "application/json")

        def _error(self, status: HTTPStatus, message: str) -> None:
            self._json({"error": message}, status)

        def _dispatch(self, method: str) -> None:
            path = self.path.split("?", 1)[0]
            if method == "GET" and not path.startswith("/api/"):
                self._static(path)
                return
            for route_method, pattern, name in ROUTES:
                match = pattern.match(path)
                if match and route_method == method:
                    try:
                        getattr(self, f"_api_{name}")(**match.groupdict())
                    except ValueError as error:
                        self._error(HTTPStatus.BAD_REQUEST, str(error))
                    return
            self._error(HTTPStatus.NOT_FOUND, f"no route for {method} {path}")

        def do_GET(self) -> None:  # noqa: N802 - name of the base class
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def _static(self, path: str) -> None:
            relative = "index.html" if path in ("/", "") else path.lstrip("/")
            target = (STATIC_DIR / relative).resolve()
            if STATIC_DIR.resolve() not in target.parents or not target.is_file():
                self._error(HTTPStatus.NOT_FOUND, f"no file {path}")
                return
            content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            self._send(HTTPStatus.OK, target.read_bytes(), content_type)

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length == 0:
                return {}
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("the request body must be a JSON object")
            return payload

        def _plan_or_404(self, plan: str) -> bool:
            if plan not in app.plan_sets:
                self._error(HTTPStatus.NOT_FOUND, f"no plan '{plan}'")
                return False
            return True

        def _order_or_404(self, plan: str, order: str) -> bool:
            if not self._plan_or_404(plan):
                return False
            if not app.has_order(plan, order):
                self._error(HTTPStatus.NOT_FOUND, f"no order '{order}' in plan '{plan}'")
                return False
            return True

        def _api_plans(self) -> None:
            self._json(
                {"bin_size_mm": list(app.bin_size_mm), "plans": app.plan_summaries(), "reloadable": app.sources is not None}
            )

        def _api_reload(self) -> None:
            changes = app.reload()
            self._json({"bin_size_mm": list(app.bin_size_mm), "plans": app.plan_summaries(), **changes})

        def _api_orders(self, plan: str) -> None:
            if self._plan_or_404(plan):
                self._json({"bin_size_mm": list(app.bin_size_mm), "orders": app.order_summaries(plan)})

        def _api_order(self, plan: str, order: str) -> None:
            if self._order_or_404(plan, order):
                self._json(app.order_detail(plan, order))

        def _api_simulate(self, plan: str, order: str) -> None:
            if not self._order_or_404(plan, order):
                return
            if not app.order_plan(plan, order).packing_plan.actions:
                raise ValueError("this order's plan places no boxes")
            job = app.simulate(plan, order, SimulationSettings.from_request(self._body()))
            self._json(job.summary(), HTTPStatus.ACCEPTED)

        def _api_edit(self, plan: str, order: str) -> None:
            if self._order_or_404(plan, order):
                self._json(app.edit(plan, order, self._body().get("placements")))

        def _api_job(self, job: str) -> None:
            found = app.job(job)
            if found is None:
                self._error(HTTPStatus.NOT_FOUND, f"no job '{job}'")
            else:
                self._json(found.summary())

        def _api_result(self, job: str) -> None:
            found = app.job(job)
            if found is None:
                self._error(HTTPStatus.NOT_FOUND, f"no job '{job}'")
            elif found.status != "done":
                self._error(HTTPStatus.CONFLICT, f"job '{job}' is {found.status}")
            else:
                self._json(found.result)

        def _api_cancel(self, job: str) -> None:
            found = app.job(job)
            if found is None:
                self._error(HTTPStatus.NOT_FOUND, f"no job '{job}'")
                return
            found.cancel.set()
            if found.status == "queued":
                found.status = "cancelled"
            self._json(found.summary())

    return Handler


def serve(app: App, host: str, port: int) -> ThreadingHTTPServer:
    """Creates the HTTP server (not yet serving)."""
    server = ThreadingHTTPServer((host, port), make_handler(app))
    server.daemon_threads = True
    return server
