"""Calendar data stored by DayPilot itself; provider events live with the provider."""

from django.conf import settings
from django.db import models


class LocalEvent(models.Model):
    """An event in the built-in calendar, used until Google Calendar is linked and in evals."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    title = models.CharField(max_length=200)
    start = models.DateTimeField()
    end = models.DateTimeField()
    description = models.TextField(blank=True)

    class Meta:
        indexes = [models.Index(fields=["user", "start"])]

    def __str__(self) -> str:
        return self.title


class GoogleCredential(models.Model):
    """A user's Google Calendar connection.

    Both tokens are stored encrypted (see `calendars.secrets`); a database leak
    alone doesn't give access to anyone's calendar.

    Attributes:
        account: The connected calendar's id, which is the Google account email.
        revoked_at: Set when Google rejects the refresh token; the user must
            reconnect before calendar tools work again.
    """

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    account = models.CharField(max_length=254)
    scopes = models.TextField(blank=True)  # space-separated scopes the user granted
    refresh_token = models.TextField()
    access_token = models.TextField(blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    connected_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return self.account
