"""Google: the OAuth connect flow, an authorized session, and the Calendar backend.

Uses the standard library for HTTP, like the Telegram client. Three scopes are
requested: calendar events (read, create, move, delete) and Gmail read +
compose (read mail, create drafts, send). Calendar is required; Gmail is
optional, since Google lets the user untick it on the consent screen.
"""

import datetime as dt
import hashlib
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Final
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser
from django.core import signing
from django.utils import timezone

from calendars.backends import Event
from calendars.models import GoogleCredential
from calendars.secrets import seal, unseal
from calendars.slots import Interval
from planner.models import Profile
from providers import ProviderError

logger = logging.getLogger(__name__)

CALENDAR_SCOPE: Final = "https://www.googleapis.com/auth/calendar.events"
GMAIL_READ_SCOPE: Final = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_COMPOSE_SCOPE: Final = "https://www.googleapis.com/auth/gmail.compose"
SCOPES: Final = (CALENDAR_SCOPE, GMAIL_READ_SCOPE, GMAIL_COMPOSE_SCOPE)
_AUTH_URL: Final = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URL: Final = "https://oauth2.googleapis.com/token"  # noqa: S105 - endpoint, not a secret
_REVOKE_URL: Final = "https://oauth2.googleapis.com/revoke"
_CALENDAR_API: Final = "https://www.googleapis.com/calendar/v3/calendars/primary"
_STATE_SALT: Final = "daypilot.google-oauth"
_STATE_MAX_AGE: Final = 600  # seconds the connect link stays valid
_EXPIRY_MARGIN: Final = dt.timedelta(seconds=60)
_RECONNECT: Final = "Google access was revoked; ask the user to send /connect"

# Query parameters; a list value repeats the key (?h=From&h=Subject).
type Params = dict[str, str | list[str]]


# --- Connect flow ----------------------------------------------------------


def authorization_url(user: AbstractBaseUser) -> str:
    """Returns the Google consent URL for `user`.

    The `state` parameter is a signed, expiring copy of the user id, so the
    callback can't be forged or replayed into someone else's account.
    """
    state = signing.dumps({"u": user.pk}, salt=_STATE_SALT)
    query = {
        "client_id": settings.GOOGLE_CLIENT_ID,
        "redirect_uri": _redirect_uri(),
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",  # ask for a refresh token
        "prompt": "consent",  # Google only returns a refresh token on consent
        "state": state,
    }
    return f"{_AUTH_URL}?{urllib.parse.urlencode(query)}"


def complete_connection(*, state: str, code: str) -> GoogleCredential:
    """Exchanges the callback's code for tokens and stores them for the user.

    Raises:
        ProviderError: The state is invalid or expired, calendar access wasn't
            granted, or Google rejected the code.
    """
    try:
        user_id = signing.loads(state, salt=_STATE_SALT, max_age=_STATE_MAX_AGE)["u"]
    except signing.BadSignature as exc:
        raise ProviderError("this link is invalid or has expired; send /connect again") from exc
    tokens = _token_request(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _redirect_uri(),
            "client_id": settings.GOOGLE_CLIENT_ID,
            "client_secret": settings.GOOGLE_CLIENT_SECRET,
        }
    )
    granted = tokens.get("scope", "").split()
    if CALENDAR_SCOPE not in granted:
        raise ProviderError("calendar access wasn't granted; tick the calendar box and try again")
    if "refresh_token" not in tokens:
        raise ProviderError("Google didn't return a refresh token; send /connect again")
    account = _account_name(tokens["access_token"])
    credential, _ = GoogleCredential.objects.update_or_create(
        user_id=user_id,
        defaults={
            "account": account,
            "scopes": " ".join(granted),
            "refresh_token": seal(tokens["refresh_token"]),
            "access_token": seal(tokens["access_token"]),
            "expires_at": timezone.now() + dt.timedelta(seconds=tokens["expires_in"]),
            "revoked_at": None,
        },
    )
    logger.info("user %s connected Google (%s)", user_id, credential.scopes)
    return credential


def _account_name(access_token: str) -> str:
    """Returns the primary calendar's name, which Google sets to the account email.

    Read from the events list because `calendar.events` doesn't cover the
    calendar resource itself (GET calendars/primary is a 403 with this scope).
    """
    listing = _call(
        "GET", f"{_CALENDAR_API}/events", token=access_token, params={"maxResults": "1"}
    )
    return listing.get("summary") or "your Google account"


def disconnect(user: AbstractBaseUser) -> bool:
    """Revokes and deletes the user's Google connection.

    Returns:
        False if there was no connection.
    """
    credential = GoogleCredential.objects.filter(user=user).first()
    if credential is None:
        return False
    try:
        _post_form(_REVOKE_URL, {"token": unseal(credential.refresh_token)})
    except ProviderError:
        logger.warning("Google revoke failed for user %s; deleting locally anyway", user.pk)
    credential.delete()
    return True


# --- Authorized session ----------------------------------------------------


class GoogleSession:
    """Makes API calls as one user, refreshing the access token as needed."""

    def __init__(self, credential: GoogleCredential) -> None:
        self.credential = credential

    def has_scope(self, scope: str) -> bool:
        """Whether the user granted `scope`."""
        return scope in self.credential.scopes.split()

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Params | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Calls a Google API and returns its JSON body.

        Raises:
            Conflict: The resource already exists (409).
            Gone: The resource doesn't exist (404 or 410).
            Forbidden: The user may not do this (403).
            ProviderError: Any other failure, including revoked access.
        """
        try:
            return _call(method, url, token=self._access_token(), params=params, body=body)
        except _Unauthorized:
            # The token was revoked or expired early; refresh once and retry.
            token = self._access_token(force=True)
            return _call(method, url, token=token, params=params, body=body)

    def verify(self) -> None:
        """Refreshes the access token now, so a revoked connection is found and recorded.

        Raises:
            ProviderError: Google rejected the refresh token (`revoked_at` is then set)
                or couldn't be reached.
        """
        self._access_token(force=True)

    def _access_token(self, *, force: bool = False) -> str:
        c = self.credential
        if c.revoked_at:
            raise ProviderError(_RECONNECT)
        fresh = c.expires_at and c.expires_at > timezone.now() + _EXPIRY_MARGIN
        if not force and c.access_token and fresh:
            return unseal(c.access_token)
        try:
            tokens = _token_request(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": unseal(c.refresh_token),
                    "client_id": settings.GOOGLE_CLIENT_ID,
                    "client_secret": settings.GOOGLE_CLIENT_SECRET,
                }
            )
        except _InvalidGrant as exc:
            c.revoked_at = timezone.now()
            c.save(update_fields=["revoked_at"])
            logger.warning("Google refresh token for user %s was revoked", c.user_id)
            raise ProviderError(_RECONNECT) from exc
        c.access_token = seal(tokens["access_token"])
        c.expires_at = timezone.now() + dt.timedelta(seconds=tokens["expires_in"])
        c.save(update_fields=["access_token", "expires_at"])
        return tokens["access_token"]


def session_for(user: AbstractBaseUser) -> GoogleSession | None:
    """Returns a session for the user's Google account, or None if not connected."""
    credential = GoogleCredential.objects.filter(user=user).first()
    return GoogleSession(credential) if credential else None


# --- Calendar backend ------------------------------------------------------


class GoogleCalendar:
    """The user's primary Google calendar."""

    def __init__(self, session: GoogleSession) -> None:
        self._session = session

    def list_events(self, user: AbstractBaseUser, window: Interval) -> list[Event]:
        tz = ZoneInfo(Profile.objects.get(user=user).timezone)
        params = {
            "timeMin": window.start.isoformat(),
            "timeMax": window.end.isoformat(),
            "singleEvents": "true",  # expand recurring events into instances
            "orderBy": "startTime",
            "maxResults": "250",
        }
        events: list[Event] = []
        while True:
            page = self._session.request("GET", f"{_CALENDAR_API}/events", params=params)
            events += [e for item in page.get("items", []) if (e := _parse_event(item, tz))]
            if not (token := page.get("nextPageToken")):
                return events
            params["pageToken"] = token

    def get_event(self, user: AbstractBaseUser, event_id: str) -> Event:
        tz = ZoneInfo(Profile.objects.get(user=user).timezone)
        try:
            item = self._session.request("GET", _event_url(event_id))
        except Gone as exc:
            raise ProviderError(f"no event with id {event_id}") from exc
        event = _parse_event(item, tz)
        if event is None:
            raise ProviderError(f"event {event_id} was cancelled")
        return event

    def create_event(
        self, user: AbstractBaseUser, *, title: str, slot: Interval, description: str, key: str
    ) -> str:
        # Google accepts a client-chosen event id, so the idempotency key becomes
        # the id: a retry gets 409 Conflict instead of a duplicate event.
        event_id = event_id_for(key)
        body = {
            "id": event_id,
            "summary": title,
            "description": f"{description}\n\nAdded by DayPilot".strip(),
            "start": {"dateTime": slot.start.isoformat()},
            "end": {"dateTime": slot.end.isoformat()},
        }
        try:
            self._session.request("POST", f"{_CALENDAR_API}/events", body=body)
        except Conflict:
            logger.info("event %s already exists; treating create as done", event_id)
        return event_id

    def move_event(self, user: AbstractBaseUser, event_id: str, *, slot: Interval) -> None:
        body = {
            "start": {"dateTime": slot.start.isoformat()},
            "end": {"dateTime": slot.end.isoformat()},
        }
        try:
            # Setting the same times again is harmless, so a retried move is safe.
            self._session.request("PATCH", _event_url(event_id), body=body)
        except Forbidden as exc:
            raise ProviderError("only the organiser can move this event") from exc

    def delete_event(self, user: AbstractBaseUser, event_id: str) -> None:
        try:
            self._session.request("DELETE", _event_url(event_id))
        except Gone:
            logger.info("event %s already deleted", event_id)
        except Forbidden as exc:
            raise ProviderError("only the organiser can delete this event") from exc


def event_id_for(key: str) -> str:
    """Derives a valid Google event id (base32hex characters) from an idempotency key."""
    return "dp" + hashlib.sha256(key.encode()).hexdigest()[:40]


def _event_url(event_id: str) -> str:
    return f"{_CALENDAR_API}/events/{urllib.parse.quote(event_id, safe='')}"


def _parse_event(item: dict[str, Any], tz: ZoneInfo) -> Event | None:
    """Converts an API event; None for cancelled instances.

    All-day events, events marked "free" and invitations the user declined are
    returned but not busy, so they never block scheduling.
    """
    if item.get("status") == "cancelled":
        return None
    start, end = item["start"], item["end"]
    all_day = "date" in start
    if all_day:
        begin = dt.datetime.combine(dt.date.fromisoformat(start["date"]), dt.time(), tz)
        finish = dt.datetime.combine(dt.date.fromisoformat(end["date"]), dt.time(), tz)
    else:
        begin = dt.datetime.fromisoformat(start["dateTime"])
        finish = dt.datetime.fromisoformat(end["dateTime"])
    declined = any(
        a.get("self") and a.get("responseStatus") == "declined" for a in item.get("attendees", [])
    )
    busy = not all_day and item.get("transparency") != "transparent" and not declined
    # Events created by the user have organizer.self; others only if guests may modify.
    editable = bool(item.get("organizer", {}).get("self") or item.get("guestsCanModify"))
    title = item.get("summary", "(no title)")
    return Event(item["id"], title, begin, finish, busy=busy, editable=editable)


# --- HTTP ------------------------------------------------------------------


class Conflict(ProviderError):
    """409: the resource already exists."""


class Gone(ProviderError):
    """404 or 410: the resource doesn't exist."""


class Forbidden(ProviderError):
    """403: the user isn't allowed to do this."""


class _Unauthorized(ProviderError):
    pass


class _InvalidGrant(ProviderError):
    pass


def _redirect_uri() -> str:
    return settings.PUBLIC_BASE_URL.rstrip("/") + "/google/callback"


def _call(
    method: str,
    url: str,
    *,
    token: str,
    params: Params | None = None,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params, doseq=True)}"
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    status, payload = _http(method, url, data=data, headers=headers)
    if status < 400:
        return payload
    # Google's own reason ("Gmail API has not been used in project …") is what
    # the user needs to fix it, so it goes into the message.
    error = payload.get("error", {})
    reason = error.get("message", "unknown error") if isinstance(error, dict) else str(error)
    errors = {401: _Unauthorized, 403: Forbidden, 404: Gone, 409: Conflict, 410: Gone}
    raise errors.get(status, ProviderError)(f"Google API error {status}: {reason}")


def _token_request(form: dict[str, str]) -> dict[str, Any]:
    status, payload = _post_form(_TOKEN_URL, form)
    if payload.get("error") == "invalid_grant":
        raise _InvalidGrant("refresh token revoked or expired")
    if status >= 400:
        raise ProviderError(f"Google token error: {payload.get('error', status)}")
    return payload


def _post_form(url: str, form: dict[str, str]) -> tuple[int, dict[str, Any]]:
    data = urllib.parse.urlencode(form).encode()
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    return _http("POST", url, data=data, headers=headers)


def _http(
    method: str, url: str, *, data: bytes | None, headers: dict[str, str]
) -> tuple[int, dict[str, Any]]:
    """Sends one request and returns (status, JSON body). Never logs tokens or bodies."""
    request = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310 - fixed https Google URLs
    try:
        with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except json.JSONDecodeError:
            return exc.code, {}
    except (urllib.error.URLError, TimeoutError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ProviderError(f"couldn't reach Google: {reason}") from exc
