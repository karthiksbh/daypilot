"""Crash-safety test: run real worker processes, kill -9 them at random, check nothing doubled.

Two phases, each with N runs for a throwaway user:

1. Agent: every run makes the agent create a commitment and propose an event
   (two tool calls), then answer. Expect exactly one commitment, one proposal and
   two tool-call records per run, and every run finished.
2. Actions: approve every proposal, then execute them. Expect exactly one
   calendar event per proposal.

Workers pick up any unfinished work, as a redelivered Celery task would, and two
may even process the same run at once. Claude is replaced by a scripted model, so
the test is free and deterministic; the crash-safety machinery under test (step
persistence, tool-call idempotency, compare-and-set, action claiming) is the real code.
"""

import datetime as dt
import json
import random
import re
import subprocess
import sys
import time
import uuid
from argparse import ArgumentParser
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand
from django.db.models import Count
from django.utils import timezone

from agent import actions, loop
from agent.llm import ModelTurn, Usage
from agent.models import AgentRun, ProposedAction, ToolCall
from calendars.models import LocalEvent
from planner.models import Commitment, Profile

Status = AgentRun.Status


class Command(BaseCommand):
    help = "Kill worker processes at random while they work; verify no duplicates and no lost work."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--runs", type=int, default=30)
        parser.add_argument("--workers", type=int, default=3)
        parser.add_argument("--kill-every", type=float, default=0.5, help="seconds between kills")
        parser.add_argument("--timeout", type=float, default=300)
        parser.add_argument("--keep", action="store_true", help="keep the test data")
        # Internal: a worker process.
        parser.add_argument("--worker", choices=["agent", "actions"], help=argparse_hidden())
        parser.add_argument("--user-id", type=int, help=argparse_hidden())

    def handle(self, *args: Any, **opts: Any) -> None:
        if opts["worker"]:
            _work(opts["worker"], opts["user_id"])
            return
        user = User.objects.create(username=f"crash-test-{uuid.uuid4().hex[:8]}")
        Profile.objects.create(user=user, timezone=settings.DEFAULT_TIMEZONE)
        try:
            self._run(user, opts)
        finally:
            if not opts["keep"]:
                user.delete()  # cascades to runs, tool calls, commitments, proposals, events

    def _run(self, user: User, opts: dict[str, Any]) -> None:
        runs = [loop.start_run(user, f"crash test #{i}").pk for i in range(opts["runs"])]
        self.stdout.write(
            f"{len(runs)} runs, {opts['workers']} workers, kill -9 every ~{opts['kill_every']}s"
        )

        unfinished_runs = AgentRun.objects.filter(pk__in=runs, status=Status.RUNNING)
        kills = self._chaos("agent", user, opts, done=lambda: not unfinished_runs.exists())

        ProposedAction.objects.filter(user=user, status=ProposedAction.Status.PENDING).update(
            status=ProposedAction.Status.APPROVED, decided_at=timezone.now()
        )
        pending_actions = ProposedAction.objects.filter(
            user=user,
            status__in=[ProposedAction.Status.APPROVED, ProposedAction.Status.EXECUTING],
        )
        kills += self._chaos("actions", user, opts, done=lambda: not pending_actions.exists())

        report = _verify(user, runs, kills)
        self._print(report)
        path = (
            Path(settings.BASE_DIR)
            / "evals"
            / "results"
            / f"crash-{timezone.now():%Y%m%d-%H%M%S}.json"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2, default=str))
        self.stdout.write(f"Saved {path.relative_to(settings.BASE_DIR)}")
        if not report["passed"]:
            raise SystemExit(1)

    def _chaos(self, phase: str, user: User, opts: dict[str, Any], *, done: Any) -> int:
        """Keeps `workers` processes running `phase`, killing one at random now and then."""
        command = [
            sys.executable,
            "manage.py",
            "crash_test",
            "--worker",
            phase,
            "--user-id",
            str(user.pk),
        ]
        procs = [_spawn(command) for _ in range(opts["workers"])]
        kills, deadline = 0, time.monotonic() + opts["timeout"]
        try:
            while not done():
                if time.monotonic() > deadline:
                    raise SystemExit(f"{phase} phase timed out")
                time.sleep(random.uniform(0.5, 1.5) * opts["kill_every"])  # noqa: S311 - test timing
                victim = random.randrange(len(procs))  # noqa: S311
                if procs[victim].poll() is None:
                    procs[victim].kill()  # SIGKILL: no cleanup, no graceful anything
                    kills += 1
                procs[victim].wait()
                procs = [p if p.poll() is None else _spawn(command) for p in procs]
        finally:
            for p in procs:
                p.kill()
                p.wait()
        self.stdout.write(f"  {phase} phase done, {kills} workers killed")
        return kills

    def _print(self, report: dict[str, Any]) -> None:
        for key, value in report.items():
            if key != "passed":
                self.stdout.write(f"  {key:<30} {value}")
        verdict = "PASSED" if report["passed"] else "FAILED"
        style = self.style.SUCCESS if report["passed"] else self.style.ERROR
        self.stdout.write(
            style(
                f"\n{verdict}: no duplicates and no lost work"
                if report["passed"]
                else f"\n{verdict}"
            )
        )


def argparse_hidden() -> str:
    import argparse

    return argparse.SUPPRESS


def _spawn(command: list[str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # noqa: S603 - fixed argv


def _work(phase: str, user_id: int) -> None:
    """One worker process: keep advancing unfinished work until there is none."""
    while True:
        if phase == "agent":
            ids = list(
                AgentRun.objects.filter(user_id=user_id, status=Status.RUNNING).values_list(
                    "pk", flat=True
                )
            )
        else:
            ids = list(
                ProposedAction.objects.filter(
                    user_id=user_id,
                    status__in=[ProposedAction.Status.APPROVED, ProposedAction.Status.EXECUTING],
                ).values_list("pk", flat=True)
            )
        if not ids:
            return
        random.shuffle(ids)  # overlap with other workers on purpose
        for pk in ids[:3]:
            if phase == "agent":
                loop.step(pk, llm=_scripted_model)
            else:
                actions.execute(pk)


def _scripted_model(
    *, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
) -> ModelTurn:
    """Stands in for Claude: one turn of two tool calls, then a final answer.

    Deterministic from the transcript, so a step replayed after a crash asks for
    exactly the same tool calls (same ids), just as a real resumed run would replay
    the stored turn rather than re-asking.
    """
    time.sleep(random.uniform(0.02, 0.2))  # noqa: S311 - widen the window for kills
    current = next(
        i
        for i, m in enumerate(messages)
        if isinstance(m["content"], str) and "[Now:" in m["content"]
    )
    n = int(re.search(r"crash test #(\d+)", messages[current]["content"]).group(1))
    answered = sum(1 for m in messages[current:] if m["role"] == "assistant")
    if answered == 0:
        start = timezone.now().replace(minute=0, second=0, microsecond=0) + dt.timedelta(
            days=3, hours=2 * n
        )
        task = {
            "title": f"Crash task {n}", "kind": "task", "counterparty": None, "due_at": None,
            "remind_at": None, "estimate_minutes": 30, "notes": "",
        }  # fmt: skip
        block = {
            "title": f"Crash block {n}", "start": start.isoformat(),
            "end": (start + dt.timedelta(hours=1)).isoformat(),
            "description": "", "commitment_id": None,
        }  # fmt: skip
        content = [
            {
                "type": "tool_use",
                "id": f"toolu_crash_{n}_a",
                "name": "create_commitment",
                "input": task,
            },
            {
                "type": "tool_use",
                "id": f"toolu_crash_{n}_b",
                "name": "propose_event",
                "input": block,
            },
        ]
        stop = "tool_use"
    else:
        content, stop = [{"type": "text", "text": f"Done #{n}."}], "end_turn"
    return ModelTurn(content=content, stop_reason=stop, model="scripted", usage=Usage(0, 0, 0, 0))


def _verify(user: User, runs: list[int], kills: int) -> dict[str, Any]:
    run_rows = AgentRun.objects.filter(pk__in=runs)
    per_run = {
        "commitments": Counter_of(Commitment.objects.filter(user=user), "source_run"),
        "proposals": Counter_of(ProposedAction.objects.filter(user=user), "run"),
        "tool_calls": Counter_of(ToolCall.objects.filter(run__user=user), "run"),
    }
    expected = {"commitments": 1, "proposals": 1, "tool_calls": 2}
    duplicates = sum(max(0, per_run[k].get(r, 0) - expected[k]) for k in expected for r in runs)
    missing = sum(max(0, expected[k] - per_run[k].get(r, 0)) for k in expected for r in runs)

    proposals = list(ProposedAction.objects.filter(user=user))
    events = [
        LocalEvent.objects.filter(
            user=user, description__endswith=f"[daypilot:{p.tool_use_id}]"
        ).count()
        for p in proposals
    ]
    report = {
        "runs": len(runs),
        "workers killed (kill -9)": kills,
        "runs finished": run_rows.filter(status=Status.DONE).count(),
        "runs failed": run_rows.filter(status=Status.FAILED).count(),
        "duplicate records": duplicates,
        "missing records": missing,
        "calendar events created": sum(events),
        "duplicate calendar events": sum(max(0, e - 1) for e in events),
        "proposals not executed": sum(1 for e in events if e == 0),
        "cost": f"${Decimal(0):.2f} (scripted model)",
    }
    report["passed"] = (
        report["runs finished"] == len(runs)
        and duplicates == missing == 0
        and report["duplicate calendar events"] == report["proposals not executed"] == 0
    )
    return report


def Counter_of(queryset: Any, field: str) -> dict[int, int]:  # noqa: N802 - reads like collections.Counter
    return {row[field]: row["n"] for row in queryset.values(field).annotate(n=Count("id"))}
