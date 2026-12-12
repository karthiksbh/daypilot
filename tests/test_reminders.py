import datetime as dt
from unittest import mock

from django.contrib.auth.models import User
from django.utils import timezone

from planner.models import Commitment
from planner.tasks import dispatch_due_reminders


def test_due_reminders_are_sent_once(user: User, django_capture_on_commit_callbacks) -> None:
    past = timezone.now() - dt.timedelta(minutes=1)
    Commitment.objects.create(user=user, title="Call mom", remind_at=past)
    Commitment.objects.create(
        user=user, title="Later", remind_at=timezone.now() + dt.timedelta(hours=1)
    )
    Commitment.objects.create(user=user, title="Done", remind_at=past, status="done")

    with mock.patch("bot.notify.send") as send:
        with django_capture_on_commit_callbacks(execute=True):
            assert dispatch_due_reminders() == 1
        with django_capture_on_commit_callbacks(execute=True):
            assert dispatch_due_reminders() == 0

    send.assert_called_once()
    assert send.call_args.args == (user, "Reminder: Call mom")
    assert [b.label for b in send.call_args.kwargs["buttons"]] == ["Done", "Snooze 1h"]
