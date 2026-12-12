"""The setup wizard's .env handling and the Telegram settings commands."""

import datetime as dt
from unittest import mock

import pytest
from django.contrib.auth.models import User

from planner.models import Profile
from scripts import setup


def test_env_round_trips_in_template_order_and_keeps_unknown_keys() -> None:
    values = {"TELEGRAM_BOT_TOKEN": "123:abc", "ANTHROPIC_API_KEY": "sk-1", "MY_EXTRA": "x"}

    text = setup.render_env(values)

    assert setup.parse_env(text) == {**{k: "" for _, k in setup.TEMPLATE if k}, **values}
    assert text.index("ANTHROPIC_API_KEY=") < text.index("TELEGRAM_BOT_TOKEN=")
    assert text.rstrip().endswith("MY_EXTRA=x")


def test_parse_ignores_comments_and_blank_lines() -> None:
    assert setup.parse_env("# hi\n\nA=1\n  B = two words \nnot a pair\n") == {
        "A": "1",
        "B": "two words",
    }


def test_generated_secrets_are_never_replaced() -> None:
    values = {"TOKEN_ENCRYPTION_KEY": "existing-key", "AGENT_MODEL": "claude-sonnet-5-5"}

    setup.fill_generated(values)

    assert values["TOKEN_ENCRYPTION_KEY"] == "existing-key"  # replacing it would disconnect Google
    assert values["AGENT_MODEL"] == "claude-sonnet-5-5"
    assert len(values["SECRET_KEY"]) > 40
    assert values["DATABASE_URL"].startswith("postgres://")


def test_env_file_is_private(tmp_path) -> None:
    with mock.patch.object(setup, "ENV_PATH", tmp_path / ".env"):
        setup.write_env({"ANTHROPIC_API_KEY": "sk-1"})
        assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600


def test_wizard_finds_the_owner_from_their_first_message() -> None:
    updates = [{"message": {"from": {"id": 5, "is_bot": True}}},
               {"message": {"from": {"id": 42, "first_name": "Asha"}}}]  # fmt: skip
    with mock.patch.object(setup, "telegram", side_effect=[True, updates]):
        assert setup.wait_for_first_message("token")["id"] == 42


@pytest.fixture
def asha(db: None) -> User:
    user = User.objects.create_user("asha")
    Profile.objects.create(user=user)
    return user


def test_new_profiles_use_the_configured_timezone(db: None, settings) -> None:
    settings.DEFAULT_TIMEZONE = "Europe/Berlin"
    user = User.objects.create_user("new")

    assert Profile.objects.create(user=user).timezone == "Europe/Berlin"


def test_timezone_command(asha: User) -> None:
    from bot.handlers import _command

    assert "Timezone set to America/New_York" in _command(asha, "/timezone America/New_York")
    assert "Send a timezone name" in _command(asha, "/timezone Mars/Olympus")
    assert Profile.objects.get(user=asha).timezone == "America/New_York"


def test_hours_command(asha: User) -> None:
    from bot.handlers import _command

    assert "08:30-17:30" in _command(asha, "/hours 8:30-17:30")
    for bad in ("/hours 18-9", "/hours 25-26", "/hours soon"):
        assert "Send working hours like" in _command(asha, bad)
    profile = Profile.objects.get(user=asha)
    assert (profile.workday_start, profile.workday_end) == (dt.time(8, 30), dt.time(17, 30))


def test_settings_and_unknown_commands(asha: User) -> None:
    from bot.handlers import _command

    assert "Google: not connected" in _command(asha, "/settings")
    assert "/timezone" in _command(asha, "/help@daypilot_bot")
    assert "don't know that command" in _command(asha, "/launch")


def test_webhook_mode_serves_the_public_address_without_debug_pages() -> None:
    values = {"DEBUG": "true", "PUBLIC_BASE_URL": "http://localhost:8000"}

    setup.use_webhook(values, " https://daypilot.example.com/ ")

    assert values["TELEGRAM_MODE"] == "webhook"
    assert values["PUBLIC_BASE_URL"] == "https://daypilot.example.com"
    assert values["ALLOWED_HOSTS"] == "localhost,127.0.0.1,daypilot.example.com"
    assert "DEBUG" not in values
    assert len(values["TELEGRAM_WEBHOOK_SECRET"]) > 30


def test_webhook_mode_keeps_an_existing_secret_and_rejects_bad_addresses() -> None:
    values = {"TELEGRAM_WEBHOOK_SECRET": "already-set"}

    setup.use_webhook(values, "https://daypilot.example.com")

    assert values["TELEGRAM_WEBHOOK_SECRET"] == "already-set"  # Telegram has this one registered
    for bad in ("http://daypilot.example.com", "daypilot.example.com", "https://x.com/bot"):
        with pytest.raises(ValueError):
            setup.use_webhook({}, bad)


def test_polling_mode_goes_back_to_localhost() -> None:
    values: dict[str, str] = {}
    setup.use_webhook(values, "https://daypilot.example.com")

    setup.use_polling(values)

    assert values["TELEGRAM_MODE"] == "polling"
    assert values["PUBLIC_BASE_URL"] == "http://localhost:8000"
    assert "ALLOWED_HOSTS" not in values  # the localhost-only default applies again


def test_switching_mode_saves_env_and_says_to_move_the_google_redirect(tmp_path, capsys) -> None:
    env = tmp_path / ".env"
    env.write_text("GOOGLE_CLIENT_ID=abc\nTELEGRAM_BOT_TOKEN=123:abc\n")
    with mock.patch.object(setup, "ENV_PATH", env):
        assert setup.switch_mode(["webhook", "https://daypilot.example.com"]) == 0
        assert setup.switch_mode(["webhook", "http://insecure.example.com"]) == 1
        assert setup.switch_mode(["sideways"]) == 1

    saved = setup.parse_env(env.read_text())
    assert saved["TELEGRAM_MODE"] == "webhook"
    assert saved["TELEGRAM_BOT_TOKEN"] == "123:abc"
    assert "https://daypilot.example.com/google/callback" in capsys.readouterr().out


def test_wizard_does_not_poll_telegram_in_webhook_mode() -> None:
    values = {"TELEGRAM_MODE": "webhook", "TELEGRAM_BOT_TOKEN": "123:abc"}
    answers = iter(["", "42", ""])  # keep the token, type an id, nobody else
    with (
        mock.patch.object(setup, "telegram", return_value={"username": "daypilot_bot"}),
        mock.patch.object(setup, "wait_for_first_message") as wait,
        mock.patch.object(setup, "ask", side_effect=lambda *a, **k: next(answers) or a[1]),
    ):
        setup.setup_telegram(values)

    wait.assert_not_called()  # getUpdates would remove the registered webhook
    assert values["TELEGRAM_ALLOWED_USER_IDS"] == "42"
