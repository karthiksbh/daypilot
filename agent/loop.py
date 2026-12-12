"""Runs the agent one saved step at a time, so a crashed worker resumes cleanly.

A run alternates two kinds of step, each persisted before the next begins:

1. Model step: send the transcript, append the assistant turn.
2. Tool step: run every tool_use in that turn, append the results.

Tool calls are recorded under the model's tool_use id inside the same
transaction as their side effects, so replaying a step after a crash reuses
the stored result instead of acting twice.
"""

import datetime as dt
import logging
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from agent.llm import ModelFn, ModelTurn, call_model
from agent.models import AgentRun, ToolCall
from agent.tools import TOOLS, ToolContext, ToolError, tool_schemas
from planner.models import Profile

logger = logging.getLogger(__name__)

SYSTEM_PROMPT: Final = (Path(__file__).parent / "prompts" / "system.md").read_text()
_HISTORY_RUNS: Final = 4


def start_run(user: AbstractBaseUser, text: str, *, now: dt.datetime | None = None) -> AgentRun:
    """Creates a run for a new user message. The caller dispatches it.

    Earlier exchanges are included as plain text so the agent can resolve
    references like "move it to 5pm" without replaying old tool calls.
    """
    profile, _ = Profile.objects.get_or_create(user=user)
    now = now or timezone.now()
    messages: list[dict[str, Any]] = []
    previous = AgentRun.objects.filter(user=user, status=AgentRun.Status.DONE).order_by("-pk")
    for past in reversed(previous[:_HISTORY_RUNS]):
        messages += [
            {"role": "user", "content": past.user_message},
            {"role": "assistant", "content": past.reply},
        ]
    messages.append({"role": "user", "content": _with_context(text, profile, now)})
    return AgentRun.objects.create(
        user=user, user_message=text, messages=messages, model=settings.AGENT_MODEL
    )


def step(run_id: int, *, llm: ModelFn = call_model, now: dt.datetime | None = None) -> bool:
    """Advances a run by one step.

    Args:
        run_id: The run to advance.
        llm: The model call; evals pass a scripted one.
        now: The current time; evals freeze it.

    Returns:
        True if the run needs another step.
    """
    run = AgentRun.objects.select_related("user").get(pk=run_id)
    if run.status != AgentRun.Status.RUNNING:
        return False
    if run.steps >= settings.AGENT_MAX_STEPS:
        _finish(run, status=AgentRun.Status.FAILED, error="step limit reached")
        return False
    now = now or timezone.now()
    last = run.messages[-1]
    if last["role"] == "assistant":
        results = [_run_tool(run, block, now) for block in _tool_uses(last)]
        return _append(run, {"role": "user", "content": results})
    return _model_step(run, llm)


def run_to_completion(
    run_id: int, *, llm: ModelFn = call_model, now: dt.datetime | None = None
) -> AgentRun:
    """Steps a run until it stops. For evals and tests; workers step via Celery."""
    while step(run_id, llm=llm, now=now):
        pass
    return AgentRun.objects.get(pk=run_id)


def _model_step(run: AgentRun, llm: ModelFn) -> bool:
    turn = llm(system=SYSTEM_PROMPT, messages=run.messages, tools=tool_schemas())
    _record_usage(run, turn)
    if turn.stop_reason == "refusal":
        _finish(
            run,
            status=AgentRun.Status.FAILED,
            error="model declined the request",
            reply="Sorry, I can't help with that one.",
        )
        return False
    if turn.stop_reason == "max_tokens":
        _finish(run, status=AgentRun.Status.FAILED, error="response hit max_tokens")
        return False
    message = {"role": "assistant", "content": turn.content}
    if turn.stop_reason == "tool_use" and _tool_uses(message):
        return _append(run, message)
    reply = "\n".join(b["text"] for b in turn.content if b["type"] == "text").strip()
    if _append(run, message):
        _finish(run, status=AgentRun.Status.DONE, reply=reply)
    return False


def _run_tool(run: AgentRun, block: dict[str, Any], now: dt.datetime) -> dict[str, Any]:
    """Runs one tool_use block, or returns its stored result if it already ran."""
    done = ToolCall.objects.filter(tool_use_id=block["id"]).first()
    if done is None:
        try:
            done = _execute(run, block, now)
        except IntegrityError:
            # Another worker ran this same tool call concurrently and committed first
            # (unique tool_use_id). Our transaction, side effects included, rolled
            # back; use their result instead of failing the run.
            done = ToolCall.objects.filter(tool_use_id=block["id"]).first()
            if done is None:
                raise
            logger.info("[AgentRun %s] %s already run by another worker", run.pk, block["name"])
    result: dict[str, Any] = {
        "type": "tool_result",
        "tool_use_id": block["id"],
        "content": done.output,
    }
    if done.is_error:
        result["is_error"] = True
    return result


def _execute(run: AgentRun, block: dict[str, Any], now: dt.datetime) -> ToolCall:
    tool = TOOLS.get(block["name"])
    started = time.monotonic()
    with transaction.atomic():
        try:
            if tool is None:
                raise ToolError(f"unknown tool {block['name']}")
            ctx = ToolContext(
                user=run.user,
                profile=Profile.objects.get(user=run.user),
                run=run,
                tool_use_id=block["id"],
                now=now,
            )
            # A failing write tool rolls back its half-done changes but keeps the audit
            # row. Read tools get no savepoint: they change nothing except provider
            # bookkeeping (a refreshed token, a revoked connection) that must persist.
            savepoint = transaction.atomic() if tool.risk != ToolCall.Risk.READ else nullcontext()
            with savepoint:
                output, is_error = tool.run(ctx, block["input"]), False
        except ToolError as exc:
            output, is_error = f"Error: {exc}", True
        logger.info("[AgentRun %s] %s error=%s", run.pk, block["name"], is_error)
        return ToolCall.objects.create(
            run=run,
            tool_use_id=block["id"],
            name=block["name"],
            risk=tool.risk if tool else ToolCall.Risk.READ,
            input=block["input"],
            output=output,
            is_error=is_error,
            duration_ms=int((time.monotonic() - started) * 1000),
        )


def _append(run: AgentRun, message: dict[str, Any]) -> bool:
    """Appends one message if no other worker has advanced the run meanwhile.

    Returns:
        True if this worker saved the step and should continue.
    """
    messages = [*run.messages, message]
    saved = AgentRun.objects.filter(pk=run.pk, steps=run.steps).update(
        messages=messages, steps=F("steps") + 1
    )
    if not saved:
        logger.warning("[AgentRun %s] step %s already saved by another worker", run.pk, run.steps)
        return False
    run.messages, run.steps = messages, run.steps + 1
    return True


def _record_usage(run: AgentRun, turn: ModelTurn) -> None:
    u = turn.usage
    AgentRun.objects.filter(pk=run.pk).update(
        model=turn.model,
        input_tokens=F("input_tokens") + u.input_tokens + u.cache_write_tokens,
        output_tokens=F("output_tokens") + u.output_tokens,
        cache_read_tokens=F("cache_read_tokens") + u.cache_read_tokens,
        cost_usd=F("cost_usd") + u.cost(turn.model),
    )


def _finish(run: AgentRun, *, status: AgentRun.Status, reply: str = "", error: str = "") -> None:
    AgentRun.objects.filter(pk=run.pk, status=AgentRun.Status.RUNNING).update(
        status=status, reply=reply, error=error, finished_at=timezone.now()
    )
    if error:
        logger.warning("[AgentRun %s] failed: %s", run.pk, error)


def _tool_uses(message: dict[str, Any]) -> list[dict[str, Any]]:
    content = message["content"]
    return [b for b in content if b["type"] == "tool_use"] if isinstance(content, list) else []


def _with_context(text: str, profile: Profile, now: dt.datetime) -> str:
    local = now.astimezone(ZoneInfo(profile.timezone))
    hours = f"{profile.workday_start:%H:%M}-{profile.workday_end:%H:%M}"
    return (
        f"[Now: {local:%A %Y-%m-%d %H:%M} ({profile.timezone}, UTC{local:%z}). "
        f"Working hours {hours}.]\n\n{text}"
    )
