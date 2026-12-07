#!/usr/bin/env python3
"""Measure each test collection unit's CI duration, for split_tests.py.

Reads the ``pytest -v`` output of every test shard in one CI run and writes
the durations file that split_tests.py sizes its shards by::

    gh run view <run-id> --log > ci.log
    python scripts/ci/measure_test_durations.py ci.log --run-id <run-id> \\
        > scripts/ci/test_durations.json

Use a run whose test shards all passed: a failing shard's times are not
representative.

``gh run view --log`` prefixes each line with the job name, a tab, the step
name, a tab and a timestamp.  Only jobs whose name starts with ``--job-prefix``
(default ``test-shard``) are read, so a job that reruns a few tests, such as
the Docker isolation proof, is not counted twice.  A test's time is the gap
between its result line and the previous result line in the same job, so
setup and teardown are counted with the test that follows them; the first
result is measured from the job's ``collected N items`` line, and the time
from the last result to the next line of output (the final teardown, which
also holds any session-wide teardown) is counted with the last result.  Each test's
time is added to its top-level collection unit, ``tests/<file>`` or
``tests/<directory>``: the units split_tests.py splits.  Run it from a
checkout of the run's commit: every unit of that checkout's ``tests/`` that
reported no result (a helper directory, a skipped module) is recorded as zero,
so split_tests.py reports only units added since the measurement.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

from split_tests import collection_units, python_file_patterns

_STAMP = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?Z(?: (.*))?$")
_RESULT = re.compile(r"^(tests/[^:\s]+)::.*? (?:PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)(?: |$)")
_COLLECTED = re.compile(r"^collected \d+ items?")


def _timestamp(seconds: str, fraction: str | None) -> datetime:
    return datetime.fromisoformat(f"{seconds}.{(fraction or '0')[:6]:0<6}")


def collection_unit(test_path: str) -> str:
    """``tests/<file>`` for a top-level file, ``tests/<directory>`` for anything deeper."""
    return "/".join(test_path.split("/")[:2])


def measure(lines: list[str], job_prefix: str) -> dict[str, float]:
    """Seconds per collection unit across every matching job in the log."""
    previous: dict[str, datetime] = {}
    last_unit: dict[str, str] = {}
    # The gap from a job's latest result to the next line after it. Only the
    # final result's gap is kept: it is that unit's teardown (Codex review of
    # #1220), which no later result would otherwise count.
    tail: dict[str, tuple[str, float]] = {}
    seconds: dict[str, float] = {}
    for line in lines:
        fields = line.split("\t", 2)
        if len(fields) != 3 or not fields[0].startswith(job_prefix):
            continue
        job, stamped = fields[0], fields[2]
        match = _STAMP.match(stamped)
        if match is None:
            continue
        moment = _timestamp(match.group(1), match.group(2))
        message = match.group(3) or ""
        if _COLLECTED.match(message):
            previous[job] = moment
            continue
        result = _RESULT.match(message)
        if result is None:
            if job in last_unit and job not in tail:
                tail[job] = (last_unit[job], max(0.0, (moment - previous[job]).total_seconds()))
            continue
        tail.pop(job, None)
        unit = collection_unit(result.group(1))
        start = previous.get(job, moment)
        seconds[unit] = seconds.get(unit, 0.0) + max(0.0, (moment - start).total_seconds())
        previous[job] = moment
        last_unit[job] = unit
    for unit, gap in tail.values():
        seconds[unit] += gap
    return seconds


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("log", help="output of `gh run view <run-id> --log`")
    parser.add_argument("--run-id", required=True, help="the CI run the log came from")
    parser.add_argument("--job-prefix", default="test-shard")
    parser.add_argument("--tests-dir", default="tests")
    parser.add_argument("--repo-root", default=".", help="directory holding the active pytest configuration")
    args = parser.parse_args()

    lines = Path(args.log).read_text(encoding="utf-8", errors="replace").splitlines()
    seconds = measure(lines, args.job_prefix)
    if not seconds:
        print(f"no test results found in jobs named {args.job_prefix}*", file=sys.stderr)
        return 2
    for unit in collection_units(Path(args.tests_dir), python_file_patterns(Path(args.repo_root))):
        seconds.setdefault(unit, 0.0)
    document = {
        "measured_from": {"run_id": str(args.run_id), "job_prefix": args.job_prefix},
        "seconds": {unit: round(value, 1) for unit, value in sorted(seconds.items())},
    }
    print(json.dumps(document, indent=1))
    total = sum(seconds.values())
    print(f"{len(seconds)} units, {total / 60:.1f} measured minutes", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
