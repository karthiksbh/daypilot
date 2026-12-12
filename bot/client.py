"""A minimal Telegram Bot API client over the standard library."""

import json
import logging
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from django.conf import settings

logger = logging.getLogger(__name__)

_MAX_TEXT: Final = 4096  # Telegram rejects longer messages


class BotError(Exception):
    """The Bot API returned an error or could not be reached."""


@dataclass(frozen=True)
class Button:
    """An inline button; `data` comes back in a callback query (64 bytes max)."""

    label: str
    data: str


def send_message(
    chat_id: str | int, text: str, *, buttons: Sequence[Button] = ()
) -> dict[str, Any]:
    """Sends a plain-text message, with one row of inline buttons if given."""
    payload: dict[str, Any] = {"chat_id": chat_id, "text": _clip(text)}
    if buttons:
        payload["reply_markup"] = _keyboard(buttons)
    return call("sendMessage", payload)


def edit_message(chat_id: str | int, message_id: int, text: str) -> None:
    """Replaces a message's text and removes its buttons."""
    call("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": _clip(text)})


def answer_callback(callback_id: str, text: str = "") -> None:
    """Stops the spinner on a pressed button, optionally with a toast."""
    call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})


def send_typing(chat_id: str | int) -> None:
    """Shows "typing…" in the chat while the agent works."""
    call("sendChatAction", {"chat_id": chat_id, "action": "typing"})


def call(method: str, payload: dict[str, Any], *, timeout: float = 15) -> Any:
    """Calls a Bot API method and returns its `result`.

    Raises:
        BotError: The request failed or Telegram answered `ok: false`.
    """
    url = f"https://api.telegram.org/bot{settings.TELEGRAM_BOT_TOKEN}/{method}"
    request = urllib.request.Request(  # noqa: S310 - fixed https Telegram URL
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            body = json.load(response)
    except urllib.error.HTTPError as exc:
        body = json.load(exc)
    except (urllib.error.URLError, TimeoutError) as exc:
        raise BotError(f"{method}: {exc}") from exc
    if not body.get("ok"):
        # Never log the URL: it contains the bot token.
        raise BotError(f"{method}: {body.get('description', 'unknown error')}")
    return body["result"]


def _keyboard(buttons: Sequence[Button]) -> dict[str, Any]:
    for b in buttons:
        assert len(b.data.encode()) <= 64, f"callback data too long: {b.data}"
    return {"inline_keyboard": [[{"text": b.label, "callback_data": b.data} for b in buttons]]}


def _clip(text: str) -> str:
    return text if len(text) <= _MAX_TEXT else text[: _MAX_TEXT - 1] + "…"
