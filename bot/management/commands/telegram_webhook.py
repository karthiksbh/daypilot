"""Points the Telegram bot at this server's webhook."""

from argparse import ArgumentParser
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from bot import client, handlers


class Command(BaseCommand):
    help = "Register the webhook, e.g. telegram_webhook https://daypilot.example.com"

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument(
            "base_url", nargs="?", help="Public https URL of this server (default PUBLIC_BASE_URL)"
        )

    def handle(self, *args: Any, base_url: str | None, **options: Any) -> None:
        base_url = base_url or settings.PUBLIC_BASE_URL
        if not base_url.startswith("https://"):
            raise CommandError("Telegram only calls https webhooks")
        if not settings.TELEGRAM_WEBHOOK_SECRET:
            raise CommandError("set TELEGRAM_WEBHOOK_SECRET first")
        url = base_url.rstrip("/") + "/telegram/webhook"
        client.call(
            "setWebhook",
            {
                "url": url,
                "secret_token": settings.TELEGRAM_WEBHOOK_SECRET,
                "allowed_updates": ["message", "callback_query"],
            },
        )
        handlers.publish_commands()
        self.stdout.write(f"Webhook set to {url}")
