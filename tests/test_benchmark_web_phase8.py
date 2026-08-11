from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

import pytest


SCRIPT_PATH = Path(__file__).parents[1] / "scripts" / "benchmark_web_phase8.py"
SPEC = importlib.util.spec_from_file_location("benchmark_web_phase8", SCRIPT_PATH)
assert SPEC and SPEC.loader
benchmark = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = benchmark
SPEC.loader.exec_module(benchmark)


def test_summary_reports_statuses_successes_and_timeouts():
    results = [
        benchmark.RequestResult(10.0, 200),
        benchmark.RequestResult(20.0, 200),
        benchmark.RequestResult(30.0, 503),
        benchmark.RequestResult(40.0, None, "timeout"),
    ]

    assert benchmark.summarize(results) == {
        "request_count": 4,
        "success_count": 2,
        "status_distribution": {"200": 2, "503": 1, "timeout": 1},
        "p50_ms": 25.0,
        "p95_ms": 38.5,
        "max_ms": 40.0,
        "timeout_count": 1,
    }


def test_mixed_schedule_matches_requested_weighting():
    endpoints = benchmark.mixed_batch(10)
    counts = {endpoint.name: endpoints.count(endpoint) for endpoint in set(endpoints)}
    assert counts == {"bootstrap": 4, "library": 3, "translations": 2, "session": 1}


def test_mixed_schedule_interleaves_short_batches():
    assert [endpoint.name for endpoint in benchmark.mixed_batch(3)] == [
        "bootstrap",
        "library",
        "translations",
    ]


def test_parser_does_not_accept_a_token_argument_or_print_secret(monkeypatch):
    monkeypatch.setenv("PHASE8_BASE_URL", "https://api.example.test")
    parser = benchmark.build_parser()
    args = parser.parse_args([])

    assert args.base_url == "https://api.example.test"
    assert "Bearer" not in parser.format_help()
    assert "PHASE8_ACCESS_TOKEN" in parser.format_help()


@pytest.mark.parametrize("values", [("1", "2", "5", "10", "20"), ("20", "5", "20")])
def test_concurrency_parser_enforces_safe_levels(values):
    parsed = benchmark.parse_concurrencies(values)
    assert all(1 <= value <= 20 for value in parsed)
    assert len(parsed) <= len(values)


def test_authenticated_mode_is_skipped_without_token():
    assert benchmark.workloads_for_mode("authenticated", False) == ()
    assert benchmark.workloads_for_mode("mixed", False) == ()
    assert benchmark.workloads_for_mode("all", False) == ("health",)


def test_health_workload_never_sends_a_bearer_token():
    assert benchmark.headers_for_workload("short-lived-token", "health") == {}
    assert benchmark.headers_for_workload("short-lived-token", "bootstrap") == {
        "Authorization": "Bearer short-lived-token"
    }
