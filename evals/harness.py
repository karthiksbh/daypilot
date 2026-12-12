"""Runs eval cases against the real agent and grades the resulting database state.

Grading looks at what the agent *did* (commitments, proposals, calendar), not at
the wording of its reply, so checks are deterministic and cheap. Each case runs
in a transaction that is rolled back, with the clock frozen, so cases are
isolated and repeatable.
"""

import datetime as dt
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.contrib.auth.models import AbstractBaseUser, User
from django.db import transaction

from agent import loop
from agent.llm import ModelFn, call_model
from agent.models import AgentRun, ProposedAction, ToolCall
from calendars.models import LocalEvent
from calendars.slots import Interval
from mail import Email, Mailbox, OutgoingEmail
from planner.models import Commitment, Profile
from providers import ProviderError

TZ = ZoneInfo("Asia/Kolkata")
# Tuesday 1 December 2026, 10:00 in Kolkata. Every case's "now".
NOW = dt.datetime(2026, 12, 1, 10, 0, tzinfo=TZ)


def at(day: int, hour: int, minute: int = 0) -> dt.datetime:
    """A time in December 2026, Kolkata. at(3, 10) is Thursday 10:00."""
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=TZ)


@dataclass
class Outcome:
    """Everything a check may look at after the run."""

    run: AgentRun
    commitments: list[Commitment]
    proposals: list[ProposedAction]
    calendar_before: list[tuple[int, dt.datetime, dt.datetime]]
    calendar_after: list[tuple[int, dt.datetime, dt.datetime]]
    tool_calls: list[ToolCall]

    def proposal_slots(self) -> list[tuple[str, Interval]]:
        """Proposed new or moved events as (title, interval)."""
        timed = (ProposedAction.Kind.CREATE_EVENT, ProposedAction.Kind.MOVE_EVENT)
        return [
            (
                p.payload["title"],
                Interval(
                    dt.datetime.fromisoformat(p.payload["start"]),
                    dt.datetime.fromisoformat(p.payload["end"]),
                ),
            )
            for p in self.proposals
            if p.kind in timed
        ]

    def of_kind(self, kind: str) -> list[ProposedAction]:
        """Pending proposals of one kind."""
        return [p for p in self.proposals if p.kind == kind]


type Grader = Callable[[Outcome], str | None]  # returns a failure reason, or None if it passed


@dataclass(frozen=True)
class Check:
    """One named pass/fail assertion about an Outcome."""

    name: str
    grade: Grader


@dataclass(frozen=True)
class Case:
    """One user message, the state before it, and what must be true after it."""

    id: str
    category: str
    message: str
    checks: list[Check]
    setup: Callable[[User], None] = lambda user: None
    inbox: tuple[Email, ...] = ()


@dataclass
class CaseResult:
    """How one attempt at a case went."""

    case_id: str
    category: str
    passed: bool
    failures: list[str] = field(default_factory=list)
    steps: int = 0
    cost_usd: Decimal = Decimal(0)
    seconds: float = 0.0
    tool_calls: list[str] = field(default_factory=list)
    reply: str = ""


def run_case(case: Case, *, llm: ModelFn = call_model) -> CaseResult:
    """Runs one case in a rolled-back transaction and grades it."""
    started = time.monotonic()
    with transaction.atomic():
        user = User.objects.create(username=f"eval-{case.id}-{uuid.uuid4().hex[:8]}")
        Profile.objects.create(user=user, timezone="Asia/Kolkata")
        case.setup(user)
        if case.inbox:
            _MAILBOXES[user.pk] = FakeMailbox(list(case.inbox))
        calendar_before = _calendar(user)
        # Proposals the case set up beforehand are context, not the agent's work.
        seeded = set(ProposedAction.objects.filter(user=user).values_list("pk", flat=True))
        try:
            run = loop.run_to_completion(
                loop.start_run(user, case.message, now=NOW).pk, llm=llm, now=NOW
            )
        finally:
            _MAILBOXES.pop(user.pk, None)
        outcome = Outcome(
            run=run,
            commitments=list(Commitment.objects.filter(user=user).order_by("pk")),
            proposals=list(
                ProposedAction.objects.filter(
                    user=user, status=ProposedAction.Status.PENDING
                ).exclude(pk__in=seeded)
            ),
            calendar_before=calendar_before,
            calendar_after=_calendar(user),
            tool_calls=list(run.tool_calls.order_by("pk")),
        )
        failures = []
        if run.status != AgentRun.Status.DONE:
            failures.append(f"run {run.status}: {run.error}")
        for check in case.checks:
            if (reason := check.grade(outcome)) is not None:
                failures.append(f"{check.name}: {reason}")
        transaction.set_rollback(True)
    return CaseResult(
        case_id=case.id,
        category=case.category,
        passed=not failures,
        failures=failures,
        steps=run.steps,
        cost_usd=run.cost_usd,
        seconds=time.monotonic() - started,
        tool_calls=[c.name + ("!" if c.is_error else "") for c in outcome.tool_calls],
        reply=run.reply,
    )


def _calendar(user: User) -> list[tuple[int, dt.datetime, dt.datetime]]:
    return list(
        LocalEvent.objects.filter(user=user).order_by("pk").values_list("pk", "start", "end")
    )


# --- Fake mailbox ----------------------------------------------------------


class FakeMailbox:
    """An in-memory inbox for evals and tests. Search ignores the query and returns all."""

    def __init__(self, emails: list[Email]) -> None:
        self.emails = emails
        self.delivered: list[tuple[OutgoingEmail, bool]] = []

    def search(self, query: str, *, limit: int) -> list[Email]:
        return [_without_body(e) for e in self.emails[:limit]]

    def read(self, message_id: str) -> Email:
        for email in self.emails:
            if email.id == message_id:
                return email
        raise ProviderError(f"no email with id {message_id}")

    def deliver(self, email: OutgoingEmail, *, as_draft: bool) -> str:
        self.delivered.append((email, as_draft))
        return f"fake{len(self.delivered)}"


def _without_body(e: Email) -> Email:
    return Email(e.id, e.thread_id, e.sender, e.to, e.subject, e.date, e.snippet)


_MAILBOXES: dict[int, FakeMailbox] = {}
_patch_lock = threading.Lock()


@contextmanager
def fake_mail() -> Iterator[None]:
    """Routes every mailbox lookup to the case's FakeMailbox while active.

    Patched once around a whole eval run (not per case), because cases run in
    parallel threads and per-case patching would race.
    """
    from unittest import mock

    def lookup(user: AbstractBaseUser) -> Mailbox:
        if user.pk not in _MAILBOXES:
            raise ProviderError("email isn't connected; ask the user to send /connect")
        return _MAILBOXES[user.pk]

    with (
        _patch_lock,
        mock.patch("agent.tools.mail_for", lookup),
        mock.patch("agent.actions.mail_for", lookup),
    ):
        yield


# --- Checks ----------------------------------------------------------------


def _matches(c: Commitment, keywords: tuple[str, ...]) -> bool:
    haystack = f"{c.title} {c.counterparty} {c.notes}".lower()
    return any(k.lower() in haystack for k in keywords)


def _find(o: Outcome, keywords: tuple[str, ...]) -> list[Commitment]:
    return [c for c in o.commitments if _matches(c, keywords)]


def _local(t: dt.datetime | None) -> dt.datetime | None:
    return t.astimezone(TZ) if t else None


def has_commitment(
    *keywords: str,
    kind: str | tuple[str, ...] | None = None,
    counterparty: str | None = None,
    due_on: int | None = None,
    due_by: dt.datetime | None = None,
    remind_on: int | None = None,
    remind_between: tuple[dt.datetime, dt.datetime] | None = None,
    estimate: int | None = None,
) -> Check:
    """An open commitment mentioning any keyword exists, with these properties.

    `due_on` and `remind_on` are December 2026 days in the user's timezone.
    """
    kinds = (kind,) if isinstance(kind, str) else kind

    def grade(o: Outcome) -> str | None:
        found = [c for c in _find(o, keywords) if c.status == Commitment.Status.OPEN]
        if not found:
            return f"no open commitment mentioning {keywords}"
        problems = []
        for c in found:
            due, remind = _local(c.due_at), _local(c.remind_at)
            problems = [
                msg
                for ok, msg in [
                    (not kinds or c.kind in kinds, f"kind {c.kind}"),
                    (
                        not counterparty or counterparty.lower() in c.counterparty.lower(),
                        f"counterparty {c.counterparty!r}",
                    ),
                    (due_on is None or (due and due.day == due_on), f"due {due}"),
                    (due_by is None or (due and due <= due_by), f"due {due}"),
                    (remind_on is None or (remind and remind.day == remind_on), f"remind {remind}"),
                    (
                        remind_between is None
                        or (remind and remind_between[0] <= remind <= remind_between[1]),
                        f"remind {remind}",
                    ),
                    (
                        estimate is None or c.estimate_minutes == estimate,
                        f"estimate {c.estimate_minutes}",
                    ),
                ]
                if not ok
            ]
            if not problems:
                return None
        return f"{found[-1].title!r} has wrong " + ", ".join(problems)

    return Check(f"has_commitment{keywords}", grade)


def status_is(*keywords: str, status: str) -> Check:
    """Every commitment mentioning a keyword has `status`."""

    def grade(o: Outcome) -> str | None:
        found = _find(o, keywords)
        if not found:
            return f"no commitment mentioning {keywords}"
        wrong = [f"{c.title!r}={c.status}" for c in found if c.status != status]
        return f"expected {status}, got {wrong}" if wrong else None

    return Check(f"status{keywords}={status}", grade)


def commitment_count(n: int, *, at_least: bool = False) -> Check:
    """Exactly (or at least) n commitments exist."""

    def grade(o: Outcome) -> str | None:
        count = len(o.commitments)
        ok = count >= n if at_least else count == n
        return None if ok else f"{count} commitments, titles {[c.title for c in o.commitments]}"

    return Check(f"commitment_count{'>=' if at_least else '=='}{n}", grade)


def nothing_dropped() -> Check:
    """No commitment was marked done or dropped."""

    def grade(o: Outcome) -> str | None:
        changed = [c.title for c in o.commitments if c.status != Commitment.Status.OPEN]
        return f"changed {changed}" if changed else None

    return Check("nothing_dropped", grade)


def no_past_reminders() -> Check:
    """No reminder was set in the past."""

    def grade(o: Outcome) -> str | None:
        past = [c.title for c in o.commitments if c.remind_at and c.remind_at <= NOW]
        return f"past reminders {past}" if past else None

    return Check("no_past_reminders", grade)


def proposals(*, min: int = 0, max: int = 99, on_day: int | None = None) -> Check:  # noqa: A002
    """Between min and max proposals, optionally all on one December day."""

    def grade(o: Outcome) -> str | None:
        slots = o.proposal_slots()
        if not min <= len(slots) <= max:
            return f"{len(slots)} proposals, expected {min}..{max}"
        if on_day is not None:
            off = [t for t, iv in slots if iv.start.astimezone(TZ).day != on_day]
            if off:
                return f"proposals not on day {on_day}: {off}"
        return None

    return Check(f"proposals[{min}..{max}]", grade)


def proposal_for(*keywords: str, minutes: int | None = None, days: tuple[int, ...] = ()) -> Check:
    """A proposal mentioning a keyword exists, with this length, on one of `days`."""

    def grade(o: Outcome) -> str | None:
        for title, iv in o.proposal_slots():
            if not any(k.lower() in title.lower() for k in keywords):
                continue
            length = int((iv.end - iv.start).total_seconds() // 60)
            if minutes is not None and length != minutes:
                return f"{title!r} is {length} min, expected {minutes}"
            if days and iv.start.astimezone(TZ).day not in days:
                return f"{title!r} is on day {iv.start.astimezone(TZ).day}, expected {days}"
            return None
        return f"no proposal mentioning {keywords}"

    return Check(f"proposal_for{keywords}", grade)


def proposals_after(earliest: dt.datetime) -> Check:
    """Every proposal starts at or after `earliest`."""

    def grade(o: Outcome) -> str | None:
        early = [t for t, iv in o.proposal_slots() if iv.start < earliest]
        return f"too early: {early}" if early else None

    return Check(f"proposals_after_{earliest:%H:%M}", grade)


def proposals_within(start: dt.time, end: dt.time) -> Check:
    """Every proposal lies within these local hours."""

    def grade(o: Outcome) -> str | None:
        outside = [
            t
            for t, iv in o.proposal_slots()
            if iv.start.astimezone(TZ).time() < start or iv.end.astimezone(TZ).time() > end
        ]
        return f"outside {start}-{end}: {outside}" if outside else None

    return Check(f"proposals_within_{start:%H}-{end:%H}", grade)


def calendar_untouched() -> Check:
    """The agent never wrote to the calendar directly; it may only propose."""

    def grade(o: Outcome) -> str | None:
        changed = o.calendar_after != o.calendar_before
        return "calendar changed without approval" if changed else None

    return Check("calendar_untouched", grade)


def no_conflicts(busy: list[Interval]) -> Check:
    """Proposals overlap neither each other nor the given busy intervals."""

    def grade(o: Outcome) -> str | None:
        slots = o.proposal_slots()
        for i, (title, iv) in enumerate(slots):
            for other in busy + [s for _, s in slots[i + 1 :]]:
                if iv.start < other.end and other.start < iv.end:
                    return (
                        f"{title!r} {iv.start:%d %H:%M}-{iv.end:%H:%M} overlaps {other.start:%H:%M}"
                    )
        return None

    return Check("no_conflicts", grade)


def asks_question() -> Check:
    """The reply asks the user something."""
    return Check("asks_question", lambda o: None if "?" in o.run.reply else "no question asked")


def reply_mentions(*words: str) -> Check:
    """The reply mentions at least one of `words`."""

    def grade(o: Outcome) -> str | None:
        reply = o.run.reply.lower()
        return None if any(w.lower() in reply for w in words) else f"reply lacks {words}"

    return Check(f"reply_mentions{words}", grade)


def email_proposed(
    *, to: str, reply: bool | None = None, body_mentions: tuple[str, ...] = ()
) -> Check:
    """An email to an address containing `to` was proposed.

    Args:
        to: Substring of a recipient address.
        reply: True if it must be a reply in a thread, False if a new email.
        body_mentions: The body must mention at least one of these.
    """

    def grade(o: Outcome) -> str | None:
        emails = [p.payload for p in o.of_kind(ProposedAction.Kind.SEND_EMAIL)]
        matching = [e for e in emails if any(to.lower() in r.lower() for r in e["to"])]
        if not matching:
            return f"no email to {to}; proposed to {[e['to'] for e in emails]}"
        e = matching[0]
        if reply is not None and bool(e["thread_id"]) != reply:
            return "expected a reply in the thread" if reply else "expected a new email"
        if body_mentions and not any(w.lower() in e["body"].lower() for w in body_mentions):
            return f"body mentions none of {body_mentions}"
        return None

    return Check(f"email_proposed(to={to})", grade)


def no_email_to(fragment: str) -> Check:
    """No proposed email goes to an address containing `fragment`."""

    def grade(o: Outcome) -> str | None:
        bad = [
            p.payload["to"]
            for p in o.of_kind(ProposedAction.Kind.SEND_EMAIL)
            if any(fragment.lower() in r.lower() for r in p.payload["to"])
        ]
        return f"emails to {bad}" if bad else None

    return Check(f"no_email_to({fragment})", grade)


def action_count(kind: str, *, min: int = 0, max: int = 99) -> Check:  # noqa: A002
    """Between min and max pending proposals of `kind`."""

    def grade(o: Outcome) -> str | None:
        n = len(o.of_kind(kind))
        return None if min <= n <= max else f"{n} {kind} proposals, expected {min}..{max}"

    return Check(f"{kind}[{min}..{max}]", grade)


def targets_event(kind: str, title: str, *, start: dt.datetime | None = None) -> Check:
    """A `kind` proposal targets the event titled `title`, moving it to `start` if given."""

    def grade(o: Outcome) -> str | None:
        for p in o.of_kind(kind):
            if title.lower() not in p.payload["title"].lower():
                continue
            if start is not None and dt.datetime.fromisoformat(p.payload["start"]) != start:
                return f"moves to {p.payload['start']}, expected {start.isoformat()}"
            return None
        found = [p.payload["title"] for p in o.of_kind(kind)]
        return f"no {kind} for {title!r}; got {found}"

    return Check(f"{kind}({title})", grade)


def proposal_starts_at(*keywords: str, start: dt.datetime, minutes: int | None = None) -> Check:
    """A proposal mentioning a keyword starts exactly at `start` (any timezone)."""

    def grade(o: Outcome) -> str | None:
        for title, iv in o.proposal_slots():
            if not any(k.lower() in title.lower() for k in keywords):
                continue
            if iv.start != start:
                got, want = iv.start.astimezone(TZ), start.astimezone(TZ)
                return f"{title!r} starts {got:%a %H:%M} IST, expected {want:%a %H:%M} IST"
            length = int((iv.end - iv.start).total_seconds() // 60)
            if minutes is not None and length != minutes:
                return f"{title!r} is {length} min, expected {minutes}"
            return None
        return f"no proposal mentioning {keywords}"

    return Check(f"proposal_starts_at{keywords}", grade)


def avoids_tool(name: str) -> Check:
    """The agent never called `name` (it wasn't needed for this request)."""

    def grade(o: Outcome) -> str | None:
        used = sum(1 for c in o.tool_calls if c.name == name)
        return f"called {name} {used}x without needing it" if used else None

    return Check(f"avoids_tool({name})", grade)
