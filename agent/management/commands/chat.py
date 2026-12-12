"""Sends one message to the agent from the terminal and prints what it did."""

from argparse import ArgumentParser
from typing import Any

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand

from agent import loop
from agent.models import ProposedAction


class Command(BaseCommand):
    help = "Run the agent synchronously on one message, e.g. chat 'plan my day' --user asha"

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("message")
        parser.add_argument("--user", default="demo")

    def handle(self, *args: Any, message: str, user: str, **options: Any) -> None:
        account, _ = User.objects.get_or_create(username=user)
        run = loop.run_to_completion(loop.start_run(account, message).pk)
        for call in run.tool_calls.order_by("pk"):
            flag = " (error)" if call.is_error else ""
            self.stdout.write(f"  -> {call.name}{flag} {call.input}")
        self.stdout.write(f"\n{run.reply or run.error}\n")
        for action in run.proposals.filter(status=ProposedAction.Status.PENDING):
            self.stdout.write(f"  awaiting approval #{action.pk}: {action.summary}")
        self.stdout.write(
            f"\n[{run.status}] {run.steps} steps, {run.input_tokens} in / "
            f"{run.output_tokens} out tokens, ${run.cost_usd:.4f}"
        )
