"""Agent runs, the tool calls they made, and the actions waiting on the user."""

from decimal import Decimal

from django.conf import settings
from django.db import models


class AgentRun(models.Model):
    """One user message and everything the agent did to answer it.

    `messages` is the full API transcript for the run, appended to after every
    step and never edited, so a crashed run resumes from the last saved step and
    thinking blocks are replayed exactly as the model produced them.

    Attributes:
        steps: Number of saved steps; also the compare-and-set version that
            stops two workers from advancing the same run.
    """

    class Status(models.TextChoices):
        RUNNING = "running"
        DONE = "done"
        FAILED = "failed"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    user_message = models.TextField()
    messages = models.JSONField(default=list)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.RUNNING, db_index=True
    )
    reply = models.TextField(blank=True)
    error = models.TextField(blank=True)
    steps = models.PositiveIntegerField(default=0)
    model = models.CharField(max_length=64)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    cache_read_tokens = models.PositiveIntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=10, decimal_places=6, default=Decimal(0))
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"AgentRun({self.pk}, {self.status})"


class ToolCall(models.Model):
    """Audit log of every tool the agent ran, keyed by the model's tool_use id.

    The unique `tool_use_id` makes tool execution idempotent: a run resumed after
    a crash reuses the stored output instead of running the tool again.
    """

    class Risk(models.TextChoices):
        READ = "read"
        INTERNAL = "internal"
        EXTERNAL = "external"

    run = models.ForeignKey(AgentRun, on_delete=models.CASCADE, related_name="tool_calls")
    tool_use_id = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=64)
    risk = models.CharField(max_length=16, choices=Risk.choices)
    input = models.JSONField()
    output = models.TextField()
    is_error = models.BooleanField(default=False)
    duration_ms = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return f"{self.name}({self.tool_use_id})"


class ProposedAction(models.Model):
    """A side effect outside DayPilot that the agent wants and the user must approve.

    The agent never touches the user's calendar or inbox directly. External tools
    create one of these instead; it runs only after an explicit approval.
    """

    class Kind(models.TextChoices):
        CREATE_EVENT = "create_event"
        MOVE_EVENT = "move_event"
        DELETE_EVENT = "delete_event"
        SEND_EMAIL = "send_email"

    class Status(models.TextChoices):
        PENDING = "pending"
        APPROVED = "approved"
        EXECUTING = "executing"
        EXECUTED = "executed"
        REJECTED = "rejected"
        FAILED = "failed"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    run = models.ForeignKey(AgentRun, on_delete=models.CASCADE, related_name="proposals")
    tool_use_id = models.CharField(max_length=64, unique=True)
    kind = models.CharField(max_length=32, choices=Kind.choices)
    summary = models.CharField(max_length=300)
    payload = models.JSONField()
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    # For emails: the user chose "Save draft" instead of "Send".
    as_draft = models.BooleanField(default=False)
    result = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    executed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return self.summary
