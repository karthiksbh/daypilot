"""Sends DayPilot's messages to the user over Telegram."""

import logging
from collections.abc import Sequence

from django.contrib.auth.models import AbstractBaseUser
from django.utils import timezone

from agent.models import AgentRun, ProposedAction
from bot import client
from bot.client import BotError, Button
from planner.models import Profile

logger = logging.getLogger(__name__)


def send(user: AbstractBaseUser, text: str, *, buttons: Sequence[Button] = ()) -> bool:
    """Messages the user on Telegram.

    Returns:
        False if the user has no linked chat or Telegram could not be reached;
        the caller decides whether that matters.
    """
    chat_id = Profile.objects.filter(user=user).values_list("telegram_chat_id", flat=True).first()
    if not chat_id:
        logger.info("user %s has no Telegram chat; dropped: %s", user.pk, text[:80])
        return False
    try:
        client.send_message(chat_id, text, buttons=buttons)
    except BotError:
        logger.exception("Telegram send failed for user %s", user.pk)
        return False
    return True


def deliver_run(run_id: int) -> None:
    """Sends a finished run's reply, then one approval prompt per proposed action.

    Claims the run with a conditional update first, so a redelivered task never
    sends the reply twice.
    """
    claimed = AgentRun.objects.filter(
        pk=run_id,
        delivered_at__isnull=True,
        status__in=[AgentRun.Status.DONE, AgentRun.Status.FAILED],
    ).update(delivered_at=timezone.now())
    if not claimed:
        return
    run = AgentRun.objects.select_related("user").get(pk=run_id)
    if run.status == AgentRun.Status.FAILED and not run.reply:
        send(run.user, "Sorry, something went wrong on my side. Please try again.")
    elif run.reply:
        send(run.user, run.reply)
    for action in run.proposals.filter(status=ProposedAction.Status.PENDING).order_by("pk"):
        send(run.user, approval_prompt(action), buttons=approval_buttons(action))


def approval_prompt(action: ProposedAction) -> str:
    """The text shown above an action's buttons."""
    Kind = ProposedAction.Kind
    match action.kind:
        case Kind.MOVE_EVENT:
            return f"Move this event?\n{action.summary}"
        case Kind.DELETE_EVENT:
            return f"Delete this event?\n{action.summary}"
        case Kind.SEND_EMAIL:
            p = action.payload
            to = ", ".join(p["to"])
            return f"Send this email?\nTo: {to}\nSubject: {p['subject']}\n\n{p['body']}"
    return f"Add to your calendar?\n{action.summary}"


def approval_buttons(action: ProposedAction) -> list[Button]:
    """Buttons for a pending action: yes (y), no (n), and for emails, save as draft (d)."""
    pk = action.pk
    match action.kind:
        case ProposedAction.Kind.DELETE_EVENT:
            return [Button("Delete", f"a:{pk}:y"), Button("Keep", f"a:{pk}:n")]
        case ProposedAction.Kind.SEND_EMAIL:
            return [
                Button("Send", f"a:{pk}:y"),
                Button("Save draft", f"a:{pk}:d"),
                Button("Discard", f"a:{pk}:n"),
            ]
    return [Button("Approve", f"a:{pk}:y"), Button("Reject", f"a:{pk}:n")]


def action_result(action: ProposedAction) -> str:
    """What to tell the user after an approved action ran."""
    if action.status != ProposedAction.Status.EXECUTED:
        return f"That didn't work: {action.summary}\n({action.error})"
    done = {
        ProposedAction.Kind.CREATE_EVENT: "Added to your calendar",
        ProposedAction.Kind.MOVE_EVENT: "Moved",
        ProposedAction.Kind.DELETE_EVENT: "Deleted",
        ProposedAction.Kind.SEND_EMAIL: "Saved to your Gmail drafts" if action.as_draft else "Sent",
    }[ProposedAction.Kind(action.kind)]
    return f"{done}: {action.summary}"


def reminder_buttons(commitment_id: int) -> list[Button]:
    """Done and Snooze buttons for a reminder."""
    return [
        Button("Done", f"c:{commitment_id}:done"),
        Button("Snooze 1h", f"c:{commitment_id}:snooze"),
    ]
