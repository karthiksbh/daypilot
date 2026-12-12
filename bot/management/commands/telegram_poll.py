"""Receives Telegram updates by long polling, so DayPilot works without a public URL."""

import time
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from bot import client, handlers
from bot.client import BotError


class Command(BaseCommand):
    help = "Poll Telegram for updates. Agent runs still need a Celery worker."

    def handle(self, *args: Any, **options: Any) -> None:
        if not settings.TELEGRAM_BOT_TOKEN:
            raise CommandError("TELEGRAM_BOT_TOKEN is empty; run ./daypilot setup")
        if settings.TELEGRAM_MODE == "webhook":  # polling would delete the webhook
            raise CommandError("TELEGRAM_MODE is webhook; run ./daypilot polling to switch back")
        client.call("deleteWebhook", {})  # polling and a webhook can't be active together
        handlers.publish_commands()
        me = client.call("getMe", {})
        self.stdout.write(f"Polling as @{me['username']}. Ctrl+C to stop.")
        offset = 0
        while True:
            try:
                updates = client.call(
                    "getUpdates",
                    {
                        "offset": offset,
                        "timeout": 30,
                        "allowed_updates": ["message", "callback_query"],
                    },
                    timeout=40,
                )
            except BotError as exc:
                self.stderr.write(f"poll failed, retrying in 5s: {exc}")
                time.sleep(5)  # don't hammer Telegram while the network is down
                continue
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    handlers.handle(update)
                except Exception as exc:  # keep polling; one bad update shouldn't stop the bot
                    self.stderr.write(f"update {update['update_id']} failed: {exc!r}")
