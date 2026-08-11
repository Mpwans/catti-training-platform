"""Safe, read-only capacity benchmark for the Phase 8 web workload.

The benchmark sends GET requests only.  An access token, when needed, is read
from one environment variable for the lifetime of this process and is never
included in output, files, exceptions, or logs.  Server-side timing must be
collected separately from Render's ``web_request_performance`` logs using the
UTC windows emitted for each measured phase.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
import sys
import time

import httpx


DEFAULT_BASE_URL = "https://mptranslateprac.dpdns.org"
DEFAULT_CONCURRENCIES = (1, 2, 5, 10, 20)
DEFAULT_TOKEN_ENV = "PHASE8_ACCESS_TOKEN"
DEFAULT_ROUNDS = 3
DEFAULT_WARMUP_ROUNDS = 1
MAX_CONCURRENCY = 20
MAX_TOTAL_REQUESTS = 5000


@dataclass(frozen=True)
class Endpoint:
    name: str
    path: str


HEALTH = Endpoint("health", "/api/v1/health")
BOOTSTRAP = Endpoint("bootstrap", "/api/bootstrap")
LIBRARY = Endpoint("library", "/api/workspace?section=library")
TRANSLATIONS = Endpoint("translations", "/api/translations")
SESSION = Endpoint("session", "/api/v1/session")

AUTH_WORKLOADS = {
    "bootstrap": BOOTSTRAP,
    "library": LIBRARY,
    "translations": TRANSLATIONS,
}
MIXED_WORKLOAD = "mixed"
WORKLOADS_WITHOUT_TOKEN = ("health",)
MIXED_SLOTS = (
    "bootstrap",
    "library",
    "translations",
    "bootstrap",
    "library",
    "bootstrap",
    "translations",
    "bootstrap",
    "library",
    "session",
)


@dataclass(frozen=True)
class RequestResult:
    latency_ms: float
    status_code: int | None
    error_kind: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status_code is not None and 200 <= self.status_code < 300


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def percentile(values: Iterable[float], fraction: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return round(
        ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower),
        2,
    )


def status_label(result: RequestResult) -> str:
    if result.error_kind:
        return result.error_kind
    return str(result.status_code) if result.status_code is not None else "unknown"


def summarize(results: Sequence[RequestResult]) -> dict[str, object]:
    latencies = [result.latency_ms for result in results]
    status_distribution: dict[str, int] = {}
    for result in results:
        label = status_label(result)
        status_distribution[label] = status_distribution.get(label, 0) + 1
    return {
        "request_count": len(results),
        "success_count": sum(result.succeeded for result in results),
        "status_distribution": status_distribution,
        "p50_ms": percentile(latencies, 0.50),
        "p95_ms": percentile(latencies, 0.95),
        "max_ms": round(max(latencies), 2) if latencies else 0.0,
        "timeout_count": sum(result.error_kind == "timeout" for result in results),
    }


def mixed_batch(count: int, offset: int = 0) -> list[Endpoint]:
    return [
        {
            "bootstrap": BOOTSTRAP,
            "library": LIBRARY,
            "translations": TRANSLATIONS,
            "session": SESSION,
        }[MIXED_SLOTS[(offset + index) % len(MIXED_SLOTS)]]
        for index in range(count)
    ]


def endpoints_for_workload(
    workload: str, concurrency: int, *, offset: int = 0
) -> list[Endpoint]:
    if workload == "health":
        return [HEALTH] * concurrency
    if workload in AUTH_WORKLOADS:
        return [AUTH_WORKLOADS[workload]] * concurrency
    if workload == MIXED_WORKLOAD:
        return mixed_batch(concurrency, offset)
    raise ValueError(f"unsupported workload: {workload}")


async def fetch(
    client: httpx.AsyncClient, endpoint: Endpoint
) -> RequestResult:
    started = time.perf_counter()
    try:
        response = await client.get(endpoint.path)
        return RequestResult(
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            status_code=response.status_code,
        )
    except httpx.TimeoutException:
        return RequestResult(
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            status_code=None,
            error_kind="timeout",
        )
    except httpx.HTTPError:
        # Do not print exception text: some transports may include request data.
        return RequestResult(
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            status_code=None,
            error_kind="network_error",
        )


async def run_batch(
    client: httpx.AsyncClient, endpoints: Sequence[Endpoint]
) -> list[RequestResult]:
    return list(await asyncio.gather(*(fetch(client, endpoint) for endpoint in endpoints)))


def headers_for_workload(token: str | None, workload: str) -> dict[str, str]:
    """Return auth headers only for workloads that require a bearer token."""
    if token and workload != "health":
        return {"Authorization": f"Bearer {token}"}
    return {}


async def run_phase(
    base_url: str,
    token: str | None,
    workload: str,
    concurrency: int,
    *,
    rounds: int,
    warmup_rounds: int,
    timeout_seconds: float,
) -> dict[str, object]:
    headers = headers_for_workload(token, workload)
    limits = httpx.Limits(
        max_connections=concurrency,
        max_keepalive_connections=concurrency,
    )
    timeout = httpx.Timeout(timeout_seconds)
    measured_results: list[RequestResult] = []
    warmup_request_count = 0
    measured_start = ""
    measured_end = ""
    endpoint_counts: dict[str, int] = {}

    async with httpx.AsyncClient(
        base_url=base_url.rstrip("/"),
        headers=headers,
        timeout=timeout,
        limits=limits,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        for warmup_index in range(warmup_rounds):
            endpoints = endpoints_for_workload(
                workload, concurrency, offset=warmup_index * concurrency
            )
            await run_batch(client, endpoints)
            warmup_request_count += len(endpoints)

        measured_start = utc_now()
        for round_index in range(rounds):
            endpoints = endpoints_for_workload(
                workload, concurrency, offset=round_index * concurrency
            )
            for endpoint in endpoints:
                endpoint_counts[endpoint.name] = endpoint_counts.get(endpoint.name, 0) + 1
            measured_results.extend(await run_batch(client, endpoints))
        measured_end = utc_now()

    return {
        "workload": workload,
        "concurrency": concurrency,
        "warmup_request_count": warmup_request_count,
        "measured_start_utc": measured_start,
        "measured_end_utc": measured_end,
        "endpoint_counts": endpoint_counts,
        **summarize(measured_results),
    }


def parse_concurrencies(values: Sequence[str]) -> tuple[int, ...]:
    parsed: list[int] = []
    for raw in values:
        try:
            value = int(raw)
        except ValueError as error:
            raise ValueError("concurrency values must be integers") from error
        if value < 1 or value > MAX_CONCURRENCY:
            raise ValueError(f"concurrency values must be between 1 and {MAX_CONCURRENCY}")
        if value not in parsed:
            parsed.append(value)
    return tuple(parsed)


def planned_request_count(
    concurrencies: Sequence[int], workloads: Sequence[str], rounds: int, warmup_rounds: int
) -> int:
    return sum((rounds + warmup_rounds) * concurrency for concurrency in concurrencies) * len(
        workloads
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default=os.getenv("PHASE8_BASE_URL", DEFAULT_BASE_URL),
        help="One API base URL; defaults to PHASE8_BASE_URL or the official site.",
    )
    parser.add_argument(
        "--token-env",
        default=DEFAULT_TOKEN_ENV,
        help="Environment variable containing a short-lived bearer token (default: PHASE8_ACCESS_TOKEN); never pass a token as an argument.",
    )
    parser.add_argument(
        "--mode",
        choices=("health", "authenticated", "mixed", "all"),
        default="all",
        help="Workload group to run. Authenticated groups are skipped without the token environment variable.",
    )
    parser.add_argument(
        "--concurrencies",
        nargs="+",
        default=[str(value) for value in DEFAULT_CONCURRENCIES],
        help="Concurrency levels; defaults to 1 2 5 10 20 (maximum 20).",
    )
    parser.add_argument("--rounds", type=int, default=DEFAULT_ROUNDS)
    parser.add_argument("--warmup-rounds", type=int, default=DEFAULT_WARMUP_ROUNDS)
    parser.add_argument("--timeout-seconds", type=float, default=20.0)
    parser.add_argument(
        "--pause-seconds",
        type=float,
        default=0.25,
        help="Pause between measured phases to keep the test bounded.",
    )
    return parser


def workloads_for_mode(mode: str, token_available: bool) -> tuple[str, ...]:
    if mode == "health":
        return WORKLOADS_WITHOUT_TOKEN
    if mode == "authenticated":
        return tuple(AUTH_WORKLOADS) if token_available else ()
    if mode == "mixed":
        return (MIXED_WORKLOAD,) if token_available else ()
    if mode == "all":
        if token_available:
            return ("health", *AUTH_WORKLOADS.keys(), MIXED_WORKLOAD)
        return WORKLOADS_WITHOUT_TOKEN
    raise ValueError(f"unsupported mode: {mode}")


async def run_benchmark(args: argparse.Namespace) -> dict[str, object]:
    concurrencies = parse_concurrencies(args.concurrencies)
    if args.rounds < 1 or args.rounds > 10:
        raise ValueError("--rounds must be between 1 and 10")
    if args.warmup_rounds < 0 or args.warmup_rounds > 5:
        raise ValueError("--warmup-rounds must be between 0 and 5")
    if args.timeout_seconds <= 0 or args.timeout_seconds > 60:
        raise ValueError("--timeout-seconds must be between 0 and 60")
    if args.pause_seconds < 0 or args.pause_seconds > 10:
        raise ValueError("--pause-seconds must be between 0 and 10")

    token = os.getenv(args.token_env)
    token = token.strip() if token and token.strip() else None
    workloads = workloads_for_mode(args.mode, token is not None)
    planned = planned_request_count(concurrencies, workloads, args.rounds, args.warmup_rounds)
    if planned > MAX_TOTAL_REQUESTS:
        raise ValueError(
            f"planned request count {planned} exceeds the safety limit {MAX_TOTAL_REQUESTS}"
        )

    report: dict[str, object] = {
        "benchmark": "web_performance_phase8_capacity",
        "base_url": args.base_url.rstrip("/"),
        "mode": args.mode,
        "token_env": args.token_env,
        "token_provided": token is not None,
        "concurrencies": list(concurrencies),
        "rounds": args.rounds,
        "warmup_rounds": args.warmup_rounds,
        "timeout_seconds": args.timeout_seconds,
        "planned_request_count": planned,
        "phases": [],
        "limitations": [
            "Only GET requests are sent; no upload, OCR, AI, create, update, or delete operation is performed.",
            "Client timings are end-to-end. Match each measured_start_utc/measured_end_utc window with Render web_request_performance logs for server-side timings.",
            "Authenticated workloads are not run unless the token environment variable is present in this process.",
        ],
    }
    if not workloads:
        report["skipped"] = "authenticated workloads require a non-empty token environment variable"
        return report

    for concurrency in concurrencies:
        for workload in workloads:
            phase = await run_phase(
                args.base_url,
                token,
                workload,
                concurrency,
                rounds=args.rounds,
                warmup_rounds=args.warmup_rounds,
                timeout_seconds=args.timeout_seconds,
            )
            report["phases"].append(phase)
            if args.pause_seconds:
                await asyncio.sleep(args.pause_seconds)
    return report


def main() -> int:
    args = build_parser().parse_args()
    try:
        report = asyncio.run(run_benchmark(args))
    except (OSError, ValueError) as error:
        print(f"benchmark configuration failed: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
