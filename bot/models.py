"""Bookkeeping for Telegram updates."""

from django.db import models


class ProcessedUpdate(models.Model):
    """A Telegram update already handled.

    Telegram redelivers an update until the webhook answers 200, and Celery may
    run a task twice, so each update id is claimed here before it is acted on.
    """

    update_id = models.BigIntegerField(primary_key=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return str(self.update_id)
