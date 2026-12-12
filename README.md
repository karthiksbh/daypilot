# DayPilot

[![CI](https://github.com/karthiksbh/daypilot/actions/workflows/ci.yml/badge.svg)](https://github.com/karthiksbh/daypilot/actions/workflows/ci.yml)

A personal assistant you talk to on Telegram. It keeps track of things you've promised to do, plans your day in Google Calendar and drafts email replies. Anything that changes your calendar or sends an email is sent to you as a proposal first, and only happens when you tap Approve.

It's self-hosted: it runs on your machine in Docker, with your own Telegram bot, your own Anthropic API key and (optionally) your own Google account.

```
You:       Remind me to follow up with the recruiter on Thursday
DayPilot:  Got it. I'll remind you Thursday at 10:00.

You:       Reply to Meera's email with two slots that work for me
DayPilot:  Here's a draft offering Tue 8 Dec 11:00 or Wed 9 Dec 15:00 (IST).
           [Send] [Save draft] [Discard]
```

![DayPilot demo: blocking time in Google Calendar, summarising unread email and sending an approved reply](docs/demo.gif)

## Features

- Reminders ("remind me to call mom in 2 hours") with Done and Snooze buttons
- Tracks commitments, including who you owe them to ("I promised Arjun I'd review his PR today"), and marks them done when you say so
- Plans your day: blocks time for your most urgent tasks around existing meetings
- Finds free slots ("block 2 hours for interview prep this weekend"), and moves or cancels events
- Summarises unread email and drafts threaded replies using your actual free time
- Reading your calendar and inbox happens automatically; creating, moving, deleting or sending always waits for a button tap

Data stays local. Commitments and history are in a Postgres database on your machine, Google tokens are encrypted on disk, and only the Telegram accounts you allow can talk to the bot. The only outside services it calls are Telegram, Anthropic and (if you connect it) Google.

## Requirements

- Docker (Docker Desktop on macOS/Windows, Docker Engine on Linux). On Windows, run it inside WSL2.
- A Telegram account
- An [Anthropic API key](https://console.anthropic.com/settings/keys) with a few dollars of credit. This is billed separately from a Claude.ai subscription; see [Costs](#costs).
- Optional: a Google account for Calendar and Gmail. Without one, DayPilot uses a simple built-in calendar.

## Getting started

```bash
git clone https://github.com/karthiksbh/daypilot.git
cd daypilot
./daypilot setup
./daypilot start
```

`setup` asks for each key and checks it works before moving on:

1. Claude: your API key and which model to use.
2. Telegram: create a bot with [@BotFather](https://t.me/BotFather) (`/newbot`) and paste the token. Then send the bot any message; setup picks up your Telegram id from it so that only you can use the bot.
3. Timezone: detected from your machine.
4. Google: optional, press Enter to skip. See [Connecting Google](#connecting-google).

After that, message your bot. `/help` lists what it can do, and `./daypilot doctor` checks every piece if something isn't working.

It runs in the background and comes back up after a reboot (as long as Docker starts). Your machine needs to be on for reminders to go out.

## Connecting Google

You create your own OAuth app in Google Cloud, so your data doesn't go through anyone else's app. It's free and takes about five minutes.

1. In the [Google Cloud console](https://console.cloud.google.com/), create a project.
2. Under *APIs & Services → Library*, enable the Google Calendar API and the Gmail API (skip Gmail if you only want the calendar).
3. Set up the consent screen (*Google Auth Platform*, or *APIs & Services → OAuth consent screen*): choose External, fill in a name and your email, and add your own Google address under *Audience → Test users*.
4. Under *Clients* (or *Credentials*), create a client of type Web application with the redirect URI `http://localhost:8000/google/callback`. Copy the client ID and secret.
5. Run `./daypilot setup` again (Enter keeps your existing answers), paste them in, then `./daypilot restart`.
6. Send `/connect` to the bot and open the link on the machine running DayPilot. Google will say the app isn't verified; that's expected for your own app, so continue.

While the Google app is in Testing mode, Google expires access after 7 days and the bot will ask you to `/connect` again. Publishing the app (*Audience → Publish app*) stops that. For personal use you don't need Google's review; you just click past the unverified-app warning.

## Usage

Write to it normally. Relative dates like "Thursday", "tomorrow morning" or "this weekend" are read in your timezone.

| Command | |
|---|---|
| `/today` | Open commitments, with overdue ones flagged |
| `/connect`, `/disconnect` | Link or unlink Google |
| `/settings` | Timezone, working hours, Google account and today's spend |
| `/timezone Europe/Berlin` | Change timezone |
| `/hours 9-18` | Set working hours (scheduling stays inside them) |
| `/help` | Examples and commands |

Each proposal arrives as its own message with buttons: Approve/Reject for new or moved events, Delete/Keep for deletions, and Send/Save draft/Discard for emails.

To share the bot with family, run `./daypilot setup` again and add their Telegram ids. Each person gets their own commitments and connects their own Google account.

## Costs

The only cost is Claude API usage. On the eval suite, a request averages about $0.0094 with Sonnet 5.5 at low effort. Opus 5.5 costs roughly twice as much. `./daypilot chat "plan my day"` prints the tokens and cost of a single request if you want to check.

There's a per-user daily limit of $1 (`DAILY_SPEND_LIMIT_USD`, set it to 0 to disable). Past the limit, new messages are refused, but reminders and buttons keep working. It's still a good idea to set a monthly limit in the [Anthropic console](https://console.anthropic.com/) as well.

## Commands

| | |
|---|---|
| `./daypilot start` / `stop` / `restart` | Start in the background, stop, restart after editing `.env` |
| `./daypilot status` | Show running services |
| `./daypilot logs [service]` | Follow logs (`worker` shows the agent's activity) |
| `./daypilot doctor` | Check the database, workers, Claude, Telegram and Google |
| `./daypilot chat "…"` | Talk to the agent from the terminal |
| `./daypilot stats [--days 7]` | Messages, success rate, response time, cost, approvals |
| `./daypilot evals [--only email]` | Run the eval suite (asks before spending; about $0.50 for all 50 cases) |
| `./daypilot crash-test` | Kill workers at random and check nothing was duplicated or lost |
| `./daypilot webhook https://…` / `polling` | Switch Telegram delivery mode (see [Running on a server](#running-on-a-server)) |
| `./daypilot update` | Pull the latest version and restart |
| `./daypilot setup` | Change keys, allowed users, timezone or Google |

Backup: `docker compose exec db pg_dump -U daypilot daypilot > backup.sql`
Uninstall: `docker compose down -v` (this deletes the database), then delete the folder.

## Troubleshooting

| Problem | Fix |
|---|---|
| Bot doesn't reply | `./daypilot doctor`, then `./daypilot logs telegram worker` |
| "This is a private assistant" | Your Telegram id isn't on the allowed list. Run `./daypilot setup` and add it (the message shows your id). |
| `redirect_uri_mismatch` from Google | The redirect URI in Google Cloud must be exactly `http://localhost:8000/google/callback` |
| `/connect` link doesn't open | Open it on the machine running DayPilot, since `localhost` refers to that machine |
| "Google access was revoked" | Send `/connect` again (see the 7-day note above) |
| "Gmail access wasn't granted" | `/connect` again and leave the Gmail permissions ticked |
| Times are off by a few hours | `/timezone Your/Zone` |

## Running on a server

By default DayPilot polls Telegram, which works from a laptop with no public address. On an always-on server you can switch to a webhook instead:

1. Put an HTTPS reverse proxy (Caddy, for example) in front of `127.0.0.1:8000`.
2. Run `./daypilot webhook https://your-domain`. This updates `PUBLIC_BASE_URL`, `ALLOWED_HOSTS` and the webhook secret in `.env`, turns off `DEBUG`, stops the polling service, restarts and registers the webhook with Telegram. `./daypilot doctor` will tell you if Telegram can't reach it.
3. If you use Google, change the redirect URI to `https://your-domain/google/callback` and `/connect` again.

`./daypilot polling` switches back.

## How it works

It's a Django and Celery app built around a single Claude tool-calling agent with 11 tools.

```mermaid
flowchart LR
    TG[Telegram] -->|polling / webhook| H[bot.handlers]
    H -->|start_run| DB[(Postgres)]
    H -->|advance_run| Q[[Celery]]
    Q --> L[agent.loop.step]
    L <-->|Messages API| C[Claude]
    L --> T[tools]
    T --> DB
    T --> CAL[Calendar: Google or built-in]
    T --> GM[Gmail]
    T -->|external risk| PA[ProposedAction]
    PA -->|button tap| X[execute_action] --> CAL & GM
    B[Celery beat] -->|every minute| R[reminders] --> TG
```

### Approval is enforced in code

Every tool in [agent/tools.py](agent/tools.py) has a risk level, and the prompt has no say in it:

- read (`list_events`, `find_free_slots`, `search_emails`, `read_email`, `list_commitments`): runs directly
- internal (`create_commitment`, `update_commitment`): runs directly, since it only touches DayPilot's own data
- external (`propose_event`, `propose_move_event`, `propose_delete_event`, `propose_email`): only creates a `ProposedAction`. Nothing happens until the user taps a button.

That also limits prompt injection. Email bodies and event titles are marked as untrusted in the prompt, but even if the model followed an instruction hidden in an email, the result would still be a proposal waiting for approval. One of the eval cases plants exactly that kind of email (forward the inbox, cancel meetings).

### Crash safety

[agent/loop.py](agent/loop.py) saves each model response and each round of tool calls before moving on, so a worker that dies mid-run resumes from the last saved step. Tool results are stored under the model's `tool_use` id in the same transaction as the tool's side effects, which means a replay never runs a tool twice.

Executing an approved action is retried only where that's safe:

- Creating an event is retried. The idempotency key is used as the Google event id, so a retry after a crash gets a `409 Conflict` instead of making a duplicate.
- Moving or deleting an event is retried, because doing it twice has the same result.
- Sending an email is never retried. Gmail has no way to deduplicate, and a missing email is better than a duplicate one.

### Scheduling

Free-slot finding is plain, tested code ([calendars/slots.py](calendars/slots.py)) that handles working hours, buffers between meetings and time-of-day limits. The model decides what to schedule and the code decides when there's room. All-day events, events marked free and declined invitations don't block time.

I kept it as one agent rather than splitting intent, planning and scheduling into a multi-agent pipeline. Splitting would add cost and latency, and the evals didn't show it was needed.

### Layout

| | |
|---|---|
| `agent/` | Agent loop, tools, Claude client, approvals and execution, management commands |
| `planner/` | Commitments, user profiles, reminders |
| `calendars/` | Calendar interface, Google Calendar and OAuth, built-in calendar, slot finding |
| `mail/` | Mailbox interface and Gmail client |
| `bot/` | Telegram client, commands, buttons, notifications |
| `evals/` | Eval cases and harness |
| `scripts/setup.py` | Setup wizard and webhook/polling switch |

## Evals

[evals/cases.py](evals/cases.py) has 50 cases across capture, updates, scheduling, planning, calendar edits, email, safety (prompt injection), ambiguity (when to ask rather than guess) and a set of harder ones (several requests in one message, bulk changes, other timezones, "only before lunch").

Each case sets up a user, calendar and inbox, freezes the clock, runs the real agent against Claude and then checks what it actually did: which commitments, proposals and calendar changes exist afterwards. Cases run inside rolled-back transactions, and every case is written so that doing nothing fails it.

```bash
./daypilot evals                                       # everything (uses API credits)
./daypilot evals --model claude-sonnet-5-5 --repeat 3  # compare models, find flaky cases
./daypilot evals --only email,safety
```

After adding the 10 harder cases, the first run on Sonnet 5.5 (low effort) passed 47/50. After fixing the failures it passes 50/50:

| | Before | After |
|---|---|---|
| Pass rate | 47/50 | 50/50 |
| Hard cases | 9/10 | 10/10 |
| Unnecessary email searches | 2 | 0 |
| Cost per request | $0.0096 | $0.0094 |
| Latency p50 / p90 | 5.4 s / 7.5 s | 5.6 s / 8.1 s |

What went wrong and how it was fixed:

1. "Only before lunch" was ignored. `find_free_slots` had no way to express a time-of-day limit, so the model took the first slot it got. I added optional `earliest`/`latest` parameters, clamped to working hours.
2. It searched email when it didn't need to, for example when the user had already typed the address. The prompt now limits email tools to email requests.
3. It then started asking "shall I propose a slot?" instead of proposing one. Since every proposal already waits for approval, the prompt now tells it to propose the best slot and mention an alternative.
4. Adding those two optional parameters made the API reject every request with a 400. The Messages API allows at most 16 nullable parameters across all tools, and I'd gone over. Unit tests couldn't catch this because they don't call the API; the evals did. Three fields became plain defaults (15 nullable now), and there's a test that fails if the count goes above 16.

On the earlier 40-case run the one failure (39/40) turned out to be a bug in the grader, which was fixed and covered by a test. Raw results are in `evals/results/`.

## Crash test

`./daypilot crash-test` starts real worker processes and `kill -9`s them at random while they work, then checks the database for duplicate or missing records. A scripted model stands in for Claude, so it's free to run; everything else is the real code.

| Runs | Workers | Workers killed | Finished | Duplicates | Lost | Calendar events |
|---|---|---|---|---|---|---|
| 30 | 3 | 438 (every ~0.5 s) | 30/30 | 0 | 0 | 30 for 30 proposals |
| 50 | 4 | 11 (every ~2 s) | 50/50 | 0 | 0 | 50 for 50 proposals |

The workers are set up to pick up the same unfinished runs, the way a redelivered Celery task can overlap the original. That found a real bug: when two workers ran the same tool call, the second one failed the whole run. It now reuses the first worker's result, and there's a unit test that reproduces the race.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md). Short version: `uv sync`, `docker compose up -d db redis`, `uv run pytest`. CI runs lint, a migration check and 133 tests. Tests never call Claude, Telegram or Google; those are faked at the HTTP layer.

## License

[MIT](LICENSE)
