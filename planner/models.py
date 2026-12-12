"""Commitments: the things a user has promised to do, and when to nudge them."""

import datetime as dt

from django.conf import settings
from django.db import models


def default_timezone() -> str:
    """The timezone new users start with, chosen during setup."""
    return settings.DEFAULT_TIMEZONE


class Profile(models.Model):
    """Per-user scheduling preferences.

    Attributes:
        timezone: IANA zone name used to read and display every time.
        workday_start: Earliest local time the agent may schedule work.
        workday_end: Latest local time a scheduled block may end.
        telegram_chat_id: Chat the user talks to DayPilot from, if linked.
    """

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    timezone = models.CharField(max_length=64, default=default_timezone)
    workday_start = models.TimeField(default=dt.time(9, 0))
    workday_end = models.TimeField(default=dt.time(18, 0))
    telegram_chat_id = models.CharField(max_length=64, unique=True, null=True, blank=True)

    def __str__(self) -> str:
        return f"Profile({self.user_id})"


class Commitment(models.Model):
    """A promise the user made: a task, a follow-up owed to someone, or a reminder.

    Follow-ups are first-class because they are what people drop: "reply to the
    recruiter by Thursday" has a counterparty and a deadline, not just a title.
    """

    class Kind(models.TextChoices):
        TASK = "task"
        FOLLOW_UP = "follow_up"
        REMINDER = "reminder"

    class Status(models.TextChoices):
        OPEN = "open"
        DONE = "done"
        DROPPED = "dropped"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    title = models.CharField(max_length=200)
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.TASK)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)
    counterparty = models.CharField(max_length=120, blank=True)
    due_at = models.DateTimeField(null=True, blank=True)
    remind_at = models.DateTimeField(null=True, blank=True)
    reminded_at = models.DateTimeField(null=True, blank=True)
    estimate_minutes = models.PositiveIntegerField(null=True, blank=True)
    notes = models.TextField(blank=True)
    source_run = models.ForeignKey(
        "agent.AgentRun", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["user", "status"]),
            # The reminder sweep filters on these every minute.
            models.Index(fields=["status", "remind_at", "reminded_at"]),
        ]

    def __str__(self) -> str:
        return self.title
