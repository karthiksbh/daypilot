"""Approving, rejecting and executing actions the agent proposed."""

import datetime as dt
import logging
from typing import Final

from django.contrib.auth.models import AbstractBaseUser
from django.db import transaction
from django.utils import timezone

from agent.models import ProposedAction
from calendars.backends import calendar_for
from calendars.slots import Interval
from mail import OutgoingEmail, mail_for

logger = logging.getLogger(__name__)

Kind = ProposedAction.Kind
Status = ProposedAction.Status

# Kinds whose provider call is safe to repeat (it carries an idempotency key or
# sets an absolute state). These may be retried after a crash mid-call. Sending
# email isn't, so an email is sent at most once: a crash mid-send leaves the
# action EXECUTING rather than risk a second copy in someone's inbox.
_REPEATABLE: Final = {Kind.CREATE_EVENT, Kind.MOVE_EVENT, Kind.DELETE_EVENT}


class ActionError(Exception):
    """The action can't move to the requested state."""


def decide(
    user: AbstractBaseUser, action_id: int, *, approve: bool, as_draft: bool = False
) -> ProposedAction:
    """Records the user's decision on a pending action.

    An approved action is queued for execution once the transaction commits.

    Args:
        user: The user deciding; only their own actions are found.
        action_id: The action.
        approve: Approve (True) or reject (False).
        as_draft: For emails, save to drafts instead of sending.

    Raises:
        ProposedAction.DoesNotExist: No such action belongs to `user`.
        ActionError: The action was already decided, or `as_draft` was given
            for something that isn't an email.
    """
    from agent.tasks import execute_action

    with transaction.atomic():
        action = ProposedAction.objects.select_for_update().get(pk=action_id, user=user)
        if action.status != Status.PENDING:
            raise ActionError(f"action is already {action.status}")
        if as_draft and action.kind != Kind.SEND_EMAIL:
            raise ActionError("only emails can be saved as drafts")
        action.status = Status.APPROVED if approve else Status.REJECTED
        action.as_draft = as_draft
        action.decided_at = timezone.now()
        action.save(update_fields=["status", "as_draft", "decided_at"])
        if approve:
            transaction.on_commit(lambda: execute_action.delay(action.pk))
    return action


def execute(action_id: int) -> ProposedAction | None:
    """Runs an approved action against its provider.

    The action is claimed (APPROVED -> EXECUTING) in its own transaction before
    the provider is called, so no row lock is held during the network call and
    only one worker ever performs it. Repeatable kinds may be re-claimed after a
    crash; emails may not (see `_REPEATABLE`).

    Returns:
        The action, now EXECUTED or FAILED; None if it wasn't ready to run.
    """
    if not _claim(action_id):
        return None
    action = ProposedAction.objects.select_related("user").get(pk=action_id)
    try:
        result = _perform(action)
    except Exception as exc:
        logger.exception("[ProposedAction %s] failed", action.pk)
        action.status, action.error = Status.FAILED, str(exc)
    else:
        action.status, action.result = Status.EXECUTED, result
        action.executed_at = timezone.now()
    action.save(update_fields=["status", "result", "error", "executed_at"])
    return action


def _claim(action_id: int) -> bool:
    ready = ProposedAction.objects.filter(pk=action_id, status=Status.APPROVED)
    retry = ProposedAction.objects.filter(
        pk=action_id, status=Status.EXECUTING, kind__in=_REPEATABLE
    )
    claimed = ready.update(status=Status.EXECUTING) or retry.update(status=Status.EXECUTING)
    return bool(claimed)


def _perform(action: ProposedAction) -> dict[str, str]:
    p, user = action.payload, action.user
    match action.kind:
        case Kind.CREATE_EVENT:
            event_id = calendar_for(user).create_event(
                user, title=p["title"], slot=_slot(p), description=p["description"],
                key=action.tool_use_id,
            )  # fmt: skip
            return {"event_id": event_id}
        case Kind.MOVE_EVENT:
            calendar_for(user).move_event(user, p["event_id"], slot=_slot(p))
            return {"event_id": p["event_id"]}
        case Kind.DELETE_EVENT:
            calendar_for(user).delete_event(user, p["event_id"])
            return {"event_id": p["event_id"]}
        case Kind.SEND_EMAIL:
            email = OutgoingEmail(**p)
            provider_id = mail_for(user).deliver(email, as_draft=action.as_draft)
            return {"draft_id" if action.as_draft else "message_id": provider_id}
    raise ValueError(f"unknown action kind {action.kind}")


def _slot(payload: dict[str, str]) -> Interval:
    return Interval(
        dt.datetime.fromisoformat(payload["start"]), dt.datetime.fromisoformat(payload["end"])
    )
