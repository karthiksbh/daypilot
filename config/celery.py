"""Celery application for DayPilot's workers and beat scheduler."""

import os

from celery import Celery

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

app = Celery("daypilot")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()
