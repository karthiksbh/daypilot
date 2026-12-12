from django.contrib import admin
from django.urls import path

from agent import views
from bot.views import webhook
from calendars.views import google_callback

urlpatterns = [
    path("admin/", admin.site.urls),
    path("telegram/webhook", webhook),
    path("google/callback", google_callback),
    path("api/messages", views.send_message),
    path("api/runs/<int:pk>", views.run_detail),
    path("api/actions/pending", views.pending_actions),
    path("api/actions/<int:pk>/<str:decision>", views.decide_action),
]
