import datetime as dt
import itertools
import json
from typing import Any
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.test import Client
from django.utils import timezone

from agent.models import AgentRun, ProposedAction
from bot import handlers, notify
from planner.models import Commitment, Profile

OWNER = 111
STRANGER = 999
_update_ids = itertools.count(1000)


class FakeTelegram:
    """Records Bot API calls instead of sending them."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, method: str, payload: dict[str, Any], **_: Any) -> Any:
        self.calls.append((method, payload))
        return {"message_id": len(self.calls)}

    def sent(self, method: str = "sendMessage") -> list[dict[str, Any]]:
        return [p for m, p in self.calls if m == method]


@pytest.fixture
def telegram(settings) -> FakeTelegram:
    settings.TELEGRAM_ALLOWED_USER_IDS = [OWNER]
    settings.TELEGRAM_WEBHOOK_SECRET = "s3cret"
    fake = FakeTelegram()
    with mock.patch("bot.client.call", fake):
        yield fake


@pytest.fixture
def owner(db: None, telegram: FakeTelegram) -> User:
    user = User.objects.create_user("owner")
    Profile.objects.create(user=user, telegram_chat_id=str(OWNER))
    return user


def message(text: str, sender: int = OWNER, update_id: int | None = None) -> dict[str, Any]:
    return {
        "update_id": update_id or next(_update_ids),
        "message": {
            "message_id": 1,
            "from": {"id": sender, "first_name": "Asha"},
            "chat": {"id": sender, "type": "private"},
            "text": text,
        },
    }


def button(data: str, sender: int = OWNER) -> dict[str, Any]:
    return {
        "update_id": next(_update_ids),
        "callback_query": {
            "id": "cb1",
            "from": {"id": sender},
            "data": data,
            "message": {"message_id": 7, "chat": {"id": sender, "type": "private"}},
        },
    }


@pytest.mark.django_db
def test_strangers_are_refused_and_cost_nothing(telegram: FakeTelegram) -> None:
    with mock.patch("bot.handlers.advance_run.delay") as dispatch:
        handlers.handle(message("plan my day", sender=STRANGER))

    assert "private assistant" in telegram.sent()[0]["text"]
    assert not AgentRun.objects.exists()
    assert not User.objects.exists()
    dispatch.assert_not_called()


@pytest.mark.django_db
def test_first_message_links_owner_and_starts_a_run(
    telegram: FakeTelegram, django_capture_on_commit_callbacks
) -> None:
    with (
        mock.patch("bot.handlers.advance_run.delay") as dispatch,
        django_capture_on_commit_callbacks(execute=True),
    ):
        handlers.handle(message("Remind me to call mom at 6"))

    run = AgentRun.objects.get()
    assert run.user.profile.telegram_chat_id == str(OWNER)
    assert run.user_message == "Remind me to call mom at 6"
    dispatch.assert_called_once_with(run.pk)
    assert telegram.sent("sendChatAction")


def test_redelivered_update_is_handled_once(owner: User) -> None:
    update = message("hello", update_id=42)
    with mock.patch("bot.handlers.advance_run.delay"):
        handlers.handle(update)
        handlers.handle(update)

    assert AgentRun.objects.count() == 1


def test_today_lists_open_commitments(owner: User, telegram: FakeTelegram) -> None:
    Commitment.objects.create(user=owner, title="Send portfolio", due_at=timezone.now())
    Commitment.objects.create(user=owner, title="Old", status="done")

    handlers.handle(message("/today"))

    text = telegram.sent()[-1]["text"]
    assert "Send portfolio" in text
    assert "Old" not in text


def _pending_action(user: User) -> ProposedAction:
    run = AgentRun.objects.create(user=user, user_message="x", model="m")
    return ProposedAction.objects.create(
        user=user, run=run, tool_use_id=f"t{run.pk}", kind="create_event",
        summary="Prep: 14:00 to 16:00", payload={},
    )  # fmt: skip


def test_approve_button_queues_the_action_and_edits_the_prompt(
    owner: User, telegram: FakeTelegram, django_capture_on_commit_callbacks
) -> None:
    action = _pending_action(owner)

    with (
        mock.patch("agent.tasks.execute_action.delay") as execute,
        django_capture_on_commit_callbacks(execute=True),
    ):
        handlers.handle(button(f"a:{action.pk}:y"))

    action.refresh_from_db()
    assert action.status == ProposedAction.Status.APPROVED
    execute.assert_called_once_with(action.pk)
    assert telegram.sent("editMessageText")[0]["text"].startswith("Approved")


def test_pressing_approve_twice_does_not_reapprove(owner: User, telegram: FakeTelegram) -> None:
    action = _pending_action(owner)
    with mock.patch("agent.tasks.execute_action.delay"):
        handlers.handle(button(f"a:{action.pk}:n"))
        handlers.handle(button(f"a:{action.pk}:y"))

    action.refresh_from_db()
    assert action.status == ProposedAction.Status.REJECTED
    assert telegram.sent("answerCallbackQuery")[-1]["text"] == "Action is already rejected."


def test_done_and_snooze_buttons(owner: User) -> None:
    done = Commitment.objects.create(user=owner, title="Call mom")
    later = Commitment.objects.create(user=owner, title="Gym", reminded_at=timezone.now())

    handlers.handle(button(f"c:{done.pk}:done"))
    handlers.handle(button(f"c:{later.pk}:snooze"))

    done.refresh_from_db()
    later.refresh_from_db()
    assert done.status == Commitment.Status.DONE and done.completed_at
    assert later.reminded_at is None
    assert later.remind_at > timezone.now() + dt.timedelta(minutes=59)


def test_buttons_cannot_touch_another_users_data(owner: User, settings) -> None:
    settings.TELEGRAM_ALLOWED_USER_IDS = [OWNER, 222]
    victim = User.objects.create_user("victim")
    action = _pending_action(victim)
    commitment = Commitment.objects.create(user=victim, title="Private")

    handlers.handle(button(f"a:{action.pk}:y", sender=222))
    handlers.handle(button(f"c:{commitment.pk}:done", sender=222))

    action.refresh_from_db()
    commitment.refresh_from_db()
    assert action.status == ProposedAction.Status.PENDING
    assert commitment.status == Commitment.Status.OPEN


def test_finished_run_is_delivered_once_with_approval_buttons(
    owner: User, telegram: FakeTelegram
) -> None:
    action = _pending_action(owner)
    AgentRun.objects.filter(pk=action.run_id).update(status="done", reply="Proposed a prep block.")

    notify.deliver_run(action.run_id)
    notify.deliver_run(action.run_id)  # a redelivered task

    sent = telegram.sent()
    assert [m["text"] for m in sent] == [
        "Proposed a prep block.",
        "Add to your calendar?\nPrep: 14:00 to 16:00",
    ]
    buttons = sent[1]["reply_markup"]["inline_keyboard"][0]
    assert [b["callback_data"] for b in buttons] == [f"a:{action.pk}:y", f"a:{action.pk}:n"]


@pytest.mark.django_db
def test_webhook_checks_the_secret(telegram: FakeTelegram) -> None:
    client = Client()
    body = json.dumps(message("hi"))
    with mock.patch("bot.views.process_update.delay") as queue:
        bad = client.post(
            "/telegram/webhook",
            body,
            content_type="application/json",
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
        )
        good = client.post(
            "/telegram/webhook",
            body,
            content_type="application/json",
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )

    assert bad.status_code == 403
    assert good.status_code == 200
    queue.assert_called_once()


def _email_action(user: User) -> ProposedAction:
    run = AgentRun.objects.create(user=user, user_message="x", model="m")
    return ProposedAction.objects.create(
        user=user, run=run, tool_use_id=f"e{run.pk}", kind="send_email",
        summary="To meera@talentco.com: Re: Interview",
        payload={"to": ["meera@talentco.com"], "subject": "Re: Interview",
                 "body": "Tuesday 11:00 works.", "thread_id": "t1", "in_reply_to": None,
                 "references": []},
    )  # fmt: skip


def test_email_prompt_shows_the_full_message_with_three_buttons(owner: User) -> None:
    action = _email_action(owner)

    text = notify.approval_prompt(action)
    buttons = [b.label for b in notify.approval_buttons(action)]

    assert "To: meera@talentco.com" in text and "Tuesday 11:00 works." in text
    assert buttons == ["Send", "Save draft", "Discard"]


def test_save_draft_button_approves_as_draft(owner: User, telegram: FakeTelegram) -> None:
    action = _email_action(owner)

    with mock.patch("agent.tasks.execute_action.delay"):
        handlers.handle(button(f"a:{action.pk}:d"))

    action.refresh_from_db()
    assert action.status == ProposedAction.Status.APPROVED and action.as_draft
    assert telegram.sent("editMessageText")[0]["text"].startswith("Saving as a draft")


def test_result_messages_name_what_happened(owner: User) -> None:
    action = _email_action(owner)
    action.status, action.as_draft = ProposedAction.Status.EXECUTED, True
    assert notify.action_result(action).startswith("Saved to your Gmail drafts")

    action.status, action.error = ProposedAction.Status.FAILED, "Gmail access wasn't granted"
    assert "didn't work" in notify.action_result(action)
    assert "Gmail access" in notify.action_result(action)


def test_webhook_command_registers_the_public_address(telegram: FakeTelegram, settings) -> None:
    settings.PUBLIC_BASE_URL = "https://daypilot.example.com"

    call_command("telegram_webhook")

    assert telegram.sent("setWebhook") == [
        {
            "url": "https://daypilot.example.com/telegram/webhook",
            "secret_token": "s3cret",
            "allowed_updates": ["message", "callback_query"],
        }
    ]
    assert telegram.sent("setMyCommands")  # the command menu works in webhook mode too


def test_poller_refuses_to_start_in_webhook_mode(telegram: FakeTelegram, settings) -> None:
    settings.TELEGRAM_BOT_TOKEN = "123:abc"
    settings.TELEGRAM_MODE = "webhook"

    with pytest.raises(CommandError, match="polling"):
        call_command("telegram_poll")

    assert telegram.calls == []  # deleteWebhook would have cut the server off


def test_doctor_checks_the_webhook_telegram_has(settings) -> None:
    from agent.management.commands import doctor

    settings.TELEGRAM_BOT_TOKEN = "123:abc"
    settings.TELEGRAM_ALLOWED_USER_IDS = [OWNER]
    settings.TELEGRAM_MODE = "webhook"
    settings.PUBLIC_BASE_URL = "https://daypilot.example.com"
    expected = "https://daypilot.example.com/telegram/webhook"

    def bot_api(info: dict[str, Any]) -> Any:
        replies = {"getMe": {"username": "daypilot_bot"}, "getWebhookInfo": info}
        return mock.patch("bot.client.call", lambda method, _: replies[method])

    with bot_api({"url": expected}):
        assert doctor._telegram().endswith(f"webhook at {expected}")
    with bot_api({"url": ""}), pytest.raises(doctor.Problem, match="not set"):
        doctor._telegram()
    with (
        bot_api({"url": expected, "last_error_message": "Connection refused"}),
        pytest.raises(doctor.Problem, match="Connection refused"),
    ):
        doctor._telegram()
