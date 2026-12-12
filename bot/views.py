"""Telegram webhook endpoint."""

import hmac
import json
import logging

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from bot.tasks import process_update

logger = logging.getLogger(__name__)


@csrf_exempt  # Telegram can't send a CSRF token; the secret header authenticates it instead.
@require_POST
def webhook(request: HttpRequest) -> HttpResponse:
    """Accepts an update from Telegram and queues it, answering fast so Telegram doesn't retry."""
    secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    expected = settings.TELEGRAM_WEBHOOK_SECRET
    if not expected or not hmac.compare_digest(secret, expected):
        logger.warning("Telegram webhook called with a bad secret")
        return HttpResponse(status=403)
    try:
        update = json.loads(request.body)
    except json.JSONDecodeError:
        return HttpResponse(status=400)
    if not isinstance(update, dict) or not isinstance(update.get("update_id"), int):
        return HttpResponse(status=400)
    process_update.delay(update)
    return HttpResponse(status=200)
