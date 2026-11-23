"""Which plan files the web app shows, and reading them again on request.

Plans come from two places: files named on the command line (`[LABEL=]PATH`) and every `.json` file in the plan
directories (`--plans-dir`), their subdirectories included. Directory files are labelled by their path inside the
directory; a file that is also named on the command line is shown once, with its given label. The plans found in
the directories come first, most recently modified first; the named files that lie outside every directory follow,
in the order given.

Reading again (`PlanSources.load` with the sets loaded before) parses only files that are new or whose modification
time changed; the others keep their loaded plans, so their URL ids, boxes and simulations stay as they were.

A genpack run still in progress shows up too: the side file it writes each finished order to (`PLAN.json.partial.jsonl`,
see plans.PARTIAL_SUFFIX) is listed as "PLAN (in progress)" while it is newer than `PLAN.json` (or there is none yet),
with the orders finished so far. genpack removes the file when it is done, and `PLAN.json` takes its place.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from pet_physics.webapp.plans import PARTIAL_SUFFIX, PlanFormatError, load_plans
from pet_physics.webapp.server import EDIT_PREFIX, PlanSet

IN_PROGRESS = " (in progress)"
"""What the label of a genpack run in progress ends with."""


@dataclass
class Loaded:
    """What one reading of the sources gave.

    Attributes:
        sets: The plan sets, in the order the page lists them.
        skipped: One line per file that was not loaded ("path: reason"): not a packing plan, a plan of orders the order
            data does not have, unreadable, or empty. A file that was loaded before and cannot be read now keeps its
            earlier version and is listed here too.
    """

    sets: list[PlanSet]
    skipped: list[str] = field(default_factory=list)


@dataclass
class _Entry:
    label: str
    path: Path
    named: int | None  # position on the command line, None for a file found in a directory only
    in_dir: bool


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", text).strip("-") or "plan"


@dataclass
class PlanSources:
    """Where the plans come from.

    Attributes:
        specs: The plan arguments, `[LABEL=]PATH` each.
        dirs: The plan directories.
        orders: The BED-BPP order data (needed for genpack plans), or None.
        edits_dir: The directory hand edits are written to; never read as plans (its files come back as the edited
            plans of their source plans, see `saved_edits`).
    """

    specs: list[str]
    dirs: list[Path] = field(default_factory=list)
    orders: dict | None = None
    edits_dir: Path | None = None

    def _entries(self) -> list[_Entry]:
        entries: list[_Entry] = []
        named_paths: set[Path] = set()
        for i, spec in enumerate(self.specs):
            label, sep, path = spec.partition("=")
            if not sep or not Path(path).suffix:  # no label given (or "=" is part of the path)
                label, path = Path(spec).stem, spec
            entries.append(_Entry(label, Path(path), i, False))
            named_paths.add(Path(path).resolve())
        skip = self.edits_dir.resolve() if self.edits_dir is not None else None
        for directory in self.dirs:
            root = directory.resolve()
            for path in sorted(root.rglob("*.json")):
                relative = path.relative_to(root)
                if any(part.startswith(".") for part in relative.parts):
                    continue
                if skip is not None and (path == skip or skip in path.parents):
                    continue
                if path in named_paths:
                    for entry in entries:
                        if entry.named is not None and entry.path.resolve() == path:
                            entry.in_dir = True
                    continue
                named_paths.add(path)  # a file under two of the directories is shown once
                entries.append(_Entry(relative.with_suffix("").as_posix(), path, None, True))
            # Runs in progress: a side file newer than its plan (a run writing over an earlier plan), or with none yet.
            for path in sorted(root.rglob(f"*.json{PARTIAL_SUFFIX}")):
                relative = path.relative_to(root)
                if any(part.startswith(".") for part in relative.parts) or path in named_paths:
                    continue
                if skip is not None and (path == skip or skip in path.parents):
                    continue
                final = path.with_name(path.name[: -len(PARTIAL_SUFFIX)])
                try:
                    if final.exists() and final.stat().st_mtime >= path.stat().st_mtime:
                        continue  # left behind by a finished run (--keep-partial)
                except OSError:
                    continue
                named_paths.add(path)
                label = final.relative_to(root).with_suffix("").as_posix() + IN_PROGRESS
                entries.append(_Entry(label, path, None, True))
        return entries

    def load(self, known: dict[str, PlanSet] | None = None, strict: bool = False) -> Loaded:
        """Reads the plans.

        Args:
            known: The plan sets loaded before, by id: an unchanged file keeps its set.
            strict: Raise on a named file that cannot be read or holds no orders (as at start-up), instead of
                listing it as skipped. Directory files are always skipped quietly.

        Raises:
            OSError, PlanFormatError, ValueError: With `strict`, for a named file.
        """
        known = known or {}
        loaded = Loaded([])
        used: set[str] = set()
        placed: list[tuple[_Entry, PlanSet]] = []
        for entry in self._entries():
            slug = _slug(entry.label)
            unique, n = slug, 2
            while unique in used:
                unique, n = f"{slug}-{n}", n + 1
            used.add(unique)
            before = known.get(unique)
            try:
                mtime = entry.path.stat().st_mtime
                if before is not None and before.path == str(entry.path) and before.mtime == mtime:
                    plan_set = before
                else:
                    orders = load_plans(entry.path, orders=self.orders)
                    if not orders and str(entry.path).endswith(PARTIAL_SUFFIX):
                        continue  # a run that has not finished an order yet
                    if not orders:
                        raise PlanFormatError(f"'{entry.path}' contains no orders")
                    plan_set = PlanSet(unique, entry.label, str(entry.path), orders, mtime)
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                if strict and entry.named is not None:
                    raise
                reason = str(error)
                loaded.skipped.append(reason if str(entry.path) in reason else f"{entry.path}: {reason}")
                if before is None or before.path != str(entry.path):
                    continue
                plan_set = before  # keep what was read before (the file may be being written)
            placed.append((entry, plan_set))
        in_dirs = [p for p in placed if p[0].in_dir]
        in_dirs.sort(key=lambda p: -(p[1].mtime or 0.0))  # stable: equal times keep the command-line order
        outside = [p for p in placed if not p[0].in_dir]
        loaded.sets = [plan_set for _, plan_set in in_dirs + outside]
        return loaded

    def saved_edits(self, plan_sets: list[PlanSet]) -> list[PlanSet]:
        """The orders edited by hand in an earlier run of the web app (the files the `edit` request wrote to the
        edits directory), for the plans in `plan_sets`: one plan set per edited plan, so that edits outlast a
        restart."""
        edits_dir = self.edits_dir
        if edits_dir is None or not edits_dir.is_dir():
            return []
        by_id = {p.id: p for p in plan_sets}
        restored: dict[str, PlanSet] = {}
        for path in sorted(edits_dir.glob(f"{EDIT_PREFIX}*__*.json")):
            edit_id = path.name.rsplit("__", 1)[0]
            base = edit_id[len(EDIT_PREFIX):]
            if base not in by_id:
                continue
            try:
                edited = load_plans(path, orders=self.orders)
            except (OSError, PlanFormatError, ValueError, KeyError):
                continue
            for plan in edited.values():
                plan.metadata["edited_by_hand"] = True
            if edit_id not in restored:
                restored[edit_id] = PlanSet(edit_id, f"edited by hand: {by_id[base].label}", str(path), {})
            restored[edit_id].orders.update(edited)
        return list(restored.values())
