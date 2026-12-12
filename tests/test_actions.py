"""Moving and deleting events, and email proposals, through the agent and the approval flow."""

import json
from collections.abc import Iterator
from unittest import mock

import pytest
from django.contrib.auth.models import User

from agent import actions, loop
from agent.models import ProposedAction
from calendars.models import LocalEvent
from evals.harness import FakeMailbox, at
from mail import Email
from tests.conftest import NOW, ScriptedModel, text, tool_use

Status = ProposedAction.Status


@pytest.fixture
def mailbox() -> Iterator[FakeMailbox]:
    box = FakeMailbox([
        Email(id="m1", thread_id="t1", sender="Meera <meera@talentco.com>", to="me",
              subject="Interview scheduling", date="", snippet="", body="Two slots please?",
              reply_to="scheduling@talentco.com", message_id="<m1@talentco.com>",
              references="<m0@talentco.com>"),
    ])  # fmt: skip
    with (
        mock.patch("agent.tools.mail_for", return_value=box),
        mock.patch("agent.actions.mail_for", return_value=box),
    ):
        yield box


def _run(user: User, *calls: dict) -> list[dict]:
    """Runs the agent through `calls` and returns the tool results it saw."""
    model = ScriptedModel([*([c] for c in calls), [text("ok")]])
    loop.run_to_completion(loop.start_run(user, "do it", now=NOW).pk, llm=model, now=NOW)
    return [messages[-1]["content"][0] for messages in model.requests[1:]]


def _approve(user: User, action: ProposedAction, *, as_draft: bool = False) -> ProposedAction:
    with mock.patch("agent.tasks.execute_action.delay"):
        actions.decide(user, action.pk, approve=True, as_draft=as_draft)
    result = actions.execute(action.pk)
    assert result is not None
    return result


def test_move_waits_for_approval_and_avoids_conflicts(user: User) -> None:
    gym = LocalEvent.objects.create(user=user, title="Gym", start=at(2, 9), end=at(2, 10))
    LocalEvent.objects.create(user=user, title="Design review", start=at(2, 17), end=at(2, 18))

    clash, overlap_self, ok = _run(
        user,
        tool_use("propose_move_event", event_id=str(gym.pk),
                 new_start=at(2, 17).isoformat(), new_end=at(2, 18).isoformat()),
        tool_use("propose_move_event", event_id=str(gym.pk),
                 new_start=at(2, 9, 30).isoformat(), new_end=at(2, 10, 30).isoformat()),
        tool_use("propose_move_event", event_id=str(gym.pk),
                 new_start=at(2, 16).isoformat(), new_end=at(2, 17).isoformat()),
    )  # fmt: skip

    assert "overlaps ['Design review']" in clash["content"]
    assert "is_error" not in overlap_self  # an event never conflicts with itself
    gym.refresh_from_db()
    assert gym.start == at(2, 9)  # nothing moves before approval

    move = ProposedAction.objects.get(tool_use_id=ok["tool_use_id"])
    assert _approve(user, move).status == Status.EXECUTED
    gym.refresh_from_db()
    assert (gym.start, gym.end) == (at(2, 16), at(2, 17))


def test_delete_runs_after_approval_and_is_safe_to_retry(user: User) -> None:
    review = LocalEvent.objects.create(user=user, title="Review", start=at(1, 15), end=at(1, 16))
    _run(user, tool_use("propose_delete_event", event_id=str(review.pk)))
    action = ProposedAction.objects.get(kind="delete_event")
    assert LocalEvent.objects.filter(pk=review.pk).exists()

    _approve(user, action)
    # A worker died mid-call: deletes are repeatable, so the retry runs and succeeds.
    ProposedAction.objects.filter(pk=action.pk).update(status=Status.EXECUTING)
    retried = actions.execute(action.pk)

    assert retried is not None and retried.status == Status.EXECUTED
    assert not LocalEvent.objects.filter(pk=review.pk).exists()


def test_unknown_event_id_is_a_tool_error(user: User) -> None:
    (result,) = _run(user, tool_use("propose_delete_event", event_id="999"))
    assert result["is_error"] is True
    assert "no event with id 999" in result["content"]


def test_reply_threads_to_the_original_and_uses_reply_to(user: User, mailbox: FakeMailbox) -> None:
    _run(user, tool_use("propose_email", reply_to_message_id="m1", to=None, subject=None,
                        body="Tuesday 11:00 or Wednesday 15:00 work for me."))  # fmt: skip

    payload = ProposedAction.objects.get(kind="send_email").payload
    assert payload["to"] == ["scheduling@talentco.com"]
    assert payload["subject"] == "Re: Interview scheduling"
    assert payload["thread_id"] == "t1"
    assert payload["in_reply_to"] == "<m1@talentco.com>"
    assert payload["references"] == ["<m0@talentco.com>"]
    assert mailbox.delivered == []  # proposing never sends


def test_new_email_needs_valid_recipient_and_subject(user: User, mailbox: FakeMailbox) -> None:
    no_subject, bad_address = _run(
        user,
        tool_use("propose_email", reply_to_message_id=None, to=["a@b.com"], subject=None, body="x"),
        tool_use("propose_email", reply_to_message_id=None, to=["not-an-email"], subject="Hi",
                 body="x"),
    )  # fmt: skip

    assert "needs `to` and `subject`" in no_subject["content"]
    assert "invalid addresses" in bad_address["content"]
    assert not ProposedAction.objects.exists()


def test_email_is_sent_at_most_once(user: User, mailbox: FakeMailbox) -> None:
    _run(user, tool_use("propose_email", reply_to_message_id="m1", to=None, subject=None,
                        body="Sounds good."))  # fmt: skip
    action = ProposedAction.objects.get(kind="send_email")
    with mock.patch("agent.tasks.execute_action.delay"):
        actions.decide(user, action.pk, approve=True)

    # A worker claimed the email and died before recording the result.
    assert actions._claim(action.pk)
    assert actions.execute(action.pk) is None  # the retry must not send a second copy

    assert mailbox.delivered == []
    assert ProposedAction.objects.get(pk=action.pk).status == Status.EXECUTING


def test_save_as_draft(user: User, mailbox: FakeMailbox) -> None:
    _run(user, tool_use("propose_email", reply_to_message_id="m1", to=None, subject=None,
                        body="Draft me."))  # fmt: skip
    action = ProposedAction.objects.get(kind="send_email")

    done = _approve(user, action, as_draft=True)

    assert done.result == {"draft_id": "fake1"}
    ((email, as_draft),) = mailbox.delivered
    assert as_draft is True and email.body == "Draft me."


def test_only_emails_can_be_drafts(user: User) -> None:
    review = LocalEvent.objects.create(user=user, title="Review", start=at(1, 15), end=at(1, 16))
    _run(user, tool_use("propose_delete_event", event_id=str(review.pk)))
    action = ProposedAction.objects.get()

    with pytest.raises(actions.ActionError, match="only emails"):
        actions.decide(user, action.pk, approve=True, as_draft=True)


def test_email_tools_explain_when_gmail_is_not_connected(user: User) -> None:
    (result,) = _run(user, tool_use("search_emails", query="is:unread", limit=10))

    assert result["is_error"] is True
    assert "/connect" in result["content"]


def test_read_email_labels_the_body_untrusted(user: User, mailbox: FakeMailbox) -> None:
    (result,) = _run(user, tool_use("read_email", message_id="m1"))

    assert json.loads(result["content"])["untrusted_body"] == "Two slots please?"
