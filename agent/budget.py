"""Per-user daily spending limit on Claude, so a bug or a chatty day can't run up a bill."""

import datetime as dt
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser
from django.db.models import Sum
from django.utils import timezone

from agent.models import AgentRun
from planner.models import Profile


def daily_limit() -> Decimal | None:
    """The configured limit in USD, or None if there is no limit."""
    limit = Decimal(str(settings.DAILY_SPEND_LIMIT_USD))
    return limit if limit > 0 else None


def spent_today(user: AbstractBaseUser, *, now: dt.datetime | None = None) -> Decimal:
    """Returns what the user's runs have cost since midnight in their own timezone."""
    tz = ZoneInfo(Profile.objects.get(user=user).timezone)
    local = (now or timezone.now()).astimezone(tz)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    total = AgentRun.objects.filter(user=user, created_at__gte=midnight).aggregate(
        total=Sum("cost_usd")
    )["total"]
    return total or Decimal(0)


def over_limit(user: AbstractBaseUser, *, now: dt.datetime | None = None) -> bool:
    """Whether the user has used up today's budget. Always False without a limit."""
    limit = daily_limit()
    return limit is not None and spent_today(user, now=now) >= limit
