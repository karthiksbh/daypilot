"""Turns Telegram updates into agent runs and button decisions."""

import datetime as dt
import logging
import re
from typing import Any, Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.utils import timezone

from agent import actions, budget, loop
from agent.models import ProposedAction
from agent.tasks import advance_run
from bot import client
from bot.client import BotError
from bot.models import ProcessedUpdate
from calendars import google
from planner.models import Commitment, Profile

logger = logging.getLogger(__name__)

_SNOOZE: Final = dt.timedelta(hours=1)
_HELP: Final = (
    "I'm DayPilot. Tell me what you've committed to and I'll keep track of it, "
    "remind you, plan time for it, and draft your emails.\n\n"
    "Try:\n"
    '• "Remind me to follow up with the recruiter on Thursday"\n'
    '• "Plan my day"\n'
    '• "Move my gym session tomorrow to 5pm"\n'
    '• "Reply to Meera\'s email with two slots that work for me"\n\n'
    "Commands:\n{commands}\n\n"
    "I never change your calendar or send an email without your approval."
)
# Shown in Telegram's command menu (see publish_commands) and in /help.
COMMANDS: Final = {
    "today": "Your open commitments",
    "connect": "Link Google Calendar and Gmail",
    "disconnect": "Unlink Google",
    "settings": "Your timezone and working hours",
    "timezone": "Set your timezone, e.g. /timezone Europe/Berlin",
    "hours": "Set working hours, e.g. /hours 9-18",
    "help": "What I can do",
}


def publish_commands() -> None:
    """Sets the command menu next to Telegram's text box."""
    commands = [{"command": c, "description": d} for c, d in COMMANDS.items()]
    client.call("setMyCommands", {"commands": commands})


def handle(update: dict[str, Any]) -> None:
    """Handles one Telegram update at most once."""
    if not _claim(update["update_id"]):
        return
    if callback := update.get("callback_query"):
        _on_button(callback)
    elif (message := update.get("message")) and message["chat"]["type"] == "private":
        _on_message(message)


def _claim(update_id: int) -> bool:
    try:
        with transaction.atomic():
            ProcessedUpdate.objects.create(update_id=update_id)
    except IntegrityError:
        logger.info("Telegram update %s already handled", update_id)
        return False
    return True


def _on_message(message: dict[str, Any]) -> None:
    chat_id = message["chat"]["id"]
    user = _user_for(message["from"])
    if user is None:
        client.send_message(
            chat_id,
            f"This is a private assistant. Ask its owner to add your Telegram id "
            f"({message['from']['id']}) to the allowlist.",
        )
        return
    text = (message.get("text") or "").strip()
    if not text:
        client.send_message(chat_id, "I can only read text messages for now.")
    elif text.startswith("/"):
        client.send_message(chat_id, _command(user, text))
    elif budget.over_limit(user):
        client.send_message(
            chat_id,
            f"You've reached today's limit of ${budget.daily_limit():.2f} for DayPilot. "
            "It resets at midnight; reminders and buttons keep working meanwhile.",
        )
    else:
        with transaction.atomic():
            run = loop.start_run(user, text)
            transaction.on_commit(lambda: advance_run.delay(run.pk))
        _typing(chat_id)


def _command(user: User, text: str) -> str:
    """Runs a slash command and returns the reply."""
    name, _, arg = text[1:].partition(" ")
    name, arg = name.split("@")[0].lower(), arg.strip()  # "/today@my_bot" in group menus
    match name:
        case "start" | "help":
            listing = "\n".join(f"/{c} {d}" for c, d in COMMANDS.items())
            return _HELP.format(commands=listing)
        case "today":
            return _today(user)
        case "connect":
            return _connect_message(user)
        case "disconnect":
            return "Google disconnected." if google.disconnect(user) else "Google wasn't connected."
        case "settings":
            return _settings(user)
        case "timezone":
            return _set_timezone(user, arg)
        case "hours":
            return _set_hours(user, arg)
    return "I don't know that command. Send /help to see what I can do."


def _settings(user: User) -> str:
    p = Profile.objects.get(user=user)
    linked = google.session_for(user)
    limit = budget.daily_limit()
    spent = f"${budget.spent_today(user):.2f}" + (f" of ${limit:.2f}" if limit else " (no limit)")
    return (
        f"Timezone: {p.timezone}\n"
        f"Working hours: {p.workday_start:%H:%M}-{p.workday_end:%H:%M}\n"
        f"Google: {linked.credential.account if linked else 'not connected (/connect)'}\n"
        f"Spent today: {spent}"
    )


def _set_timezone(user: User, name: str) -> str:
    try:
        ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        return (
            "Send a timezone name like /timezone Europe/Berlin or /timezone America/New_York. "
            "Find yours at https://en.wikipedia.org/wiki/List_of_tz_database_time_zones"
        )
    Profile.objects.filter(user=user).update(timezone=name)
    now = timezone.now().astimezone(ZoneInfo(name))
    return f"Timezone set to {name}. It's {now:%H:%M} there now."


def _set_hours(user: User, arg: str) -> str:
    usage = "Send working hours like /hours 9-18 or /hours 8:30-17:30."
    match = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*-\s*(\d{1,2})(?::(\d{2}))?", arg)
    if match is None:
        return usage
    try:
        start = dt.time(int(match[1]), int(match[2] or 0))
        end = dt.time(int(match[3]), int(match[4] or 0))
    except ValueError:
        return usage
    if start >= end:
        return usage
    Profile.objects.filter(user=user).update(workday_start=start, workday_end=end)
    return f"Working hours set to {start:%H:%M}-{end:%H:%M}. I'll only schedule work inside them."


def _on_button(callback: dict[str, Any]) -> None:
    user = _user_for(callback["from"])
    message = callback.get("message")
    if user is None or message is None:
        client.answer_callback(callback["id"], "Not available.")
        return
    kind, pk, verb = callback.get("data", "::").split(":", 2)
    if kind == "a":
        toast, new_text = _decide_action(user, int(pk), verb)
    elif kind == "c":
        toast, new_text = _update_commitment(user, int(pk), verb)
    else:
        toast, new_text = "Unknown button.", None
    client.answer_callback(callback["id"], toast)
    if new_text:
        client.edit_message(message["chat"]["id"], message["message_id"], new_text)


def _decide_action(user: User, pk: int, verb: str) -> tuple[str, str | None]:
    """Applies an action button: y approves, d approves as a draft, n rejects."""
    try:
        action = actions.decide(user, pk, approve=verb in ("y", "d"), as_draft=verb == "d")
    except ProposedAction.DoesNotExist:
        return "Not found.", None
    except actions.ActionError as exc:
        return str(exc).capitalize() + ".", None
    if verb == "n":
        return "Cancelled", f"Cancelled: {action.summary}"
    doing = "Saving as a draft" if verb == "d" else "Approved, working on it"
    return "Approved", f"{doing}: {action.summary}"


def _update_commitment(user: User, pk: int, verb: str) -> tuple[str, str | None]:
    commitment = Commitment.objects.filter(user=user, pk=pk).first()
    if commitment is None or commitment.status != Commitment.Status.OPEN:
        return "That's no longer open.", None
    now = timezone.now()
    if verb == "done":
        commitment.status, commitment.completed_at = Commitment.Status.DONE, now
        commitment.save(update_fields=["status", "completed_at"])
        return "Nice work", f"Done: {commitment.title}"
    if verb == "snooze":
        commitment.remind_at, commitment.reminded_at = now + _SNOOZE, None
        commitment.save(update_fields=["remind_at", "reminded_at"])
        return "Snoozed for an hour", f"Snoozed for an hour: {commitment.title}"
    return "Unknown button.", None


def _user_for(sender: dict[str, Any]) -> User | None:
    """Returns the DayPilot user for a Telegram sender, creating it on first contact.

    Only allowlisted Telegram ids get an account: every message spends API
    credits, so a public bot must not answer strangers.
    """
    telegram_id = sender["id"]
    if telegram_id not in settings.TELEGRAM_ALLOWED_USER_IDS:
        logger.warning("Telegram user %s is not on the allowlist", telegram_id)
        return None
    # In a private chat the chat id equals the sender's user id.
    profile = (
        Profile.objects.select_related("user").filter(telegram_chat_id=str(telegram_id)).first()
    )
    if profile:
        return profile.user
    with transaction.atomic():
        user, _ = User.objects.get_or_create(
            username=f"tg{telegram_id}", defaults={"first_name": sender.get("first_name", "")}
        )
        Profile.objects.update_or_create(user=user, defaults={"telegram_chat_id": str(telegram_id)})
    return user


def _today(user: User) -> str:
    tz = ZoneInfo(Profile.objects.get(user=user).timezone)
    now = timezone.now()
    open_items = Commitment.objects.filter(user=user, status=Commitment.Status.OPEN).order_by(
        "due_at", "created_at"
    )[:20]
    lines = []
    for c in open_items:
        due = f" (due {c.due_at.astimezone(tz):%a %d %b %H:%M})" if c.due_at else ""
        overdue = "OVERDUE " if c.due_at and c.due_at < now else ""
        lines.append(f"• {overdue}{c.title}{due}")
    pending = ProposedAction.objects.filter(user=user, status=ProposedAction.Status.PENDING).count()
    body = "\n".join(lines) or "Nothing open. Enjoy it."
    footer = f"\n\n{pending} proposal(s) waiting for your approval." if pending else ""
    return f"Open commitments:\n{body}{footer}"


def _connect_message(user: User) -> str:
    if not settings.GOOGLE_CLIENT_ID:
        return "Google Calendar isn't set up on this server yet."
    return (
        "Open this link to let me read your calendar and add events you approve. "
        "It expires in 10 minutes.\n\n" + google.authorization_url(user)
    )


def _typing(chat_id: int) -> None:
    try:
        client.send_typing(chat_id)
    except BotError:
        logger.warning("could not send typing indicator to %s", chat_id)
