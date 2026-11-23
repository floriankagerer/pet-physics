"""Starts the PET-Physics web app.

    python -m pet_physics.webapp [[LABEL=]PLAN.json ...] [--plans-dir DIR ...] [--orders ORDERS.json] [--port 8765]

Each PLAN.json is a packing plan in PET-Physics' format or genpack's; genpack plans need the BED-BPP order data
(--orders). --plans-dir adds every plan in a directory and its subdirectories, most recently modified first (files
that are not plans are skipped). With several plans, the page has a plan picker, labelled LABEL, the file name, or the
path inside the directory; its Reload button reads the files again. The page lists the orders, shows the planned
packing of the selected one, and runs and replays its simulation.
"""

from __future__ import annotations

import argparse
import io
import logging
import sys
import threading
import webbrowser
from pathlib import Path

import structlog

from pet_physics.webapp.catalog import PlanSources
from pet_physics.webapp.plans import PlanFormatError, load_orders
from pet_physics.webapp.server import App, PlanSet, serve


class _QuietSimulationThreads(io.TextIOBase):
    """Drops what the simulation worker threads print (PET-Physics reports every teleport on stdout)."""

    def __init__(self, stream: io.TextIOBase) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        if threading.current_thread().name.startswith("simulation"):
            return len(text)
        return self._stream.write(text)

    def flush(self) -> None:
        self._stream.flush()


def _plan_sets(specs: list[str], orders: dict | None) -> list[PlanSet]:
    """Reads `[LABEL=]PATH` plan arguments into plan sets with unique URL ids."""
    return PlanSources(specs, orders=orders).load(strict=True).sets


def _saved_edits(edits_dir: Path | None, plan_sets: list[PlanSet], orders: dict | None) -> list[PlanSet]:
    """The orders edited by hand in an earlier run (see `PlanSources.saved_edits`)."""
    return PlanSources([], orders=orders, edits_dir=edits_dir).saved_edits(plan_sets)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pet_physics.webapp", description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "plans", nargs="*", metavar="[LABEL=]PLAN.json", help="packing plan JSON (PET-Physics or genpack format)"
    )
    parser.add_argument(
        "--plans-dir", type=Path, action="append", default=[], metavar="DIR",
        help="also every plan in this directory and its subdirectories, most recently modified first; repeatable",
    )
    parser.add_argument(
        "--orders", type=Path, action="append", default=[], metavar="ORDERS.json",
        help="BED-BPP orders JSON (needed for genpack plans); repeat it for plans of several order files",
    )
    parser.add_argument(
        "--bin", nargs=3, type=float, default=(1200, 800, 2000), metavar=("L", "W", "H"),
        help="pallet size in mm, drawn as the outline (default: 1200 800 2000)",
    )
    parser.add_argument(
        "--slenderness-checker", type=Path, metavar="CHECK_PLAN",
        help="genpack's check_plan executable: enables colouring by genpack's slenderness rule",
    )
    parser.add_argument(
        "--edits-dir", type=Path, metavar="DIR",
        help="where orders whose boxes were moved by hand in the page are also written, in genpack's plan format",
    )
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="port (default: 8765)")
    parser.add_argument("--workers", type=int, default=2, help="simulations run at the same time (default: 2)")
    parser.add_argument("--open", action="store_true", help="open the page in the default browser")
    parser.add_argument("--verbose", action="store_true", help="log PET-Physics' messages (debug level)")
    args = parser.parse_args(argv)

    # PET-Physics logs every simulation step at debug level; keep the console readable.
    level = logging.DEBUG if args.verbose else logging.WARNING
    logging.basicConfig(level=level, format="%(message)s")
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(level))
    if not args.verbose:
        sys.stdout = _QuietSimulationThreads(sys.stdout)

    if not args.plans and not args.plans_dir:
        parser.error("give plan files, --plans-dir, or both")
    for directory in args.plans_dir:
        if not directory.is_dir():
            print(f"error: '{directory}' (--plans-dir) is not a directory", file=sys.stderr)
            return 2
    try:
        sources = PlanSources(args.plans, args.plans_dir, load_orders(args.orders), args.edits_dir)
        loaded = sources.load(strict=True)
    except (OSError, PlanFormatError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    plan_sets = loaded.sets
    if not plan_sets:
        print("error: no packing plans found", file=sys.stderr)
        return 2
    for line in loaded.skipped:
        print(f"skipped {line}")
    plan_sets += sources.saved_edits(plan_sets)

    if args.slenderness_checker is not None and not args.slenderness_checker.is_file():
        print(f"error: '{args.slenderness_checker}' (--slenderness-checker) is not a file", file=sys.stderr)
        return 2
    app = App(
        plan_sets, tuple(args.bin), workers=args.workers, slenderness_checker=args.slenderness_checker,
        edits_dir=args.edits_dir, sources=sources,
    )
    server = serve(app, args.host, args.port)
    url = f"http://{args.host}:{server.server_address[1]}/"
    for plan_set in plan_sets:
        print(f"plan '{plan_set.label}': {len(plan_set.orders)} orders from {plan_set.path}")
    print(f"serving on {url} (Ctrl-C to stop)", flush=True)
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
