"""The daily spend cap, concurrent tool execution, and the stats report."""

import datetime as dt
import io
from decimal import Decimal
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command

from agent import budget, loop
from agent.models import AgentRun, ToolCall
from planner.models import Commitment
from tests.conftest import IST, NOW, ScriptedModel, text, tool_use


def _spend(user: User, usd: str, at: dt.datetime) -> None:
    run = AgentRun.objects.create(user=user, user_message="x", model="m", cost_usd=Decimal(usd))
    AgentRun.objects.filter(pk=run.pk).update(created_at=at)


def test_spend_counts_from_local_midnight(user: User, settings) -> None:
    settings.DAILY_SPEND_LIMIT_USD = 1.0
    _spend(user, "0.70", NOW - dt.timedelta(hours=2))  # today, 08:00 IST
    _spend(user, "5.00", dt.datetime(2026, 11, 30, 23, 0, tzinfo=IST))  # yesterday

    assert budget.spent_today(user, now=NOW) == Decimal("0.70")
    assert not budget.over_limit(user, now=NOW)

    _spend(user, "0.30", NOW - dt.timedelta(minutes=5))
    assert budget.over_limit(user, now=NOW)


def test_zero_means_no_limit(user: User, settings) -> None:
    settings.DAILY_SPEND_LIMIT_USD = 0
    _spend(user, "99", NOW)

    assert budget.daily_limit() is None
    assert not budget.over_limit(user, now=NOW)


def test_over_limit_message_is_refused_without_a_run(user: User, settings) -> None:
    from bot import handlers

    settings.DAILY_SPEND_LIMIT_USD = 0.5
    settings.TELEGRAM_ALLOWED_USER_IDS = [77]
    user.profile.telegram_chat_id = "77"
    user.profile.save()
    _spend(user, "0.60", dt.datetime.now(IST))
    update = {
        "update_id": 1,
        "message": {
            "from": {"id": 77},
            "chat": {"id": 77, "type": "private"},
            "text": "plan my day",
        },
    }

    with (
        mock.patch("bot.handlers.client.send_message") as send,
        mock.patch("bot.handlers.advance_run.delay") as dispatch,
    ):
        handlers.handle(update)

    assert "today's limit of $0.50" in send.call_args.args[1]
    dispatch.assert_not_called()
    assert AgentRun.objects.filter(user=user).count() == 1  # only the seeded spend


def test_a_tool_run_concurrently_by_another_worker_is_reused(user: User) -> None:
    call = tool_use(
        "create_commitment",
        title="Call the bank",
        kind="task",
        counterparty=None,
        due_at=None,
        remind_at=None,
        estimate_minutes=None,
        notes="",
    )
    model = ScriptedModel([[call], [text("Done.")]])
    run = loop.start_run(user, "remind me to call the bank", now=NOW)
    assert loop.step(run.pk, llm=model, now=NOW)  # the model asked for the tool
    # Another worker runs the same tool call and commits first...
    loop._execute(AgentRun.objects.get(pk=run.pk), call, NOW)
    # ...just after our "has it run yet?" check saw nothing.
    real_filter = ToolCall.objects.filter
    stale_check = iter([mock.Mock(first=lambda: None)])

    def racing_filter(**kwargs: object) -> object:
        return next(stale_check, None) or real_filter(**kwargs)

    with mock.patch.object(ToolCall.objects, "filter", side_effect=racing_filter):
        assert loop.step(run.pk, llm=model, now=NOW)  # no IntegrityError escapes
    run = loop.run_to_completion(run.pk, llm=model, now=NOW)

    assert run.status == AgentRun.Status.DONE
    assert Commitment.objects.filter(user=user).count() == 1  # our duplicate was rolled back


@pytest.mark.django_db
def test_stats_report(user: User) -> None:
    run = AgentRun.objects.create(
        user=user, user_message="x", model="m", status="done", steps=3, cost_usd=Decimal("0.01")
    )
    AgentRun.objects.filter(pk=run.pk).update(finished_at=run.created_at + dt.timedelta(seconds=4))
    Commitment.objects.create(user=user, title="t", status="done")
    out = io.StringIO()

    call_command("stats", "--days", "7", stdout=out)

    report = out.getvalue()
    assert "success rate                       100%" in report
    assert "per message                        $0.0100" in report
    assert "response time p50 / p90            4.0s / 4.0s" in report
