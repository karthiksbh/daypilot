"""Calendar backends: one interface, chosen per user (Google if connected, else local)."""

import datetime as dt
from dataclasses import dataclass
from typing import Protocol

from django.contrib.auth.models import AbstractBaseUser

from calendars.models import LocalEvent
from calendars.slots import Interval
from providers import ProviderError


@dataclass(frozen=True)
class Event:
    """A calendar event as the agent sees it.

    Attributes:
        busy: False for events that shouldn't block scheduling: all-day events,
            events marked "free", and invitations the user declined.
        editable: Whether the user may move or delete it (False for meetings
            someone else organises).
    """

    id: str
    title: str
    start: dt.datetime
    end: dt.datetime
    busy: bool = True
    editable: bool = True


class CalendarBackend(Protocol):
    """What the agent needs from a calendar provider.

    Every method may raise ProviderError when the provider fails or access was
    revoked. Writes are idempotent so an approved action can be retried safely.
    """

    def list_events(self, user: AbstractBaseUser, window: Interval) -> list[Event]:
        """Returns events overlapping `window`, earliest first."""
        ...

    def get_event(self, user: AbstractBaseUser, event_id: str) -> Event:
        """Returns one event. Raises ProviderError if it doesn't exist."""
        ...

    def create_event(
        self, user: AbstractBaseUser, *, title: str, slot: Interval, description: str, key: str
    ) -> str:
        """Creates an event and returns its id; a repeated `key` returns the same event."""
        ...

    def move_event(self, user: AbstractBaseUser, event_id: str, *, slot: Interval) -> None:
        """Moves an event to `slot`."""
        ...

    def delete_event(self, user: AbstractBaseUser, event_id: str) -> None:
        """Deletes an event; deleting one that's already gone succeeds."""
        ...


class LocalCalendar:
    """Calendar stored in DayPilot's own database."""

    def list_events(self, user: AbstractBaseUser, window: Interval) -> list[Event]:
        rows = LocalEvent.objects.filter(
            user=user, start__lt=window.end, end__gt=window.start
        ).order_by("start")
        return [_event(r) for r in rows]

    def get_event(self, user: AbstractBaseUser, event_id: str) -> Event:
        return _event(self._row(user, event_id))

    def create_event(
        self, user: AbstractBaseUser, *, title: str, slot: Interval, description: str, key: str
    ) -> str:
        tagged = f"{description}\n\n[daypilot:{key}]".strip()
        existing = LocalEvent.objects.filter(user=user, description__endswith=f"[daypilot:{key}]")
        if row := existing.first():
            return str(row.pk)
        row = LocalEvent.objects.create(
            user=user, title=title, start=slot.start, end=slot.end, description=tagged
        )
        return str(row.pk)

    def move_event(self, user: AbstractBaseUser, event_id: str, *, slot: Interval) -> None:
        row = self._row(user, event_id)
        row.start, row.end = slot.start, slot.end
        row.save(update_fields=["start", "end"])

    def delete_event(self, user: AbstractBaseUser, event_id: str) -> None:
        if event_id.isdigit():
            LocalEvent.objects.filter(user=user, pk=int(event_id)).delete()

    def _row(self, user: AbstractBaseUser, event_id: str) -> LocalEvent:
        row = (
            LocalEvent.objects.filter(user=user, pk=int(event_id)).first()
            if event_id.isdigit()
            else None
        )
        if row is None:
            raise ProviderError(f"no event with id {event_id}")
        return row


def _event(row: LocalEvent) -> Event:
    return Event(str(row.pk), row.title, row.start, row.end)


def calendar_for(user: AbstractBaseUser) -> CalendarBackend:
    """Returns the calendar backend linked to `user`.

    A revoked Google connection still returns the Google backend, which then
    fails with a "reconnect" error, rather than silently writing to the local
    calendar the user never looks at.
    """
    from calendars.google import GoogleCalendar, session_for  # google imports this module

    session = session_for(user)
    return GoogleCalendar(session) if session else LocalCalendar()
