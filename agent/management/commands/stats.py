"""Usage report: what DayPilot has done, how reliably, and what it cost."""

import datetime as dt
import statistics
from argparse import ArgumentParser
from collections import Counter
from decimal import Decimal
from typing import Any

from django.core.management.base import BaseCommand
from django.db.models import Count, Sum
from django.utils import timezone

from agent.models import AgentRun, ProposedAction, ToolCall
from planner.models import Commitment


class Command(BaseCommand):
    help = "Usage statistics for the last N days (default 30)."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--days", type=int, default=30)

    def handle(self, *args: Any, days: int, **options: Any) -> None:
        since = timezone.now() - dt.timedelta(days=days)
        for title, rows in _report(since):
            self.stdout.write(self.style.MIGRATE_HEADING(title))
            for label, value in rows:
                self.stdout.write(f"  {label:<34} {value}")
            self.stdout.write("")


def _report(since: dt.datetime) -> list[tuple[str, list[tuple[str, Any]]]]:
    runs = AgentRun.objects.filter(created_at__gte=since)
    finished = list(runs.exclude(finished_at=None).values_list("created_at", "finished_at"))
    seconds = sorted((end - start).total_seconds() for start, end in finished)
    statuses = Counter(runs.values_list("status", flat=True))
    total = runs.count()
    cost = runs.aggregate(c=Sum("cost_usd"))["c"] or Decimal(0)
    steps = runs.aggregate(s=Sum("steps"))["s"] or 0

    calls = ToolCall.objects.filter(created_at__gte=since)
    errors = calls.filter(is_error=True).count()
    top_tools = calls.values("name").annotate(n=Count("id")).order_by("-n")[:5]

    commitments = Commitment.objects.filter(created_at__gte=since)
    actions = ProposedAction.objects.filter(created_at__gte=since)
    by_status = Counter(actions.values_list("status", flat=True))
    kinds = Counter(actions.values_list("kind", flat=True))
    decided = sum(by_status[s] for s in ("approved", "executing", "executed", "failed", "rejected"))
    approved = decided - by_status["rejected"]

    return [
        (
            f"Messages (last {(timezone.now() - since).days} days)",
            [
                ("handled", total),
                ("completed / failed", f"{statuses['done']} / {statuses['failed']}"),
                ("success rate", _pct(statuses["done"], total)),
                ("avg steps per message", f"{steps / total:.1f}" if total else "-"),
                ("response time p50 / p90", _p50_p90(seconds)),
            ],
        ),
        (
            "Cost",
            [
                ("total", f"${cost:.2f}"),
                ("per message", f"${cost / total:.4f}" if total else "-"),
            ],
        ),
        (
            "Tools",
            [
                ("calls", calls.count()),
                ("errors returned to the model", f"{errors} ({_pct(errors, calls.count())})"),
                *((f"  {t['name']}", t["n"]) for t in top_tools),
            ],
        ),
        (
            "Commitments",
            [
                ("created", commitments.count()),
                ("done", commitments.filter(status="done").count()),
                ("still open", commitments.filter(status="open").count()),
                ("reminders sent", commitments.exclude(reminded_at=None).count()),
            ],
        ),
        (
            "Proposals (calendar and email)",
            [
                ("proposed", actions.count()),
                ("approved / rejected", f"{approved} / {by_status['rejected']}"),
                ("approval rate", _pct(approved, decided)),
                ("executed / failed", f"{by_status['executed']} / {by_status['failed']}"),
                *((f"  {k}", v) for k, v in kinds.items()),
            ],
        ),
    ]


def _pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.0f}%" if whole else "-"


def _p50_p90(values: list[float]) -> str:
    if not values:
        return "-"
    p90 = values[min(len(values) - 1, int(0.9 * len(values)))]
    return f"{statistics.median(values):.1f}s / {p90:.1f}s"
