"""Celery tasks for Telegram."""

from typing import Any

from celery import shared_task

from bot import handlers


@shared_task(acks_late=True)
def process_update(update: dict[str, Any]) -> None:
    """Handles a Telegram update received by the webhook."""
    handlers.handle(update)
