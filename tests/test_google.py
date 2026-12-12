import base64
import datetime as dt
import json
import urllib.parse
from typing import Any
from unittest import mock

import pytest
from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.core import signing
from django.test import Client
from django.utils import timezone

from agent import loop
from calendars import google, secrets
from calendars.backends import calendar_for
from calendars.models import GoogleCredential
from calendars.slots import Interval
from mail import OutgoingEmail, mail_for
from providers import ProviderError
from tests.conftest import IST, NOW, ScriptedModel, text, tool_use


class FakeGoogle:
    """Answers Google OAuth, Calendar and Gmail requests; records what was sent."""

    def __init__(self) -> None:
        self.events: dict[str, dict[str, Any]] = {}  # created through the API
        self.items: list[dict[str, Any]] = []  # existing calendar events
        self.mail: list[dict[str, Any]] = []  # Gmail messages, API format
        self.sent: list[dict[str, Any]] = []
        self.drafts: list[dict[str, Any]] = []
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.revoked = False
        self.scope = " ".join(google.SCOPES)

    def __call__(
        self, method: str, url: str, *, data: bytes | None, headers: dict[str, str]
    ) -> tuple[int, dict[str, Any]]:
        parsed = urllib.parse.urlparse(url)
        path = urllib.parse.unquote(parsed.path)
        body: dict[str, Any] = {}
        if data and headers["Content-Type"].startswith("application/json"):
            body = json.loads(data)
        elif data:
            body = dict(urllib.parse.parse_qsl(data.decode()))
        self.requests.append((method, path, body))
        if path == "/token":
            if self.revoked and body["grant_type"] == "refresh_token":
                return 400, {"error": "invalid_grant"}
            tokens = {"access_token": "access-2", "expires_in": 3600, "scope": self.scope}
            if body["grant_type"] == "authorization_code":
                tokens["refresh_token"] = "refresh-1"
            return 200, tokens
        if path == "/revoke":
            return 200, {}
        if path.startswith("/gmail/"):
            return self._gmail(method, path, body)
        if path.endswith("/calendars/primary"):
            # Like real Google: the calendar.events scope can't read the calendar resource.
            return 403, {"error": {"message": "Request had insufficient authentication scopes."}}
        if path.endswith("/events") and method == "POST":
            if body["id"] in self.events:
                return 409, {"error": {"message": "duplicate"}}
            self.events[body["id"]] = body
            return 200, body
        if path.endswith("/events"):
            return 200, {"summary": "asha@example.com", "items": list(self.items)}
        return self._event(method, path.rsplit("/", 1)[1], body)

    def _event(
        self, method: str, event_id: str, body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        item = next((i for i in self.items if i["id"] == event_id), None)
        if item is None:
            return 410 if method == "DELETE" else 404, {}
        if method == "GET":
            return 200, item
        if not item.get("organizer", {}).get("self"):
            return 403, {"error": {"message": "forbidden"}}
        if method == "PATCH":
            item.update(body)
            return 200, item
        self.items.remove(item)  # DELETE
        return 204, {}

    def _gmail(self, method: str, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if path.endswith("/messages/send"):
            self.sent.append(body)
            return 200, {"id": f"sent{len(self.sent)}"}
        if path.endswith("/drafts"):
            self.drafts.append(body)
            return 200, {"id": f"draft{len(self.drafts)}"}
        if path.endswith("/messages"):
            return 200, {"messages": [{"id": m["id"]} for m in self.mail]}
        message_id = path.rsplit("/", 1)[1]
        found = next((m for m in self.mail if m["id"] == message_id), None)
        return (200, found) if found else (404, {})


@pytest.fixture
def fake_google(settings) -> FakeGoogle:
    settings.TOKEN_ENCRYPTION_KEY = Fernet.generate_key().decode()
    settings.GOOGLE_CLIENT_ID = "client-id"
    settings.GOOGLE_CLIENT_SECRET = "client-secret"
    secrets._fernet.cache_clear()
    fake = FakeGoogle()
    with mock.patch("calendars.google._http", fake):
        yield fake
    secrets._fernet.cache_clear()


@pytest.fixture
def connected(user: User, fake_google: FakeGoogle) -> GoogleCredential:
    return GoogleCredential.objects.create(
        user=user,
        account="asha@example.com",
        scopes=" ".join(google.SCOPES),
        refresh_token=secrets.seal("refresh-1"),
        access_token=secrets.seal("access-1"),
        expires_at=timezone.now() + dt.timedelta(hours=1),
    )


def _state_for(user: User) -> str:
    query = urllib.parse.urlparse(google.authorization_url(user)).query
    params = dict(urllib.parse.parse_qsl(query))
    assert params["access_type"] == "offline"
    assert params["scope"].split() == list(google.SCOPES)
    return params["state"]


def test_connect_stores_tokens_encrypted(user: User, fake_google: FakeGoogle) -> None:
    credential = google.complete_connection(state=_state_for(user), code="code-1")

    assert credential.user == user
    assert credential.account == "asha@example.com"
    assert "refresh-1" not in credential.refresh_token
    assert secrets.unseal(credential.refresh_token) == "refresh-1"
    assert isinstance(calendar_for(user), google.GoogleCalendar)


def test_forged_or_expired_state_is_rejected(user: User, fake_google: FakeGoogle) -> None:
    forged = signing.dumps({"u": user.pk}, salt="some-other-salt")
    with pytest.raises(ProviderError, match="invalid or has expired"):
        google.complete_connection(state=forged, code="code-1")

    state = _state_for(user)
    with (
        mock.patch("django.core.signing.time.time", return_value=9e12),
        pytest.raises(ProviderError, match="invalid or has expired"),
    ):
        google.complete_connection(state=state, code="code-1")
    assert not GoogleCredential.objects.exists()


def test_connect_fails_if_calendar_scope_was_unticked(user: User, fake_google: FakeGoogle) -> None:
    fake_google.scope = "openid"
    with pytest.raises(ProviderError, match="wasn't granted"):
        google.complete_connection(state=_state_for(user), code="code-1")


def test_callback_page_connects_and_confirms_on_telegram(
    user: User, fake_google: FakeGoogle
) -> None:
    with mock.patch("bot.notify.send") as send:
        response = Client().get("/google/callback", {"state": _state_for(user), "code": "code-1"})
        denied = Client().get("/google/callback", {"error": "access_denied"})

    assert response.status_code == 200
    assert denied.status_code == 400
    send.assert_called_once()
    assert send.call_args.args[1].startswith(
        "Google connected (asha@example.com). Calendar: yes. Gmail: yes"
    )


def _event(id_: str, start: str, end: str, **extra: Any) -> dict[str, Any]:
    kind = "date" if len(start) == 10 else "dateTime"
    return {"id": id_, "summary": id_, "start": {kind: start}, "end": {kind: end}, **extra}


def test_only_real_busy_events_block_time(connected: GoogleCredential, fake_google) -> None:
    fake_google.items = [
        _event("standup", "2026-12-01T11:00:00+05:30", "2026-12-01T12:00:00+05:30"),
        _event("holiday", "2026-12-01", "2026-12-02"),
        _event("optional", "2026-12-01T12:00:00+05:30", "2026-12-01T13:00:00+05:30",
               transparency="transparent"),
        _event("declined", "2026-12-01T13:00:00+05:30", "2026-12-01T14:00:00+05:30",
               attendees=[{"self": True, "responseStatus": "declined"}]),
        _event("gone", "2026-12-01T15:00:00+05:30", "2026-12-01T16:00:00+05:30",
               status="cancelled"),
    ]  # fmt: skip
    window = Interval(NOW, NOW + dt.timedelta(hours=8))

    events = calendar_for(connected.user).list_events(connected.user, window)

    assert {e.title: e.busy for e in events} == {
        "standup": True,
        "holiday": False,
        "optional": False,
        "declined": False,
    }
    holiday = next(e for e in events if e.title == "holiday")
    assert holiday.start == dt.datetime(2026, 12, 1, tzinfo=IST)


def test_agent_schedules_into_google_free_time(connected: GoogleCredential, fake_google) -> None:
    fake_google.items = [
        _event("standup", "2026-12-01T10:00:00+05:30", "2026-12-01T11:00:00+05:30"),
        _event("holiday", "2026-12-01", "2026-12-02"),
    ]
    slots = tool_use("find_free_slots", duration_minutes=60, window_start=NOW.isoformat(),
                     window_end=(NOW + dt.timedelta(hours=8)).isoformat(),
                     earliest=None, latest=None)  # fmt: skip
    model = ScriptedModel([[slots], [text("ok")]])

    loop.run_to_completion(
        loop.start_run(connected.user, "find an hour", now=NOW).pk, llm=model, now=NOW
    )

    found = json.loads(model.requests[1][-1]["content"][0]["content"])["slots"]
    # The all-day holiday doesn't block; the standup plus its buffer does.
    assert found[0]["start"] == "2026-12-01T11:15+05:30"


def test_create_event_is_idempotent(connected: GoogleCredential, fake_google) -> None:
    calendar = calendar_for(connected.user)
    slot = Interval(NOW + dt.timedelta(hours=4), NOW + dt.timedelta(hours=5))

    first = calendar.create_event(
        connected.user, title="Prep", slot=slot, description="", key="toolu_1"
    )
    again = calendar.create_event(
        connected.user, title="Prep", slot=slot, description="", key="toolu_1"
    )

    assert first == again == google.event_id_for("toolu_1")
    assert len(fake_google.events) == 1
    assert all(c in "0123456789abcdefghijklmnopqrstuv" for c in first)


def test_expired_access_token_is_refreshed(connected: GoogleCredential, fake_google) -> None:
    connected.expires_at = timezone.now() - dt.timedelta(minutes=1)
    connected.save()

    calendar_for(connected.user).list_events(
        connected.user, Interval(NOW, NOW + dt.timedelta(hours=1))
    )

    connected.refresh_from_db()
    assert secrets.unseal(connected.access_token) == "access-2"
    assert connected.expires_at > timezone.now()


def test_revoked_access_reaches_the_model_as_a_reconnect_error(
    connected: GoogleCredential, fake_google
) -> None:
    fake_google.revoked = True
    connected.expires_at = timezone.now() - dt.timedelta(minutes=1)
    connected.save()
    events = tool_use("list_events", start=NOW.isoformat(),
                      end=(NOW + dt.timedelta(hours=8)).isoformat())  # fmt: skip
    model = ScriptedModel([[events], [text("Please reconnect.")]])

    loop.run_to_completion(
        loop.start_run(connected.user, "what's on today", now=NOW).pk, llm=model, now=NOW
    )

    result = model.requests[1][-1]["content"][0]
    assert result["is_error"] is True
    assert "/connect" in result["content"]
    connected.refresh_from_db()
    assert connected.revoked_at is not None


def test_disconnect_revokes_and_falls_back_to_local(
    connected: GoogleCredential, fake_google
) -> None:
    assert google.disconnect(connected.user)

    assert ("POST", "/revoke", {"token": "refresh-1"}) in fake_google.requests
    assert not GoogleCredential.objects.exists()
    assert not isinstance(calendar_for(connected.user), google.GoogleCalendar)


# --- Move / delete on Google -------------------------------------------------


def test_move_and_delete_own_google_events(connected: GoogleCredential, fake_google) -> None:
    fake_google.items = [
        _event("mine", "2026-12-02T09:00:00+05:30", "2026-12-02T10:00:00+05:30",
               organizer={"self": True}),
        _event("theirs", "2026-12-02T11:00:00+05:30", "2026-12-02T12:00:00+05:30",
               organizer={"email": "boss@corp.com"}),
    ]  # fmt: skip
    calendar = calendar_for(connected.user)
    new_slot = Interval(NOW + dt.timedelta(hours=30), NOW + dt.timedelta(hours=31))

    assert calendar.get_event(connected.user, "mine").editable
    assert not calendar.get_event(connected.user, "theirs").editable
    calendar.move_event(connected.user, "mine", slot=new_slot)
    with pytest.raises(ProviderError, match="only the organiser"):
        calendar.move_event(connected.user, "theirs", slot=new_slot)
    calendar.delete_event(connected.user, "mine")
    calendar.delete_event(connected.user, "mine")  # already gone: still fine

    assert [i["id"] for i in fake_google.items] == ["theirs"]
    assert ("PATCH", "/calendar/v3/calendars/primary/events/mine",
            {"start": {"dateTime": new_slot.start.isoformat()},
             "end": {"dateTime": new_slot.end.isoformat()}}) in fake_google.requests  # fmt: skip


def test_agent_refuses_to_propose_changing_someone_elses_meeting(
    connected: GoogleCredential, fake_google
) -> None:
    fake_google.items = [
        _event("theirs", "2026-12-02T11:00:00+05:30", "2026-12-02T12:00:00+05:30",
               organizer={"email": "boss@corp.com"})
    ]  # fmt: skip
    model = ScriptedModel([[tool_use("propose_delete_event", event_id="theirs")], [text("ok")]])

    loop.run_to_completion(
        loop.start_run(connected.user, "cancel it", now=NOW).pk, llm=model, now=NOW
    )

    result = model.requests[1][-1]["content"][0]
    assert result["is_error"] is True
    assert "organised by someone else" in result["content"]


# --- Gmail -------------------------------------------------------------------


def _b64(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")


def _gmail_message(id_: str, *, plain: str | None, html: str | None = None) -> dict[str, Any]:
    parts = []
    if plain is not None:
        parts.append({"mimeType": "text/plain", "body": {"data": _b64(plain)}})
    if html is not None:
        parts.append({"mimeType": "text/html", "body": {"data": _b64(html)}})
    headers = {"From": "Meera <meera@talentco.com>", "Subject": "Interview",
               "Message-ID": f"<{id_}@talentco.com>", "Reply-To": "jobs@talentco.com"}  # fmt: skip
    return {
        "id": id_,
        "threadId": f"t-{id_}",
        "snippet": "Could you share &amp; confirm",
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [{"name": k, "value": v} for k, v in headers.items()],
            "parts": parts,
        },
    }


def test_gmail_search_and_read(connected: GoogleCredential, fake_google) -> None:
    fake_google.mail = [
        _gmail_message("a1", plain="Hi,\n\n\n\nTwo slots please.", html="<p>ignored</p>"),
        _gmail_message("a2", plain=None, html="<style>x{}</style><p>Only &amp; HTML</p>"),
    ]
    mailbox = mail_for(connected.user)

    found = mailbox.search("from:meera", limit=5)
    first, html_only = mailbox.read("a1"), mailbox.read("a2")

    assert [e.subject for e in found] == ["Interview", "Interview"]
    assert found[0].snippet == "Could you share & confirm"
    assert first.body == "Hi,\n\nTwo slots please."
    assert first.reply_to == "jobs@talentco.com"
    assert html_only.body == "Only & HTML"
    with pytest.raises(ProviderError, match="no email"):
        mailbox.read("../../etc")


def test_gmail_sends_a_threaded_reply_and_saves_drafts(
    connected: GoogleCredential, fake_google
) -> None:
    mailbox = mail_for(connected.user)
    reply = OutgoingEmail(to=["jobs@talentco.com"], subject="Re: Interview", body="Tue 11:00?",
                          thread_id="t-a1", in_reply_to="<a1@talentco.com>",
                          references=["<a0@talentco.com>"])  # fmt: skip

    mailbox.deliver(reply, as_draft=False)
    mailbox.deliver(reply, as_draft=True)

    (sent,) = fake_google.sent
    raw = base64.urlsafe_b64decode(sent["raw"]).decode()
    assert sent["threadId"] == "t-a1"
    assert "To: jobs@talentco.com" in raw
    assert "In-Reply-To: <a1@talentco.com>" in raw
    assert "References: <a0@talentco.com> <a1@talentco.com>" in raw
    assert fake_google.drafts[0]["message"]["threadId"] == "t-a1"


def test_mail_requires_gmail_scopes(connected: GoogleCredential, fake_google) -> None:
    connected.scopes = google.CALENDAR_SCOPE
    connected.save()

    with pytest.raises(ProviderError, match="Gmail access wasn't granted"):
        mail_for(connected.user)


def test_doctor_asks_google_instead_of_trusting_a_fresh_looking_token(
    connected: GoogleCredential, fake_google
) -> None:
    from agent.management.commands import doctor

    assert doctor._google() == "configured, 1 account(s) connected"
    assert ("POST", "/token", mock.ANY) in fake_google.requests  # checked with Google

    fake_google.revoked = True  # Google expired it; the stored token still looks valid
    with pytest.raises(doctor.Problem, match="1 revoked"):
        doctor._google()

    connected.refresh_from_db()
    assert connected.revoked_at is not None  # the agent now asks for /connect too


def test_doctor_reports_google_errors_that_are_not_revocations(
    connected: GoogleCredential, fake_google
) -> None:
    from agent.management.commands import doctor

    with (
        mock.patch.object(google, "_post_form", return_value=(401, {"error": "invalid_client"})),
        pytest.raises(ProviderError, match="invalid_client"),
    ):
        doctor._google()

    connected.refresh_from_db()
    assert connected.revoked_at is None  # a bad client secret isn't the user's to fix
