import datetime as dt
import json
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.test import Client

from agent import actions, loop
from agent.models import AgentRun, ProposedAction, ToolCall
from agent.tools import tool_schemas
from calendars.models import LocalEvent
from planner.models import Commitment
from tests.conftest import IST, NOW, ScriptedModel, text, tool_use

THURSDAY_10 = dt.datetime(2026, 12, 3, 10, 0, tzinfo=IST).isoformat()


def follow_up_call() -> dict:
    return tool_use(
        "create_commitment",
        title="Follow up with recruiter",
        kind="follow_up",
        counterparty="Recruiter",
        due_at=THURSDAY_10,
        remind_at=THURSDAY_10,
        estimate_minutes=None,
        notes="",
    )


def test_run_creates_commitment_and_finishes(user: User) -> None:
    model = ScriptedModel([[follow_up_call()], [text("Done, I'll remind you Thursday 10:00.")]])
    run = loop.start_run(user, "Remind me to follow up with the recruiter on Thursday", now=NOW)

    run = loop.run_to_completion(run.pk, llm=model, now=NOW)

    assert run.status == AgentRun.Status.DONE
    assert run.reply.startswith("Done")
    commitment = Commitment.objects.get(user=user)
    assert commitment.kind == "follow_up"
    assert commitment.source_run_id == run.pk
    assert ToolCall.objects.get(run=run).risk == ToolCall.Risk.INTERNAL
    assert run.cost_usd > 0
    # The first request carries the current time so relative dates resolve.
    assert "[Now: Tuesday 2026-12-01 10:00" in model.requests[0][-1]["content"]


def test_crash_after_tool_ran_does_not_repeat_it(user: User) -> None:
    model = ScriptedModel([[follow_up_call()], [text("Done.")]])
    run = loop.start_run(user, "Remind me Thursday", now=NOW)
    assert loop.step(run.pk, llm=model, now=NOW)  # model step

    # The worker dies after the tool committed but before the step was saved.
    with (
        mock.patch.object(loop, "_append", side_effect=RuntimeError("worker killed")),
        pytest.raises(RuntimeError),
    ):
        loop.step(run.pk, llm=model, now=NOW)

    run = loop.run_to_completion(run.pk, llm=model, now=NOW)

    assert run.status == AgentRun.Status.DONE
    assert Commitment.objects.filter(user=user).count() == 1


def test_stale_worker_cannot_overwrite_a_saved_step(user: User) -> None:
    run = loop.start_run(user, "hi", now=NOW)
    stale = AgentRun.objects.get(pk=run.pk)
    assert loop._append(run, {"role": "assistant", "content": [text("first")]})

    assert not loop._append(stale, {"role": "assistant", "content": [text("second")]})
    assert AgentRun.objects.get(pk=run.pk).messages[-1]["content"][0]["text"] == "first"


def test_tool_error_is_returned_to_the_model(user: User) -> None:
    past = dt.datetime(2026, 11, 30, 9, 0, tzinfo=IST).isoformat()
    bad = tool_use(
        "create_commitment",
        title="x",
        kind="reminder",
        counterparty=None,
        due_at=None,
        remind_at=past,
        estimate_minutes=None,
        notes="",
    )
    model = ScriptedModel([[bad], [text("Sorry, that time has passed.")]])
    run = loop.start_run(user, "remind me yesterday", now=NOW)

    loop.run_to_completion(run.pk, llm=model, now=NOW)

    result = model.requests[1][-1]["content"][0]
    assert result["is_error"] is True
    assert "in the past" in result["content"]
    assert not Commitment.objects.exists()


def test_proposed_event_waits_for_approval_then_runs_once(user: User) -> None:
    start = dt.datetime(2026, 12, 1, 14, 0, tzinfo=IST)
    propose = tool_use(
        "propose_event",
        title="Prep system design",
        start=start.isoformat(),
        end=(start + dt.timedelta(hours=2)).isoformat(),
        description="",
        commitment_id=None,
    )
    model = ScriptedModel([[propose], [text("Proposed 14:00-16:00, waiting for approval.")]])
    run = loop.start_run(user, "block time for interview prep", now=NOW)
    loop.run_to_completion(run.pk, llm=model, now=NOW)

    action = ProposedAction.objects.get(user=user)
    assert action.status == ProposedAction.Status.PENDING
    assert not LocalEvent.objects.exists()

    with mock.patch("agent.tasks.execute_action.delay"):
        actions.decide(user, action.pk, approve=True)
    actions.execute(action.pk)
    action.refresh_from_db()
    action.status = ProposedAction.Status.APPROVED  # simulate a redelivered task
    action.save()
    actions.execute(action.pk)

    assert LocalEvent.objects.filter(user=user).count() == 1
    with pytest.raises(actions.ActionError):
        actions.decide(user, action.pk, approve=False)


def test_overlapping_proposal_is_rejected(user: User) -> None:
    start = dt.datetime(2026, 12, 1, 14, 0, tzinfo=IST)
    LocalEvent.objects.create(
        user=user, title="Standup", start=start, end=start + dt.timedelta(minutes=30)
    )
    propose = tool_use(
        "propose_event",
        title="Deep work",
        start=start.isoformat(),
        end=(start + dt.timedelta(hours=1)).isoformat(),
        description="",
        commitment_id=None,
    )
    model = ScriptedModel([[propose], [text("ok")]])
    run = loop.start_run(user, "deep work at 2", now=NOW)

    loop.run_to_completion(run.pk, llm=model, now=NOW)

    assert "overlaps ['Standup']" in model.requests[1][-1]["content"][0]["content"]
    assert not ProposedAction.objects.exists()


def test_free_slots_treat_pending_proposals_as_busy(user: User) -> None:
    start = dt.datetime(2026, 12, 1, 10, 30, tzinfo=IST)
    first = tool_use(
        "propose_event",
        title="A",
        start=start.isoformat(),
        end=(start + dt.timedelta(hours=1)).isoformat(),
        description="",
        commitment_id=None,
    )
    slots = tool_use(
        "find_free_slots",
        duration_minutes=60,
        window_start=NOW.isoformat(),
        window_end=(NOW + dt.timedelta(hours=8)).isoformat(),
        earliest=None,
        latest=None,
    )
    model = ScriptedModel([[first], [slots], [text("ok")]])
    run = loop.start_run(user, "plan", now=NOW)

    loop.run_to_completion(run.pk, llm=model, now=NOW)

    found = json.loads(model.requests[2][-1]["content"][0]["content"])["slots"]
    # 10:30-11:30 is proposed; with the 10-minute buffer the next hour starts at 11:45.
    assert found[0]["start"] == "2026-12-01T11:45+05:30"


def test_step_limit_fails_the_run(user: User, settings) -> None:
    settings.AGENT_MAX_STEPS = 2
    looping = ScriptedModel([[tool_use("list_commitments", status="open")]] * 5)
    run = loop.start_run(user, "loop forever", now=NOW)

    run = loop.run_to_completion(run.pk, llm=looping, now=NOW)

    assert run.status == AgentRun.Status.FAILED
    assert run.error == "step limit reached"


def test_tool_schemas_are_strict() -> None:
    for schema in tool_schemas():
        params = schema["input_schema"]
        assert params["additionalProperties"] is False
        assert set(params["required"]) == set(params["properties"]), schema["name"]


def test_users_cannot_decide_each_others_actions(user: User) -> None:
    other = User.objects.create_user("ravi", password="pw")
    run = AgentRun.objects.create(user=user, user_message="x", model="m")
    action = ProposedAction.objects.create(
        user=user, run=run, tool_use_id="t1", kind="create_event", summary="s", payload={}
    )
    client = Client()
    client.force_login(other)

    response = client.post(f"/api/actions/{action.pk}/approve")

    assert response.status_code == 404
    action.refresh_from_db()
    assert action.status == ProposedAction.Status.PENDING


def test_free_slots_can_be_limited_to_part_of_the_day(user: User) -> None:
    def find(earliest: str | None, latest: str | None) -> dict:
        call = tool_use(
            "find_free_slots",
            duration_minutes=90,
            window_start=NOW.isoformat(),
            window_end=(NOW + dt.timedelta(days=2)).isoformat(),
            earliest=earliest,
            latest=latest,
        )
        model = ScriptedModel([[call], [text("ok")]])
        loop.run_to_completion(loop.start_run(user, "find", now=NOW).pk, llm=model, now=NOW)
        return model.requests[1][-1]["content"][0]

    mornings = json.loads(find(None, "12:00")["content"])["slots"]
    afternoons = json.loads(find("14:00", None)["content"])["slots"]
    impossible = find("19:00", None)  # after working hours end at 18:00

    assert mornings and all(s["end"][11:16] <= "12:00" for s in mornings)
    assert afternoons and all(s["start"][11:16] >= "14:00" for s in afternoons)
    assert impossible["is_error"] is True
    assert "inside working hours" in impossible["content"]


def test_tool_schemas_stay_within_the_apis_nullable_limit() -> None:
    # The Messages API rejects every request (400) if all tools together have more than
    # 16 parameters with union types, i.e. nullable ones. Found by the evals, not here.
    unions = [
        f"{schema['name']}.{name}"
        for schema in tool_schemas()
        for name, prop in schema["input_schema"]["properties"].items()
        if "anyOf" in prop or isinstance(prop.get("type"), list)
    ]
    assert len(unions) <= 16, unions
