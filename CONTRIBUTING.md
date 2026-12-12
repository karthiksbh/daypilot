# Contributing to DayPilot

Thanks for helping. Bug reports, eval cases and small focused PRs are all welcome.

## Development setup

You need [uv](https://docs.astral.sh/uv/) and Docker.

```bash
uv sync
cp .env.example .env            # or ./daypilot setup
docker compose up -d db redis   # Postgres on :5433, Redis on :6380 (localhost only)
uv run python manage.py migrate
uv run pytest
```

Run the agent without Telegram: `uv run python manage.py chat "plan my day"`.

## Before opening a PR

```bash
uv run ruff check . && uv run ruff format --check .
uv run python manage.py makemigrations --check --dry-run
uv run pytest
```

CI runs the same commands. Tests never call Claude, Telegram or Google; those are faked at the HTTP boundary.

## Where things go

| You want to… | Change |
|---|---|
| Add an agent tool | `agent/tools.py`: a Pydantic input model, a handler, and a `Tool(...)` entry with the right risk level. Anything that touches the outside world must be `EXTERNAL` and create a `ProposedAction`. |
| Run an approved action | `agent/actions.py` `_perform`, plus a prompt and buttons in `bot/notify.py`. Decide whether it's safe to retry (`_REPEATABLE`). |
| Add a calendar or mail provider | Implement `CalendarBackend` (`calendars/backends.py`) or `Mailbox` (`mail/__init__.py`). |
| Add a Telegram command | `bot/handlers.py`: `COMMANDS` and `_command`. |
| Change the agent's behaviour | `agent/prompts/system.md`, then run the evals. |

## Evals

If you change the prompt or a tool, run the evals before and after and put both pass rates in the PR:

```bash
./daypilot evals --only scheduling,email
```

Found a message DayPilot gets wrong? The most useful contribution is a new case in `evals/cases.py` that fails today. Each case should check what the agent *did*, and must not pass when the agent does nothing.

## Security

Please report security problems privately (GitHub's "Report a vulnerability" on the repository) rather than in a public issue.
