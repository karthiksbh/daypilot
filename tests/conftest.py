import datetime as dt
import itertools
from collections.abc import Iterable
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User

from agent.llm import ModelTurn, Usage
from planner.models import Profile

IST = ZoneInfo("Asia/Kolkata")
# Tuesday 1 Dec 2026, 10:00 in Kolkata.
NOW = dt.datetime(2026, 12, 1, 10, 0, tzinfo=IST)


@pytest.fixture
def user(db: None) -> User:
    user = User.objects.create_user("asha", password="pw")
    Profile.objects.create(user=user, timezone="Asia/Kolkata")
    return user


def tool_use(name: str, **inputs: Any) -> dict[str, Any]:
    return {"type": "tool_use", "id": f"toolu_{next(_ids)}", "name": name, "input": inputs}


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


_ids = itertools.count(1)


class ScriptedModel:
    """Stands in for Claude: returns one scripted assistant turn per call."""

    def __init__(self, turns: Iterable[list[dict[str, Any]]]) -> None:
        self._turns = iter(turns)
        self.requests: list[list[dict[str, Any]]] = []

    def __call__(
        self, *, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> ModelTurn:
        self.requests.append(messages)
        content = next(self._turns)
        uses_tools = any(b["type"] == "tool_use" for b in content)
        return ModelTurn(
            content=content,
            stop_reason="tool_use" if uses_tools else "end_turn",
            model="claude-opus-5-5",
            usage=Usage(
                input_tokens=1000, output_tokens=100, cache_read_tokens=0, cache_write_tokens=0
            ),
        )
