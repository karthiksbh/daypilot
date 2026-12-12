"""Periodic jobs for commitments."""

import logging

from celery import shared_task
from django.db import transaction
from django.utils import timezone

from bot import notify
from planner.models import Commitment

logger = logging.getLogger(__name__)


@shared_task
def dispatch_due_reminders() -> int:
    """Sends every reminder that is due and not yet sent. Runs every minute.

    Rows are claimed with SKIP LOCKED and marked sent in one transaction, and
    messages go out only after it commits, so overlapping beat runs never send
    one reminder twice and no row lock is held during a network call.

    Returns:
        The number of reminders sent.
    """
    with transaction.atomic():
        due = list(
            Commitment.objects.select_for_update(skip_locked=True)
            .select_related("user")
            .filter(
                status=Commitment.Status.OPEN,
                remind_at__lte=timezone.now(),
                reminded_at__isnull=True,
            )[:100]
        )
        for commitment in due:
            commitment.reminded_at = timezone.now()
            transaction.on_commit(
                lambda c=commitment: notify.send(
                    c.user, _reminder_text(c), buttons=notify.reminder_buttons(c.pk)
                ),
                robust=True,
            )
        Commitment.objects.bulk_update(due, ["reminded_at"])
    return len(due)


def _reminder_text(c: Commitment) -> str:
    who = f" ({c.counterparty})" if c.counterparty else ""
    return f"Reminder: {c.title}{who}"
