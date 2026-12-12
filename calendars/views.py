"""The page Google redirects back to after the user grants calendar access."""

from django.http import HttpRequest, HttpResponse

from bot import notify
from calendars import google
from providers import ProviderError


def google_callback(request: HttpRequest) -> HttpResponse:
    """Finishes the OAuth flow and confirms on Telegram.

    No login is needed: the signed `state` identifies the user and expires
    after ten minutes.
    """
    if request.GET.get("error"):
        return _page("Calendar access wasn't granted. You can send /connect again any time.", 400)
    state, code = request.GET.get("state", ""), request.GET.get("code", "")
    if not state or not code:
        return _page("This link is incomplete. Send /connect in Telegram to get a new one.", 400)
    try:
        credential = google.complete_connection(state=state, code=code)
    except ProviderError as exc:
        return _page(f"Couldn't connect: {exc}.", 400)
    session = google.GoogleSession(credential)
    gmail = all(session.has_scope(s) for s in (google.GMAIL_READ_SCOPE, google.GMAIL_COMPOSE_SCOPE))
    notify.send(
        credential.user,
        f"Google connected ({credential.account}). Calendar: yes. "
        f"Gmail: {'yes' if gmail else 'not granted, send /connect again to allow it'}.",
    )
    return _page("Google connected. You can close this tab and go back to Telegram.")


def _page(message: str, status: int = 200) -> HttpResponse:
    # Plain text: nothing here comes from user input except Google's error text.
    return HttpResponse(message, status=status, content_type="text/plain; charset=utf-8")
