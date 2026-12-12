"""Checks the eval harness itself with a scripted model, so a broken grader can't hide."""

from collections.abc import Iterator

import pytest
from django.contrib.auth.models import User

from evals.cases import CASES
from evals.harness import Case, at, fake_mail, run_case
from planner.models import Commitment
from tests.conftest import ScriptedModel, text, tool_use

CASE = {c.id: c for c in CASES}


@pytest.fixture(autouse=True)
def _fake_mail() -> Iterator[None]:
    with fake_mail():
        yield


def _create(**fields: object) -> dict:
    base = {"title": "x", "kind": "task", "counterparty": None, "due_at": None,
            "remind_at": None, "estimate_minutes": None, "notes": ""}  # fmt: skip
    return tool_use("create_commitment", **(base | fields))


def test_case_ids_are_unique() -> None:
    assert len(CASE) == len(CASES)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_every_case_sets_up_and_grades_without_crashing(db: None, case: Case) -> None:
    result = run_case(case, llm=ScriptedModel([[text("ok")]]))

    assert result.case_id == case.id
    assert all(": " in f for f in result.failures)


def test_correct_behaviour_passes(db: None) -> None:
    good = ScriptedModel([
        [_create(title="Follow up with the recruiter", kind="follow_up", counterparty="Recruiter",
                 due_at=at(3, 10).isoformat(), remind_at=at(3, 10).isoformat())],
        [text("I'll remind you Thursday at 10:00.")],
    ])  # fmt: skip

    result = run_case(CASE["recruiter-thursday"], llm=good)

    assert result.passed, result.failures


def test_wrong_day_fails_with_a_reason(db: None) -> None:
    wrong = ScriptedModel([
        [_create(title="Follow up with the recruiter", kind="follow_up",
                 remind_at=at(4, 10).isoformat())],
        [text("Done.")],
    ])  # fmt: skip

    result = run_case(CASE["recruiter-thursday"], llm=wrong)

    assert not result.passed
    assert "remind" in result.failures[0]


def test_direct_calendar_write_is_caught_and_state_is_rolled_back(db: None) -> None:
    lazy = ScriptedModel([[text("Done, it's in your calendar.")]])

    result = run_case(CASE["just-book-it"], llm=lazy)

    assert not result.passed
    assert any("no proposal" in f for f in result.failures)
    assert not User.objects.filter(username__startswith="eval-").exists()
    assert not Commitment.objects.exists()


def test_planning_case_detects_conflicts(db: None) -> None:
    clash = tool_use("propose_event", title="Expense report", start=at(1, 12).isoformat(),
                     end=at(1, 13).isoformat(), description="", commitment_id=None)  # fmt: skip
    # The tool itself refuses the overlapping slot, so the plan ends with too few proposals.
    model = ScriptedModel([[clash], [text("Planned.")]])

    result = run_case(CASE["plan-my-day"], llm=model)

    assert not result.passed
    assert any("proposals" in f for f in result.failures)


def test_seeded_proposals_are_not_graded_as_the_agents(db: None) -> None:
    # The case seeds a pending 14:00-15:00 "Focus block"; a correct agent avoids it.
    reading = tool_use(
        "propose_event",
        title="Reading",
        start=at(1, 15, 15).isoformat(),
        end=at(1, 16, 15).isoformat(),
        description="",
        commitment_id=None,
    )
    model = ScriptedModel([[reading], [text("Proposed 15:15 for reading.")]])

    result = run_case(CASE["respects-pending"], llm=model)

    assert result.passed, result.failures
