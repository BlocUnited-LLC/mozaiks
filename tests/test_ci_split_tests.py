"""CI test shards: contiguous slices of the sorted suite, sized by measured time.

The round-robin split placed units by list position alone. On main at
8949b58f9 it put a 59-minute file, a 27-minute file and a 16-minute file in
one shard, which took 2h04m while another finished in 22 minutes; every pull
request waited on that shard.
"""
from __future__ import annotations

import importlib.util
import itertools
import json
import random
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / "scripts" / "ci"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, CI / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


split = _load("split_tests")
measure = _load("measure_test_durations")


def _round_robin(weights, shards):
    return [sum(w for i, w in enumerate(weights) if i % shards == s) for s in range(shards)]


def _totals(weights, slices):
    return [sum(weights[start:end]) for start, end in slices]


def _assert_contiguous_cover(slices, count, shards):
    assert len(slices) == shards
    assert slices[0][0] == 0 and slices[-1][1] == count
    for (_, end), (start, _) in itertools.pairwise(slices):
        assert end == start
    assert all(end > start for start, end in slices)


def _best_possible_max(weights, shards):
    count = len(weights)
    best = None
    for cuts in itertools.combinations(range(1, count), shards - 1):
        bounds = (0, *cuts, count)
        worst = max(sum(weights[a:b]) for a, b in itertools.pairwise(bounds))
        best = worst if best is None else min(best, worst)
    return best


def test_slow_units_that_round_robin_put_together_land_in_different_shards():
    # 24 quick units with the three slow ones eight positions apart, as on
    # main at 8949b58f9: round-robin gives all three to one shard.
    weights = [10] * 24
    weights[2], weights[10], weights[18] = 35_460, 16_500, 9_480
    assert max(_round_robin(weights, 8)) >= 35_460 + 16_500 + 9_480

    slices = split.contiguous_partition(weights, 8)

    _assert_contiguous_cover(slices, len(weights), 8)
    slow_shards = {index for index, (start, end) in enumerate(slices) for i in (2, 10, 18) if start <= i < end}
    assert len(slow_shards) == 3
    # The slowest unit alone sets the floor, and no shard exceeds it.
    assert max(_totals(weights, slices)) == 35_460


@pytest.mark.parametrize("seed", range(40))
def test_the_longest_shard_is_as_short_as_any_contiguous_split_allows(seed):
    rng = random.Random(seed)
    count, shards = rng.randint(4, 11), rng.randint(2, 4)
    weights = [rng.choice([0, 1, 3, 10, 50, 400]) for _ in range(count)]

    slices = split.contiguous_partition(weights, shards)

    _assert_contiguous_cover(slices, count, shards)
    assert max(_totals(weights, slices)) == _best_possible_max(weights, shards)


def test_equal_weights_split_into_equal_slices():
    slices = split.contiguous_partition([7] * 16, 8)

    assert _totals([7] * 16, slices) == [14] * 8


def test_every_shard_gets_a_unit_even_when_all_weigh_nothing():
    slices = split.contiguous_partition([0] * 9, 8)

    _assert_contiguous_cover(slices, 9, 8)


def test_fewer_units_than_shards_is_refused():
    with pytest.raises(ValueError):
        split.contiguous_partition([1, 2], 3)


def test_an_unmeasured_unit_weighs_the_median_and_is_reported():
    weights, unmeasured = split.unit_weights(["a", "b", "c", "new"], {"a": 1.0, "b": 2.0, "c": 30.0})

    assert weights == [10, 20, 300, 20]
    assert unmeasured == ["new"]


def _workspace(tmp_path: Path, units: dict[str, float], durations: dict[str, float] | None) -> Path:
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    tests = tmp_path / "tests"
    tests.mkdir()
    for unit in units:
        name = unit.removeprefix("tests/")
        if name.endswith(".py"):
            (tests / name).write_text("def test_ok():\n    pass\n", encoding="utf-8")
        else:
            (tests / name).mkdir()
    if durations is not None:
        document = {"measured_from": {"run_id": "1"}, "seconds": durations}
        (tmp_path / "durations.json").write_text(json.dumps(document), encoding="utf-8")
    return tmp_path


def _run_shard(monkeypatch, capsys, root: Path, shard: int, shards: int):
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys, "argv", [
        "split_tests.py", "--shard", str(shard), "--num-shards", str(shards), "--durations", "durations.json",
    ])
    code = split.main()
    captured = capsys.readouterr()
    return code, captured.out.split(), captured.err


def test_the_shards_together_run_every_unit_once_in_suite_order(tmp_path, monkeypatch, capsys):
    units = {f"tests/test_{name}.py": seconds for name, seconds in zip("abcdefghij", [5, 1, 90, 1, 1, 60, 2, 2, 1, 3], strict=True)}
    units["tests/sub"] = 4.0
    root = _workspace(tmp_path, units, dict(units))

    selections = [_run_shard(monkeypatch, capsys, root, shard, 4) for shard in range(4)]

    assert all(code == 0 for code, _, _ in selections)
    joined = [unit for _, selected, _ in selections for unit in selected]
    assert joined == sorted(units)
    assert all("no measured duration" not in err for _, _, err in selections)


def test_a_new_unit_is_named_on_stderr(tmp_path, monkeypatch, capsys):
    root = _workspace(tmp_path, {"tests/test_a.py": 1, "tests/test_b.py": 1}, {"tests/test_a.py": 1.0})

    code, selected, err = _run_shard(monkeypatch, capsys, root, 0, 2)

    assert code == 0 and selected == ["tests/test_a.py"]
    assert "1 test unit(s) have no measured duration" in err


_MALFORMED = [
    None,
    "not json",
    '{"seconds": {"tests/test_a.py": -1}}',
    '{"seconds": {"tests/test_a.py": 1e309}}',
    '{"seconds": []}',
]


@pytest.mark.parametrize("document", _MALFORMED)
def test_a_missing_or_malformed_durations_file_fails_closed(tmp_path, monkeypatch, capsys, document):
    root = _workspace(tmp_path, {"tests/test_a.py": 1, "tests/test_b.py": 1}, None)
    if document is not None:
        (root / "durations.json").write_text(document, encoding="utf-8")

    with pytest.raises(SystemExit) as stopped:
        _run_shard(monkeypatch, capsys, root, 0, 2)

    assert stopped.value.code == 2


@pytest.mark.parametrize("document", [None, '{"seconds": {"tests/test_a.py": 1e309}}'])
def test_a_failed_split_makes_the_shards_pytest_fail_instead_of_running_everything(tmp_path, monkeypatch, capsys, document):
    # Codex review of #1220: ci.yml runs `pytest $(split_tests.py ...)` and
    # never checks the script's exit status. An empty selection made pytest
    # run its configured testpaths, the whole suite, in every shard.
    root = _workspace(tmp_path, {"tests/test_a.py": 1, "tests/test_b.py": 1}, None)
    if document is not None:
        (root / "durations.json").write_text(document, encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys, "argv", [
        "split_tests.py", "--shard", "0", "--num-shards", "2", "--durations", "durations.json",
    ])

    assert split.run() == 2
    selection = capsys.readouterr().out.split()
    assert selection == [split.FAILED_SELECTION]

    pytest_run = subprocess.run(
        [sys.executable, "-m", "pytest", *selection, "-q", "-p", "no:cacheprovider", "--no-header"],
        cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    assert pytest_run.returncode != 0
    assert "test_ok" not in pytest_run.stdout
    assert split.FAILED_SELECTION in pytest_run.stdout + pytest_run.stderr


def test_an_unexpected_error_also_prints_the_failed_selection(monkeypatch, capsys):
    def explode():
        raise OverflowError("boom")

    monkeypatch.setattr(split, "main", explode)

    assert split.run() == 1
    captured = capsys.readouterr()
    assert captured.out.split() == [split.FAILED_SELECTION]
    assert "OverflowError" in captured.err


def test_the_committed_durations_split_this_suite_into_eight_shards():
    durations = split.load_durations(CI / "test_durations.json")
    units = split.collection_units(ROOT / "tests", split.python_file_patterns(ROOT))
    weights, _ = split.unit_weights([Path(unit).relative_to(ROOT).as_posix() for unit in units], durations)

    slices = split.contiguous_partition(weights, 8)

    _assert_contiguous_cover(slices, len(units), 8)


def _log(job: str, stamp: str, message: str) -> str:
    return f"{job}\tRun tests\t2026-12-06T22:{stamp}.1234567Z {message}"


def test_measured_time_is_the_gap_to_the_previous_result_in_the_same_job():
    lines = [
        _log("test-shard (0)", "00:00", "collected 3 items"),
        _log("test-shard (0)", "00:10", "tests/test_a.py::test_one PASSED [ 33%]"),
        _log("test-shard (1)", "00:00", "collected 1 item"),
        _log("acp-isolation-proof", "00:30", "tests/test_a.py::test_one PASSED [100%]"),
        _log("test-shard (0)", "00:40", "tests/sub/test_c.py::test_two[a b] SKIPPED (no docker) [ 66%]"),
        _log("test-shard (1)", "01:00", "tests/test_b.py::test_three FAILED [100%]"),
        _log("test-shard (0)", "00:41", "tests/test_a.py::test_four PASSED [100%]"),
        "test-shard (0)\tRun tests\tnot a timestamped line",
    ]

    seconds = measure.measure(lines, "test-shard")

    assert seconds == {"tests/test_a.py": 11.0, "tests/sub": 30.0, "tests/test_b.py": 60.0}


def test_the_last_results_teardown_counts_toward_its_unit():
    # Codex review of #1220: 601 seconds elapsed, 1 was counted.
    lines = [
        _log("test-shard (0)", "00:00", "collected 2 items"),
        _log("test-shard (0)", "00:01", "tests/test_a.py::test_one PASSED [ 50%]"),
        _log("test-shard (0)", "00:02", "tests/test_b.py::test_two PASSED [100%]"),
        _log("test-shard (0)", "10:02", ""),
        _log("test-shard (0)", "10:03", "===== 2 passed in 603.00s ====="),
    ]

    seconds = measure.measure(lines, "test-shard")

    assert seconds == {"tests/test_a.py": 1.0, "tests/test_b.py": 601.0}


def test_the_refresh_records_units_without_results_as_zero(tmp_path, monkeypatch, capsys):
    root = _workspace(tmp_path, {"tests/test_a.py": 1, "tests/helpers": 0}, None)
    log = root / "ci.log"
    log.write_text("\n".join([
        _log("test-shard (0)", "00:00", "collected 1 item"),
        _log("test-shard (0)", "00:05", "tests/test_a.py::test_ok PASSED [100%]"),
    ]), encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys, "argv", ["measure_test_durations.py", str(log), "--run-id", "77"])

    assert measure.main() == 0

    document = json.loads(capsys.readouterr().out)
    assert document == {
        "measured_from": {"run_id": "77", "job_prefix": "test-shard"},
        "seconds": {"tests/helpers": 0.0, "tests/test_a.py": 5.0},
    }
