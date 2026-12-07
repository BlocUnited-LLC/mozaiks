#!/usr/bin/env python3
"""Emit the pytest path list for one CI test shard.

Splits the top-level collection units of ``tests/`` — test files plus
subdirectories (pytest recurses into directories exactly as ``pytest tests/``
does) — into N contiguous slices of the alphabetically sorted unit list, sized
by each unit's measured CI duration.  The partition is exhaustive and disjoint
by construction, so the union of every shard's selection is identical to
running ``pytest tests/``.

Which top-level files count as test files is taken from the repository's
active pytest configuration: the ``python_files`` patterns in
``pyproject.toml`` ``[tool.pytest.ini_options]``, falling back to pytest's
built-in default (``test_*.py`` and ``*_test.py``) when the key is unset.
There is deliberately no second hardcoded pattern list here.  If another
supported pytest config source appears (``pytest.ini``, ``setup.cfg`` with a
``[tool:pytest]`` section, or ``tox.ini`` with a ``[pytest]`` section), this
script fails closed rather than reproducing pytest's config-discovery rules.
``pytest.ini`` takes precedence over ``pyproject.toml``; ``tox.ini`` and
``setup.cfg`` are lower-precedence at the same root but are rejected as
competing configuration sources so selection cannot silently drift later.

Why contiguous slices of a *sorted* list: each shard then executes an unbroken
stretch of the full serial collection order, so every file keeps the relative
inter-file order of the single-job suite and the same immediate predecessors,
back to the start of its slice.  The suite currently holds latent inter-file
ordering hazards (for example, ``sys.modules.pop("factory_app")`` in later
files breaks dotted-path ``monkeypatch.setattr`` in earlier files if their
order inverts) that stay dormant only in that relative order.  This is also
why the CI job does not use pytest-xdist: its dynamic file-to-worker
assignment reorders files nondeterministically and was observed to trip those
hazards.  The earlier round-robin split kept the order too, but gave each file
only every Nth predecessor, and placed units by list position alone: one shard
drew a 59-minute file beside two other slow ones and took two hours while
another finished in 22 minutes.

How the slices are sized: ``test_durations.json`` beside this script holds
each unit's measured CI seconds.  The longest shard is made as short as any
contiguous split allows (never shorter than the slowest single unit); within
that bound, each slice is then sized as close as possible to an equal share of
the remaining time.  A unit missing from the file (a new test file) weighs the
median measured unit, and the count of such units is reported on stderr so a
stale file is visible in the CI log.  Refresh the file from a finished CI run
with ``measure_test_durations.py``.  The split is a pure function of the unit
list and the file, so every shard job computes the same partition.
"""
from __future__ import annotations

import argparse
import bisect
import configparser
import json
import math
import statistics
import sys
import tomllib
import traceback
from fnmatch import fnmatchcase
from pathlib import Path
from typing import NoReturn

IGNORED_DIRS = {"__pycache__"}

DEFAULT_DURATIONS = Path(__file__).with_name("test_durations.json")

# Printed in place of a selection when this script fails; see run().
FAILED_SELECTION = "tests/split_tests.py-failed-see-its-error-above"

# pytest's built-in default for python_files, used only when the active
# configuration does not set the key.
PYTEST_DEFAULT_PYTHON_FILES = ("test_*.py", "*_test.py")


def _fail(message: str) -> NoReturn:
    print(message, file=sys.stderr)
    raise SystemExit(2)


def python_file_patterns(repo_root: Path) -> tuple[str, ...]:
    """Return the active pytest ``python_files`` patterns for repo_root.

    Fails closed on competing config layouts this script does not read.
    ``pytest.ini`` takes precedence over ``pyproject.toml``; ``tox.ini`` and
    ``setup.cfg`` are currently lower-precedence at the same root but are
    rejected conservatively so shard selection cannot silently diverge later.
    """
    if (repo_root / "pytest.ini").exists():
        _fail(
            "pytest.ini found: it takes precedence over pyproject.toml and this "
            "script does not read it. Update scripts/ci/split_tests.py first."
        )
    for candidate, section in (("setup.cfg", "tool:pytest"), ("tox.ini", "pytest")):
        path = repo_root / candidate
        if path.exists():
            parser = configparser.ConfigParser()
            parser.read(path, encoding="utf-8")
            if parser.has_section(section):
                _fail(
                    f"{candidate} has a competing [{section}] pytest section "
                    "that this script does not read. "
                    "Update scripts/ci/split_tests.py first."
                )

    pyproject = repo_root / "pyproject.toml"
    if not pyproject.exists():
        _fail(f"pyproject.toml not found at {pyproject}")

    config = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    ini_options = config.get("tool", {}).get("pytest", {}).get("ini_options", {})
    configured = ini_options.get("python_files")
    if configured is None:
        return PYTEST_DEFAULT_PYTHON_FILES
    if isinstance(configured, str):
        configured = configured.split()
    if not configured or not all(isinstance(p, str) for p in configured):
        _fail(f"unsupported python_files value in pyproject.toml: {configured!r}")
    return tuple(configured)


def collection_units(tests_dir: Path, patterns: tuple[str, ...]) -> list[str]:
    """Top-level collection units of tests_dir, sorted like pytest sorts them."""
    units: list[str] = []
    for entry in tests_dir.iterdir():
        if entry.is_dir() and entry.name not in IGNORED_DIRS:
            units.append(entry.as_posix())
        elif entry.is_file() and any(fnmatchcase(entry.name, p) for p in patterns):
            units.append(entry.as_posix())
    return sorted(units)


def load_durations(path: Path) -> dict[str, float]:
    """Measured CI seconds per collection unit, as measure_test_durations.py writes them."""
    if not path.is_file():
        _fail(f"test durations file not found: {path}")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        _fail(f"test durations file is not valid JSON: {path}: {exc}")
    seconds = document.get("seconds") if isinstance(document, dict) else None
    if not isinstance(seconds, dict) or not all(
        isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0
        for value in seconds.values()
    ):
        _fail(f"test durations file needs a 'seconds' object of finite non-negative numbers: {path}")
    return {str(unit): float(value) for unit, value in seconds.items()}


def unit_weights(units: list[str], durations: dict[str, float]) -> tuple[list[int], list[str]]:
    """Each unit's weight in tenths of a second, and the units with no measurement.

    A unit without a measurement weighs the median measured unit. Whole tenths
    keep the partition arithmetic exact, so every shard job agrees on it.
    """
    measured = [durations[unit] for unit in units if unit in durations]
    fallback = statistics.median(measured) if measured else 1.0
    unmeasured = [unit for unit in units if unit not in durations]
    return [round(10 * durations.get(unit, fallback)) for unit in units], unmeasured


def _slices_needed(weights: list[int], cap: int) -> int:
    """The fewest contiguous slices whose totals all stay within cap."""
    count, total = 1, 0
    for weight in weights:
        if total + weight > cap:
            count, total = count + 1, weight
        else:
            total += weight
    return count


def contiguous_partition(weights: list[int], num_shards: int) -> list[tuple[int, int]]:
    """One non-empty ``[start, end)`` slice of ``weights`` per shard, in order.

    The cap is the smallest bound on a slice's total that any contiguous split
    into ``num_shards`` slices can meet. Slice by slice, the end is the one
    whose total is nearest an equal share of the weight still unassigned,
    among the ends that keep the cap and leave the rest splittable within it;
    ties go to the earlier end.
    """
    count = len(weights)
    if count < num_shards:
        raise ValueError(f"cannot split {count} units into {num_shards} non-empty shards")
    low, high = max(weights), sum(weights)
    while low < high:
        middle = (low + high) // 2
        if _slices_needed(weights, middle) <= num_shards:
            high = middle
        else:
            low = middle + 1
    cap = low

    prefix = [0]
    for weight in weights:
        prefix.append(prefix[-1] + weight)
    # needed[i]: the fewest slices that hold weights[i:] within the cap.
    needed = [0] * (count + 1)
    for start in range(count - 1, -1, -1):
        needed[start] = 1 + needed[bisect.bisect_right(prefix, prefix[start] + cap) - 1]

    slices: list[tuple[int, int]] = []
    start, unassigned = 0, prefix[count]
    for shard in range(num_shards):
        left = num_shards - shard
        if left == 1:
            slices.append((start, count))
            break
        best_end, best_gap = start, -1
        end = start + 1
        # Leave at least one unit for each later slice.
        while end <= count - (left - 1) and prefix[end] - prefix[start] <= cap:
            if needed[end] <= left - 1:
                gap = abs(left * (prefix[end] - prefix[start]) - unassigned)
                if best_gap < 0 or gap < best_gap:
                    best_end, best_gap = end, gap
            end += 1
        if best_gap < 0:
            raise RuntimeError(f"no feasible end for shard {shard} under cap {cap}")
        slices.append((start, best_end))
        unassigned -= prefix[best_end] - prefix[start]
        start = best_end
    return slices


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shard", type=int, required=True, help="0-based shard index")
    parser.add_argument("--num-shards", type=int, required=True)
    parser.add_argument("--tests-dir", default="tests")
    parser.add_argument(
        "--repo-root",
        default=".",
        help="directory holding the active pytest configuration",
    )
    parser.add_argument(
        "--durations",
        default=str(DEFAULT_DURATIONS),
        help="measured seconds per unit, written by measure_test_durations.py",
    )
    args = parser.parse_args()

    if args.num_shards < 1 or not 0 <= args.shard < args.num_shards:
        print(f"--shard must be in [0, {args.num_shards})", file=sys.stderr)
        return 2

    tests_dir = Path(args.tests_dir)
    if not tests_dir.is_dir():
        print(f"tests directory not found: {tests_dir}", file=sys.stderr)
        return 2

    patterns = python_file_patterns(Path(args.repo_root))
    units = collection_units(tests_dir, patterns)
    if len(units) < args.num_shards:
        print(
            f"shard {args.shard}/{args.num_shards} would select no units "
            f"(only {len(units)} units exist)",
            file=sys.stderr,
        )
        return 2

    weights, unmeasured = unit_weights(units, load_durations(Path(args.durations)))
    start, end = contiguous_partition(weights, args.num_shards)[args.shard]
    selected = units[start:end]
    if unmeasured:
        print(
            f"{len(unmeasured)} test unit(s) have no measured duration in {args.durations} "
            "and are weighted at the median; refresh it with scripts/ci/measure_test_durations.py",
            file=sys.stderr,
        )
    print(
        f"shard {args.shard}/{args.num_shards}: {len(selected)} units, "
        f"about {sum(weights[start:end]) / 600:.0f} measured minutes",
        file=sys.stderr,
    )
    print(" ".join(selected))
    return 0


def run() -> int:
    """main(), failing closed through the caller's command substitution.

    ci.yml runs ``pytest $(python scripts/ci/split_tests.py ...)``, where this
    script's exit status is never checked: with no paths printed, pytest
    would fall back to its configured ``testpaths`` and run the whole suite in
    every shard (Codex review of #1220). So on any failure this prints a path
    that cannot exist, and pytest stops with an error naming it.
    """
    try:
        code = main()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
    except Exception:  # noqa: BLE001 - any failure must reach the job as a failure
        traceback.print_exc()
        code = 1
    if code:
        print(FAILED_SELECTION)
    return code


if __name__ == "__main__":
    raise SystemExit(run())
