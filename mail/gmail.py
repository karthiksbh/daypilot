"""Gmail over its REST API, through the user's GoogleSession."""

import base64
import html
import re
from email.message import EmailMessage
from typing import Any, Final

from calendars.google import Gone, GoogleSession
from mail import Email, OutgoingEmail
from providers import ProviderError

_API: Final = "https://gmail.googleapis.com/gmail/v1/users/me"
_MAX_BODY: Final = 6000  # characters of body given to the model
_HEADERS: Final = ["From", "To", "Subject", "Date", "Reply-To", "Message-ID", "References"]


class Gmail:
    """The user's Gmail mailbox."""

    def __init__(self, session: GoogleSession) -> None:
        self._session = session

    def search(self, query: str, *, limit: int) -> list[Email]:
        listing = self._session.request(
            "GET", f"{_API}/messages", params={"q": query, "maxResults": str(limit)}
        )
        emails = []
        for ref in listing.get("messages", []):
            item = self._session.request(
                "GET",
                f"{_API}/messages/{ref['id']}",
                params={"format": "metadata", "metadataHeaders": _HEADERS},
            )
            emails.append(_parse(item, body=""))
        return emails

    def read(self, message_id: str) -> Email:
        if not re.fullmatch(r"[A-Za-z0-9]+", message_id):
            raise ProviderError(f"no email with id {message_id}")
        try:
            item = self._session.request(
                "GET", f"{_API}/messages/{message_id}", params={"format": "full"}
            )
        except Gone as exc:
            raise ProviderError(f"no email with id {message_id}") from exc
        return _parse(item, body=_body(item.get("payload", {})))

    def deliver(self, email: OutgoingEmail, *, as_draft: bool) -> str:
        message: dict[str, Any] = {"raw": _raw(email)}
        if email.thread_id:
            message["threadId"] = email.thread_id
        if as_draft:
            return self._session.request("POST", f"{_API}/drafts", body={"message": message})["id"]
        return self._session.request("POST", f"{_API}/messages/send", body=message)["id"]


def _parse(item: dict[str, Any], *, body: str) -> Email:
    headers = {h["name"].lower(): h["value"] for h in item.get("payload", {}).get("headers", [])}
    return Email(
        id=item["id"],
        thread_id=item.get("threadId", ""),
        sender=headers.get("from", ""),
        to=headers.get("to", ""),
        subject=headers.get("subject", ""),
        date=headers.get("date", ""),
        snippet=html.unescape(item.get("snippet", "")),
        body=body,
        reply_to=headers.get("reply-to", ""),
        message_id=headers.get("message-id", ""),
        references=headers.get("references", ""),
    )


def _body(payload: dict[str, Any]) -> str:
    """Extracts a plain-text body, preferring text/plain over HTML."""
    plain, rich = _find_part(payload, "text/plain"), _find_part(payload, "text/html")
    if plain is not None:
        text = plain
    elif rich is not None:
        text = html.unescape(
            re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style).*?</\1>", "", rich))
        )
    else:
        text = ""
    text = re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", text)).strip()
    return text if len(text) <= _MAX_BODY else text[:_MAX_BODY] + "\n[…clipped]"


def _find_part(part: dict[str, Any], mime: str) -> str | None:
    if part.get("mimeType") == mime and (data := part.get("body", {}).get("data")):
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
    for child in part.get("parts", []):
        if (found := _find_part(child, mime)) is not None:
            return found
    return None


def _raw(email: OutgoingEmail) -> str:
    """Builds the base64url RFC 822 message Gmail expects. Gmail fills in From."""
    message = EmailMessage()
    message["To"] = ", ".join(email.to)
    message["Subject"] = email.subject
    if email.in_reply_to:
        message["In-Reply-To"] = email.in_reply_to
        message["References"] = " ".join([*email.references, email.in_reply_to])
    message.set_content(email.body)
    return base64.urlsafe_b64encode(message.as_bytes()).decode()
