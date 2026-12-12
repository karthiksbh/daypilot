"""Runs the eval set against the real model and reports accuracy, cost and latency."""

import json
import statistics
from argparse import ArgumentParser
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.utils import timezone

from evals.cases import CASES
from evals.harness import Case, CaseResult, fake_mail, run_case

RESULTS_DIR = Path(settings.BASE_DIR) / "evals" / "results"


class Command(BaseCommand):
    help = "Run evals, e.g. run_evals --model claude-sonnet-5-5 --only scheduling --repeat 3"

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--model", default=settings.AGENT_MODEL)
        parser.add_argument("--effort", default=settings.AGENT_EFFORT)
        parser.add_argument("--only", default="", help="comma-separated case ids or categories")
        parser.add_argument("--repeat", type=int, default=1, help="attempts per case")
        parser.add_argument("--workers", type=int, default=4)
        parser.add_argument("--yes", action="store_true", help="skip the spend confirmation")

    def handle(self, *args: Any, **opts: Any) -> None:
        if not settings.ANTHROPIC_API_KEY:
            raise CommandError("set ANTHROPIC_API_KEY in .env first")
        cases = _select(opts["only"])
        if not cases:
            raise CommandError(f"no case or category matches {opts['only']!r}")
        settings.AGENT_MODEL, settings.AGENT_EFFORT = opts["model"], opts["effort"]
        attempts = [c for c in cases for _ in range(opts["repeat"])]
        self.stdout.write(f"{len(attempts)} runs on {opts['model']} (effort {opts['effort']}).")
        if not opts["yes"] and input("This calls the API and costs money. Continue? [y/N] ") != "y":
            return
        with fake_mail(), ThreadPoolExecutor(max_workers=opts["workers"]) as pool:
            results = list(pool.map(_attempt, attempts))
        for r in results:
            self._print_result(r)
        summary = _summarise(results)
        self._print_summary(summary)
        path = _save(opts, summary, results)
        self.stdout.write(f"\nSaved {path.relative_to(settings.BASE_DIR)}")

    def _print_result(self, r: CaseResult) -> None:
        mark = self.style.SUCCESS("PASS") if r.passed else self.style.ERROR("FAIL")
        self.stdout.write(
            f"{mark} {r.category:<10} {r.case_id:<26} {r.steps:>2} steps "
            f"${r.cost_usd:.4f} {r.seconds:5.1f}s  {' '.join(r.tool_calls)}"
        )
        for failure in r.failures:
            self.stdout.write(f"       - {failure}")

    def _print_summary(self, s: dict[str, Any]) -> None:
        self.stdout.write("\nCategory      pass rate")
        for category, rate in s["by_category"].items():
            self.stdout.write(f"  {category:<12} {rate:6.1%}")
        self.stdout.write(
            f"\nOverall {s['pass_rate']:.1%} ({s['passed']}/{s['runs']})  "
            f"cost ${s['cost_usd']:.3f} (${s['cost_per_run']:.4f}/run)  "
            f"latency p50 {s['p50_seconds']:.1f}s p90 {s['p90_seconds']:.1f}s"
        )
        if s["flaky"]:
            self.stdout.write(f"Flaky (passed some attempts only): {', '.join(s['flaky'])}")


def _select(only: str) -> list[Case]:
    wanted = {w.strip() for w in only.split(",") if w.strip()}
    return [c for c in CASES if not wanted or c.id in wanted or c.category in wanted]


def _attempt(case: Case) -> CaseResult:
    try:
        return run_case(case)
    except Exception as exc:  # an API or setup error fails this case, not the whole run
        return CaseResult(case.id, case.category, passed=False, failures=[f"crashed: {exc!r}"])
    finally:
        connection.close()  # each worker thread has its own connection


def _summarise(results: list[CaseResult]) -> dict[str, Any]:
    by_category: dict[str, list[bool]] = defaultdict(list)
    by_case: dict[str, list[bool]] = defaultdict(list)
    for r in results:
        by_category[r.category].append(r.passed)
        by_case[r.case_id].append(r.passed)
    seconds = sorted(r.seconds for r in results)
    cost = sum((r.cost_usd for r in results), Decimal(0))
    passed = sum(r.passed for r in results)
    return {
        "runs": len(results),
        "passed": passed,
        "pass_rate": passed / len(results),
        "by_category": {k: sum(v) / len(v) for k, v in sorted(by_category.items())},
        "flaky": sorted(k for k, v in by_case.items() if 0 < sum(v) < len(v)),
        "cost_usd": cost,
        "cost_per_run": cost / len(results),
        "p50_seconds": statistics.median(seconds),
        "p90_seconds": seconds[int(0.9 * (len(seconds) - 1))],
    }


def _save(opts: dict[str, Any], summary: dict[str, Any], results: list[CaseResult]) -> Path:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = timezone.now().strftime("%Y%m%d-%H%M%S")
    path = RESULTS_DIR / f"{stamp}-{opts['model']}-{opts['effort']}.json"
    report = {
        "model": opts["model"],
        "effort": opts["effort"],
        "summary": summary,
        "results": [asdict(r) for r in results],
    }
    path.write_text(json.dumps(report, indent=2, default=str))
    return path
