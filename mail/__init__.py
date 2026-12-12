"""Reading and sending the user's email. Gmail today; the interface allows others."""

from dataclasses import dataclass, field
from typing import Protocol

from django.contrib.auth.models import AbstractBaseUser

from providers import ProviderError


@dataclass(frozen=True)
class Email:
    """A received email.

    Attributes:
        body: Plain-text body, clipped; empty in search results.
        message_id: The RFC 822 Message-ID header, used to thread replies.
    """

    id: str
    thread_id: str
    sender: str
    to: str
    subject: str
    date: str
    snippet: str
    body: str = ""
    reply_to: str = ""
    message_id: str = ""
    references: str = ""


@dataclass(frozen=True)
class OutgoingEmail:
    """An email the user approved, ready to send or save as a draft."""

    to: list[str]
    subject: str
    body: str
    thread_id: str | None = None
    in_reply_to: str | None = None
    references: list[str] = field(default_factory=list)


class Mailbox(Protocol):
    """What the agent needs from a mail provider. Methods raise ProviderError on failure."""

    def search(self, query: str, *, limit: int) -> list[Email]:
        """Returns the newest emails matching a Gmail-style query, without bodies."""
        ...

    def read(self, message_id: str) -> Email:
        """Returns one email with its body."""
        ...

    def deliver(self, email: OutgoingEmail, *, as_draft: bool) -> str:
        """Sends the email, or saves it as a draft, and returns the provider's id."""
        ...


def mail_for(user: AbstractBaseUser) -> Mailbox:
    """Returns the user's mailbox.

    Raises:
        ProviderError: Google isn't connected or Gmail access wasn't granted.
    """
    from calendars import google
    from mail.gmail import Gmail

    session = google.session_for(user)
    if session is None:
        raise ProviderError("email isn't connected; ask the user to send /connect")
    if not all(session.has_scope(s) for s in (google.GMAIL_READ_SCOPE, google.GMAIL_COMPOSE_SCOPE)):
        raise ProviderError(
            "Gmail access wasn't granted; ask the user to send /connect and allow it"
        )
    return Gmail(session)
