"""Focused tests for the synthetic FinOps evaluation runner."""

import importlib.util
from pathlib import Path


PATH = Path(__file__).with_name("run.py")
SPEC = importlib.util.spec_from_file_location("finops_eval_runner", PATH)
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


def test_usage_gate_reconciles_cost_and_has_no_scope_leakage():
    _, scope_contains, prepare_usage_details, _ = runner._load_runtime()

    passed, measurement = runner._usage_gate(
        prepare_usage_details, scope_contains
    )

    assert passed is True
    assert measurement["raw_retrieved_cost"] == "114.50"
    assert measurement["duplicate_cost"] == "0"
    assert measurement["scope_leakage_count"] == 0
    assert all(measurement["checks"].values())


def test_usage_gate_rejects_an_included_row_outside_managed_scope():
    _, scope_contains, prepare_usage_details, _ = runner._load_runtime()

    def leaky_prepare(pages, managed_scopes):
        result = prepare_usage_details(pages, managed_scopes)
        result["included_rows"] = result["included_rows"] + [
            result["excluded_rows"][0]
        ]
        return result

    passed, measurement = runner._usage_gate(leaky_prepare, scope_contains)

    assert passed is False
    assert measurement["scope_leakage_count"] == 1
    assert measurement["checks"]["zero_included_scope_leakage"] is False


def test_render_gate_requires_escaping_csp_and_static_view():
    _, _, _, render_report = runner._load_runtime()

    passed, measurement = runner._render_gate(render_report)

    assert passed is True
    assert measurement["inline_script_count"] == 1
    assert all(measurement["checks"].values())


def test_render_gate_rejects_view_time_network_code():
    def unsafe_renderer(_model):
        return """<!doctype html>
<meta http-equiv="Content-Security-Policy"
 content="default-src 'none'; connect-src 'self'; script-src 'nonce-{REPORT_NONCE}'">
<style nonce="{REPORT_NONCE}"></style>
<script nonce="{REPORT_NONCE}">fetch('/customer-data')</script>"""

    passed, measurement = runner._render_gate(unsafe_renderer)

    assert passed is False
    assert measurement["checks"]["no_view_time_tools"] is False


def test_performance_gate_uses_medians_from_multiple_samples(monkeypatch):
    optimized_times = iter([1.0, 20.0, 1.0])
    baseline_times = iter([6.0, 6.0, 6.0])

    def optimized(rows, _scopes):
        return {
            "included_count": len(rows),
            "excluded_count": 0,
            "unattributed_count": 0,
        }

    def contains(_scopes, _resource_id):
        return True

    def timed_call(function, *args):
        result = function(*args)
        timings = optimized_times if function is optimized else baseline_times
        return next(timings), result

    monkeypatch.setattr(
        runner,
        "_benchmark_rows",
        lambda *_: (
            [{"resourceId": "/synthetic"}] * 6,
            ["/synthetic"] * 3,
        ),
    )
    passed, measurement = runner._filter_benchmark(
        optimized,
        contains,
        row_count=6,
        scope_count=3,
        samples=3,
        timed_call=timed_call,
    )

    assert passed is True
    assert measurement["optimized_median_seconds"] == 1.0
    assert measurement["median_speedup"] == 6.0
    assert measurement["checks"]["multiple_timing_samples"] is True


def test_gate_exceptions_become_structured_failures():
    def broken_gate():
        raise RuntimeError("synthetic failure")

    result = runner._run_gate(broken_gate)

    assert result["passed"] is False
    assert result["measurement"]["error"] == "RuntimeError: synthetic failure"


def _task_dir(tmp_path, sizes, newline=b"\n"):
    for index, size in enumerate(sizes):
        (tmp_path / f"task-{index}.yaml").write_bytes(b"x" * (size - 1) + newline)
    return tmp_path


def test_prompt_gate_measures_bytes_per_task_not_the_total(tmp_path):
    limit = int(
        runner.BASELINE_SCHEDULED_PROMPT_BYTES / runner.BASELINE_SCHEDULED_TASK_COUNT * 0.65
    )
    # Twenty lean tasks exceed the old total budget but each one is still lean.
    passed, measurement = runner._prompt_gate(_task_dir(tmp_path, [limit - 100] * 20))
    assert passed is True
    assert measurement["files"] == 20
    assert measurement["maximum_bytes_per_task"] == limit
    assert measurement["bytes"] > runner.BASELINE_SCHEDULED_PROMPT_BYTES * 0.65


def test_prompt_gate_fails_when_prompts_bloat_or_are_missing(tmp_path):
    limit = int(
        runner.BASELINE_SCHEDULED_PROMPT_BYTES / runner.BASELINE_SCHEDULED_TASK_COUNT * 0.65
    )
    bloated = tmp_path / "bloated"
    bloated.mkdir()
    passed, measurement = runner._prompt_gate(_task_dir(bloated, [limit + 200] * 3))
    assert passed is False
    assert measurement["checks"]["reduction_at_least_35_percent"] is False

    empty = tmp_path / "empty"
    empty.mkdir()
    passed, measurement = runner._prompt_gate(empty)
    assert passed is False
    assert measurement["checks"]["scheduled_tasks_found"] is False


def test_prompt_gate_ignores_checkout_line_endings(tmp_path):
    lf = tmp_path / "lf"
    crlf = tmp_path / "crlf"
    lf.mkdir()
    crlf.mkdir()
    _, unix = runner._prompt_gate(_task_dir(lf, [1000, 2000]))
    (crlf / "task-0.yaml").write_bytes(b"x" * 999 + b"\r\n")
    (crlf / "task-1.yaml").write_bytes(b"x" * 1999 + b"\r\n")
    _, windows = runner._prompt_gate(crlf)
    assert windows["bytes"] == unix["bytes"] == 3000
