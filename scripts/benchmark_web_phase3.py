"""Read-only HTTP benchmark for the Phase 3 web-performance baseline.

Run this against either a local Uvicorn server or the deployed API.  It never
performs a write request and intentionally prints only timing/status metadata.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from typing import Iterable

import httpx


DEFAULT_ENDPOINTS = (
    ("health", "/api/v1/health", False),
    ("session", "/api/v1/session", True),
    ("me", "/api/v1/me", True),
    ("bootstrap", "/api/bootstrap", True),
    # There is no GET /api/materials list route.  This is the read endpoint
    # that backs the current lightweight material-library surface.
    ("materials_library", "/api/workspace?section=library", True),
    ("translations", "/api/translations", True),
    ("admin_dashboard", "/api/v1/admin/dashboard", True),
)


@dataclass(frozen=True)
class Sample:
    latency_ms: float
    status_code: int


def percentile(values: Iterable[float], fraction: float) -> float:
    """Return a linearly interpolated percentile, matching the Phase 1 test."""
    ordered = sorted(values)
    if not ordered:
        return 0.0
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower), 2)


def summarize(samples: list[Sample]) -> dict[str, object]:
    latencies = [sample.latency_ms for sample in samples]
    status_counts: dict[str, int] = {}
    for sample in samples:
        key = str(sample.status_code)
        status_counts[key] = status_counts.get(key, 0) + 1
    return {
        "count": len(samples),
        "p50_ms": percentile(latencies, 0.50),
        "p95_ms": percentile(latencies, 0.95),
        "max_ms": round(max(latencies), 2) if latencies else 0.0,
        "status_counts": status_counts,
    }


def benchmark_target(
    base_url: str,
    access_token: str | None,
    *,
    runs: int,
    warmup_runs: int,
    timeout_seconds: float,
    include_admin: bool,
) -> dict[str, object]:
    headers = {"Authorization": f"Bearer {access_token}"} if access_token else {}
    report: dict[str, object] = {"base_url": base_url.rstrip("/"), "endpoints": {}}
    with httpx.Client(
        base_url=base_url.rstrip("/"),
        headers=headers,
        timeout=httpx.Timeout(timeout_seconds),
        follow_redirects=False,
        trust_env=False,
    ) as client:
        for name, path, requires_auth in DEFAULT_ENDPOINTS:
            if name == "admin_dashboard" and not include_admin:
                continue
            if requires_auth and not access_token:
                report["endpoints"][name] = {"skipped": "PERF_ACCESS_TOKEN is not set"}
                continue
            for _ in range(warmup_runs):
                client.get(path)
            samples: list[Sample] = []
            for _ in range(runs):
                started_at = time.perf_counter()
                try:
                    response = client.get(path)
                    status_code = response.status_code
                except httpx.HTTPError:
                    # Keep a failed network attempt visible without exposing error text.
                    status_code = 0
                samples.append(
                    Sample(
                        latency_ms=round((time.perf_counter() - started_at) * 1000, 2),
                        status_code=status_code,
                    )
                )
            report["endpoints"][name] = {"path": path, **summarize(samples)}
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default=os.getenv("PERF_API_BASE_URL"),
        help="API base URL; defaults to PERF_API_BASE_URL.",
    )
    parser.add_argument(
        "--compare-base-url",
        default=os.getenv("PERF_COMPARE_API_BASE_URL"),
        help="Optional second URL, for example direct Render versus Cloudflare proxy.",
    )
    parser.add_argument("--runs", type=int, default=30, help="Measured GETs per endpoint (20-50 recommended).")
    parser.add_argument("--warmup-runs", type=int, default=3, help="Unreported warmup GETs per endpoint.")
    parser.add_argument("--timeout-seconds", type=float, default=30.0)
    parser.add_argument(
        "--include-admin",
        action="store_true",
        help="Include /api/v1/admin/dashboard; use an administrator access token.",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if not args.base_url:
        print("PERF_API_BASE_URL or --base-url is required.", file=sys.stderr)
        return 2
    if not 1 <= args.runs <= 500:
        print("--runs must be between 1 and 500.", file=sys.stderr)
        return 2
    if args.warmup_runs < 0 or args.timeout_seconds <= 0:
        print("--warmup-runs must be >= 0 and --timeout-seconds must be > 0.", file=sys.stderr)
        return 2

    token = os.getenv("PERF_ACCESS_TOKEN")
    report = {
        "benchmark": "web_performance_phase3",
        "method": "sequential_keepalive_get",
        "runs_per_endpoint": args.runs,
        "warmup_runs": args.warmup_runs,
        "timeout_seconds": args.timeout_seconds,
        "targets": [
            benchmark_target(
                args.base_url,
                token,
                runs=args.runs,
                warmup_runs=args.warmup_runs,
                timeout_seconds=args.timeout_seconds,
                include_admin=args.include_admin,
            )
        ],
        "limitations": [
            "This client-side measurement reports end-to-end total time only; it cannot split DNS, TCP, TLS, server work, or Cloudflare time.",
            "Use the same token role and the same endpoint set for every before/after comparison.",
            "No request or response body, cookie, or access token is emitted.",
        ],
    }
    if args.compare_base_url:
        report["targets"].append(
            benchmark_target(
                args.compare_base_url,
                token,
                runs=args.runs,
                warmup_runs=args.warmup_runs,
                timeout_seconds=args.timeout_seconds,
                include_admin=args.include_admin,
            )
        )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
