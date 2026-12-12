# DayPilot

[![CI](https://github.com/karthiksbh/daypilot/actions/workflows/ci.yml/badge.svg)](https://github.com/karthiksbh/daypilot/actions/workflows/ci.yml)

**Your own AI assistant on Telegram that tracks what you've committed to, plans your day in Google Calendar, and drafts your emails, and never acts without your approval.**

Self-hosted and open source: it runs on your computer, with your own Telegram bot, your own Claude API key and your own Google account.

> **You:** Remind me to follow up with the recruiter on Thursday
> **DayPilot:** Got it. I'll remind you Thursday at 10:00.
>
> **You:** Reply to Meera's email with two slots that work for me
> **DayPilot:** Here's a draft offering Tue 8 Dec 11:00 or Wed 9 Dec 15:00 (IST).
> *Send this email?* **[Send]** **[Save draft]** **[Discard]**

<!-- Add a 20-second demo GIF here: message → proposal → tap Approve → event in Google Calendar. -->

## What it can do

| Ask | You get |
|---|---|
| "Remind me to call mom in 2 hours" | A reminder on time, with **Done / Snooze 1h** buttons |
| "I promised Arjun I'd review his PR today" | A tracked follow-up with who it's owed to and when |
| "I just emailed the recruiter" | That commitment marked done |
| "Plan my day" | Time blocks for your most urgent tasks, around your meetings, to **Approve / Reject** |
| "Block 2 hours for interview prep this weekend" | A free slot found and proposed |
| "Move my gym session tomorrow to 5pm" / "Cancel my 3pm review" | The change proposed, applied only when you approve |
| "Summarize my unread emails" | A summary; nothing is sent or changed |
| "Reply to Meera's email with two slots that work for me" | A threaded reply using your real free time, to **Send / Save draft / Discard** |

**Nothing touches your calendar or inbox without a tap from you.** Reading is automatic; changing anything is always a proposal with buttons.

## Your data stays yours

- Everything runs on your machine in Docker. Commitments, history and settings live in a local Postgres database.
- DayPilot talks only to Telegram (your messages), Anthropic (to run Claude) and Google (only if you connect it).
- Google tokens are encrypted on disk. Only Telegram accounts you allow can use your bot.
- No account, no telemetry, no server of ours. There is no "ours".

## What you need

- **Docker** ([Docker Desktop](https://www.docker.com/products/docker-desktop/) on macOS and Windows, or Docker Engine on Linux). On Windows, run DayPilot inside WSL2.
- **A Telegram account.**
- **An Anthropic API key** with a few dollars of credit ([console.anthropic.com](https://console.anthropic.com/settings/keys)). API usage is billed separately from Claude.ai plans; see [Costs](#costs).
- **Optional: a Google account** for Calendar and Gmail. Without it, DayPilot uses a built-in calendar.

## Quick start

```bash
git clone https://github.com/karthiksbh/daypilot.git
cd daypilot
./daypilot setup
./daypilot start
```

`setup` walks you through everything and checks each key as you enter it:

1. **Claude**: paste your API key and pick a model.
2. **Telegram**: create a bot with [@BotFather](https://t.me/BotFather) (`/newbot`), paste its token, then send your new bot a message. Setup detects your Telegram id from it, so only you can use the bot.
3. **Timezone**: detected from your computer; press Enter to accept.
4. **Google**: optional; press Enter to skip, or see [Connect Google](#connect-google).

Then message your bot on Telegram. Send `/help` to see what it can do, and run `./daypilot doctor` if anything seems off.

DayPilot keeps running in the background and restarts with your computer (while Docker is running). Your computer has to be on for reminders to arrive.

## Connect Google

This takes about 5 minutes and is free. You create your own Google "app" so your data never passes through anyone else's.

1. Open the [Google Cloud console](https://console.cloud.google.com/) and create a project (any name, e.g. "DayPilot").
2. **Enable the APIs.** Go to *APIs & Services → Library* and enable **Google Calendar API** and **Gmail API**. Skip Gmail if you only want the calendar.
3. **Set up the consent screen.** Go to *Google Auth Platform* (or *APIs & Services → OAuth consent screen*):
   - choose **External**, give it a name, and enter your email;
   - under **Audience → Test users**, add your own Google address.
4. **Create the client.** Go to *Clients* (or *Credentials*) → **Create client** → **Web application**:
   - add the authorised redirect URI exactly: `http://localhost:8000/google/callback`;
   - copy the **Client ID** and **Client secret**.
5. Run `./daypilot setup` again (Enter keeps your other answers), paste both, then `./daypilot restart`.
6. In Telegram, send `/connect` and **open the link on the same computer that runs DayPilot**. Google will warn that the app isn't verified. That's expected, because it's your own app: choose *Continue*.

**Reconnecting weekly:** while your Google app is in "Testing" mode, Google expires its access after 7 days, and DayPilot will ask you to `/connect` again. To avoid this, publish the app (*Audience → Publish app*). For personal use you only click through the "unverified app" warning; Google's review is only needed to offer it to the public.

## Using it

Talk to it in plain language. It understands relative dates ("Thursday", "tomorrow morning", "at 3", "this weekend") in your timezone.

| Command | Does |
|---|---|
| `/today` | Your open commitments; overdue ones flagged |
| `/connect` · `/disconnect` | Link or unlink Google Calendar and Gmail |
| `/settings` | Your timezone, working hours and Google account |
| `/timezone Europe/Berlin` | Change your timezone |
| `/hours 9-18` | Set working hours; scheduling stays inside them |
| `/help` | Examples and commands |

**Buttons:** proposals arrive as separate messages. *Approve / Reject* for new or moved events, *Delete / Keep* for deletions, *Send / Save draft / Discard* for emails. Reminders come with *Done / Snooze 1h*.

**Sharing with family:** run `./daypilot setup` again and add their Telegram ids. Each person gets their own commitments and connects their own Google account.

## Costs

DayPilot is free. You pay Anthropic for Claude usage:

- each message you send is a short conversation of a few Claude calls;
- `./daypilot chat "plan my day"` prints the exact tokens and cost of one request;
- choosing **Claude Sonnet 5.5** during setup roughly halves the cost compared with Opus 5.5;
- measured on the eval suite: about **$0.0094 per request** on Sonnet 5.5 at low effort;
- DayPilot stops taking new messages once a user has spent **$1 in a day** (`DAILY_SPEND_LIMIT_USD`, 0 for no limit); reminders and buttons keep working, and `/settings` shows today's spend;
- also set a monthly limit in the [Anthropic console](https://console.anthropic.com/) as a second safety net.

Telegram and Google are free.

## Managing DayPilot

| Command | Does |
|---|---|
| `./daypilot start` · `stop` · `restart` | Run it in the background, stop it, apply `.env` changes |
| `./daypilot status` | Which services are running |
| `./daypilot logs [service]` | Follow logs (`worker` shows what the agent is doing) |
| `./daypilot doctor` | Check the database, workers, Claude, Telegram and Google |
| `./daypilot chat "…"` | Talk to the agent from the terminal |
| `./daypilot stats [--days 7]` | Messages handled, success rate, response time, cost, approvals |
| `./daypilot evals [--only email]` | Run the eval suite against Claude (asks before spending; about $0.50 for all 50 cases) |
| `./daypilot crash-test` | Kill workers at random mid-work and check nothing doubled (free) |
| `./daypilot webhook https://…` · `polling` | Receive Telegram messages on a server, or go back to polling (see [Running on a server](#running-on-a-server)) |
| `./daypilot update` | Pull the latest version and restart |
| `./daypilot setup` | Change keys, allowed users, timezone or Google |

**Backup:** `docker compose exec db pg_dump -U daypilot daypilot > backup.sql`
**Remove everything:** `docker compose down -v` (deletes the database) and delete the folder.

## Troubleshooting

| Problem | Fix |
|---|---|
| The bot doesn't reply | `./daypilot doctor`, then `./daypilot logs telegram worker` |
| "This is a private assistant" | Your Telegram id isn't allowed: run `./daypilot setup` and add it (the message shows the id) |
| Google says `redirect_uri_mismatch` | The redirect URI in Google Cloud must be exactly `http://localhost:8000/google/callback` |
| The `/connect` link won't open | Open it on the computer running DayPilot; `localhost` means that machine |
| "Google access was revoked" | Send `/connect` again (see *Reconnecting weekly* above) |
| "Gmail access wasn't granted" | Send `/connect` again and leave the Gmail boxes ticked |
| Times are off by hours | `/timezone Your/Zone` |

## Running on a server

To run it on an always-on machine instead of your laptop:

1. Give the server an HTTPS address, with a reverse proxy such as Caddy in front of `127.0.0.1:8000`.
2. Switch Telegram from polling to a webhook:

```bash
./daypilot webhook https://your-domain
```

This sets `PUBLIC_BASE_URL`, `ALLOWED_HOSTS` and a random `TELEGRAM_WEBHOOK_SECRET` in `.env`, turns `DEBUG` off, stops the polling service, restarts DayPilot and registers the webhook with Telegram. `./daypilot doctor` then confirms Telegram can reach it.

3. If you use Google, change the redirect URI in Google Cloud to `https://your-domain/google/callback` and send `/connect` again (the command reminds you).

`./daypilot polling` switches back to polling on localhost. The development web server is fine behind the proxy for personal use.

---

## How it works

DayPilot is a Django + Celery app around one Claude tool-calling agent with eleven tools.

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

**Approval is enforced in code, not in the prompt.** Every tool has a risk level ([agent/tools.py](agent/tools.py)):

| Risk | Tools | What happens |
|---|---|---|
| read | `list_events`, `find_free_slots`, `search_emails`, `read_email`, `list_commitments` | runs |
| internal | `create_commitment`, `update_commitment` | runs (DayPilot's own data) |
| external | `propose_event`, `propose_move_event`, `propose_delete_event`, `propose_email` | creates a `ProposedAction`; runs only after a button tap |

**Crash-safe agent loop.** Each model call and each round of tool calls is saved before the next begins ([agent/loop.py](agent/loop.py)). A worker killed mid-run resumes from the last saved step. Tool calls are recorded under the model's `tool_use` id in the same transaction as their effects, so a replay never runs a tool twice.

**Retries match what's safe:**

| Action | After a crash mid-call | Why |
|---|---|---|
| Create event | retried, no duplicate | the idempotency key becomes the Google event id, so a retry gets `409 Conflict` |
| Move / delete event | retried | setting the same time, or deleting a deleted event, is harmless |
| Send email | **never resent** | Gmail can't deduplicate; a missing email beats a duplicate one |

**Prompt injection can't act on its own.** Email bodies and event titles are labelled untrusted, the prompt says never to follow them, and anything they "ask for" still needs your tap. An eval case plants an email telling the assistant to forward the inbox and cancel meetings.

**Scheduling is code.** Free-slot finding is a pure, tested function with meeting buffers and working hours ([calendars/slots.py](calendars/slots.py)). The model decides *what* to schedule; code decides *when* is free. All-day, "free" and declined events never block time.

**Why one agent?** Intent, planning and scheduling are one tool-calling loop instead of a multi-agent pipeline. Splitting them adds cost and latency with no measured accuracy gain, and the eval set is how that would be revisited.

| Folder | Owns |
|---|---|
| `agent/` | agent loop, tools, Claude client, approval and execution, evals command |
| `planner/` | commitments, user profile, reminder sweep |
| `calendars/` | calendar interface, Google OAuth and Calendar, built-in calendar, slot finding |
| `mail/` | mailbox interface and Gmail client |
| `bot/` | Telegram client, commands, buttons, notifications |
| `evals/` | eval cases and harness |
| `scripts/setup.py` | the setup wizard |

## Evals

[evals/cases.py](evals/cases.py) has 50 realistic requests in nine categories:
- capture
- update
- scheduling
- planning
- calendar edits
- email
- safety (prompt injection in events, tasks and email)
- ambiguity (when to ask instead of guessing)
- hard (several requests at once, bulk changes, other timezones, time-of-day limits)

Each case:
- sets up a user, calendar and inbox;
- freezes the clock;
- runs the real agent;
- grades what it *did* (commitments, proposals, calendar) with deterministic checks.

Cases run in rolled-back transactions, and none can be passed by doing nothing.

```bash
./daypilot evals                                       # all cases (costs API credits)
./daypilot evals --model claude-sonnet-5-5 --repeat 3  # compare models, spot flaky cases
./daypilot evals --only email,safety
```

The suite grew to **50 cases**: 10 harder ones were added (two requests in one message, bulk updates, "9am New York time", "only before lunch", relative moves, questions that should change nothing). Then the failures were fixed and the suite re-run:

| Claude Sonnet 5.5, low effort | Before | After |
|---|---|---|
| **Pass rate** | 47/50 (94%) | **50/50 (100%)** |
| Hard cases | 9/10 | **10/10** |
| Needless email searches | 2 | **0** |
| Cost per request | $0.0096 | **$0.0094** |
| Latency p50 / p90 | 5.4 s / 7.5 s | 5.6 s / 8.1 s |

What the failures taught, and what changed:

1. **"Only before lunch" was ignored**, because `find_free_slots` couldn't express a time-of-day limit, so Claude took the first slot offered. *Fix in code:* optional `earliest`/`latest` on the tool, clamped to working hours.
2. **It searched email it didn't need** (an address the user had typed; a task that mentioned email). *Fix in the prompt:* use email tools only for email requests.
3. **Then it asked "shall I propose one?" instead of proposing.** *Fix in the prompt:* every proposal already waits for approval, so propose the best slot and mention an alternative.
4. **Adding two optional tool parameters made the API reject every request (400).** The Messages API allows at most 16 nullable parameters across all tools combined. The evals caught it; unit tests couldn't, since they don't call the API. *Fix:* three fields became plain defaults (15 nullable now), plus a test that fails above 16.

Earlier, the first 40-case run scored 39/40; that one failure was a grader bug (it counted a proposal the case set up as the agent's own), fixed and covered by a test. *(Results in `evals/results/`, December 2026.)*

## Crash safety, tested live

`./daypilot crash-test` runs real worker processes and `kill -9`s them at random while they work, then checks the database. A scripted model stands in for Claude, so it costs nothing; everything else is the real code.

| Runs | Workers | Workers killed | Finished | Duplicate records | Lost records | Calendar events |
|---|---|---|---|---|---|---|
| 30 | 3 | 438 (every ~0.5 s) | 30/30 | **0** | **0** | 30 for 30 proposals |
| 50 | 4 | 11 (every ~2 s) | 50/50 | **0** | **0** | 50 for 50 proposals |

Workers deliberately pick up the same unfinished runs, like a redelivered task overlapping the original. This exposed a real gap: two workers running the same tool call made the second one fail the run. It now reuses the first one's result; a unit test reproduces the race and fails without the fix.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md). In short: `uv sync`, `docker compose up -d db redis`, `uv run pytest`. CI runs lint, a migration check and 133 tests; Claude, Telegram and Google are faked at the HTTP boundary.

## Limitations

- English only; text messages only (no voice yet).
- Gmail access is a Google "restricted" scope: fine for your own app, but a public hosted version would need Google's security review.
- Eval cases are hand-written; real mistakes make the best new cases (contributions welcome).

## License

[MIT](LICENSE)
