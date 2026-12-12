"""Checks every piece DayPilot depends on and says how to fix what's broken."""

from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

import anthropic
from cryptography.fernet import Fernet
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from bot import client as telegram
from calendars import google
from calendars.models import GoogleCredential
from config.celery import app
from providers import ProviderError

type Check = tuple[str, Callable[[], str]]  # (name, run) where run returns a detail or raises


class Problem(Exception):
    """A failed check; the message says how to fix it."""


class Command(BaseCommand):
    help = "Check that DayPilot is set up and every service is reachable."

    def handle(self, *args: Any, **options: Any) -> None:
        failed = 0
        for name, run in _CHECKS:
            try:
                detail = run()
            except Exception as exc:  # each check reports its own failure
                failed += 1
                self.stdout.write(f"{self.style.ERROR('✗')} {name}: {exc}")
            else:
                self.stdout.write(f"{self.style.SUCCESS('✓')} {name}: {detail}")
        summary = "All good." if not failed else f"{failed} problem(s) found."
        self.stdout.write(f"\n{summary}")
        if failed:
            raise SystemExit(1)


def _database() -> str:
    connection.ensure_connection()
    pending = MigrationExecutor(connection).migration_plan(
        MigrationExecutor(connection).loader.graph.leaf_nodes()
    )
    if pending:
        raise Problem(f"{len(pending)} migrations not applied; run ./daypilot start")
    return "connected, up to date"


def _workers() -> str:
    replies = app.control.ping(timeout=3)
    if not replies:
        raise Problem("no Celery worker answered; check ./daypilot logs worker")
    return f"{len(replies)} worker(s) running"


def _anthropic() -> str:
    if not settings.ANTHROPIC_API_KEY:
        raise Problem("ANTHROPIC_API_KEY is empty; run ./daypilot setup")
    try:
        anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY, max_retries=1).models.list(limit=1)
    except anthropic.AuthenticationError as exc:
        raise Problem("the API key was rejected; run ./daypilot setup") from exc
    return f"key works, model {settings.AGENT_MODEL}"


def _telegram() -> str:
    if not settings.TELEGRAM_BOT_TOKEN:
        raise Problem("TELEGRAM_BOT_TOKEN is empty; run ./daypilot setup")
    me = telegram.call("getMe", {})
    if not settings.TELEGRAM_ALLOWED_USER_IDS:
        raise Problem(f"@{me['username']} works, but nobody is allowed to use it; run setup")
    detail = f"@{me['username']}, {len(settings.TELEGRAM_ALLOWED_USER_IDS)} allowed user(s)"
    if settings.TELEGRAM_MODE != "webhook":
        return f"{detail}, polling"
    info = telegram.call("getWebhookInfo", {})
    expected = settings.PUBLIC_BASE_URL.rstrip("/") + "/telegram/webhook"
    if info.get("url") != expected:
        raise Problem(
            f"webhook is {info.get('url') or 'not set'}, expected {expected}; "
            "run ./daypilot webhook " + settings.PUBLIC_BASE_URL
        )
    if error := info.get("last_error_message"):
        raise Problem(f"Telegram can't reach {expected}: {error}; check your HTTPS proxy")
    return f"{detail}, webhook at {expected}"


def _timezone() -> str:
    ZoneInfo(settings.DEFAULT_TIMEZONE)
    return settings.DEFAULT_TIMEZONE


def _google() -> str:
    if not settings.GOOGLE_CLIENT_ID:
        return "not configured (optional; uses the built-in calendar)"
    Fernet(settings.TOKEN_ENCRYPTION_KEY)  # raises if the key is missing or malformed
    # Counting rows isn't enough: Google expires tokens on its side (after 7 days for apps
    # in Testing mode), so ask it. A rejected token is marked revoked and counted below.
    for credential in GoogleCredential.objects.filter(revoked_at__isnull=True):
        try:
            google.GoogleSession(credential).verify()
        except ProviderError:
            if credential.revoked_at is None:
                raise  # not a revocation: Google is unreachable or the client is misconfigured
    accounts = GoogleCredential.objects.filter(revoked_at__isnull=True).count()
    revoked = GoogleCredential.objects.filter(revoked_at__isnull=False).count()
    detail = f"configured, {accounts} account(s) connected"
    if revoked:
        raise Problem(f"{detail}, {revoked} revoked: those users should send /connect again")
    return detail


_CHECKS: list[Check] = [
    ("Database", _database),
    ("Workers", _workers),
    ("Claude", _anthropic),
    ("Telegram", _telegram),
    ("Timezone", _timezone),
    ("Google", _google),
]
