"""Celery tasks that drive agent runs and execute approved actions."""

import logging

from celery import shared_task

from agent import actions, loop
from agent.models import AgentRun
from bot import notify

logger = logging.getLogger(__name__)


@shared_task(acks_late=True)
def advance_run(run_id: int) -> None:
    """Runs one step of an agent run and re-queues itself until the run stops.

    One step per task keeps each task short; if a worker dies mid-step the task
    is redelivered and the step replays from the last saved state. When the run
    stops, its reply and approval prompts go to the user.
    """
    try:
        more = loop.step(run_id)
    except Exception:
        logger.exception("[AgentRun %s] step crashed", run_id)
        AgentRun.objects.filter(pk=run_id, status=AgentRun.Status.RUNNING).update(
            status=AgentRun.Status.FAILED, error="internal error"
        )
        more = False
    if more:
        advance_run.delay(run_id)
    else:
        notify.deliver_run(run_id)


@shared_task(acks_late=True)
def execute_action(action_id: int) -> None:
    """Executes an approved ProposedAction and tells the user how it went."""
    action = actions.execute(action_id)
    if action is not None:
        notify.send(action.user, notify.action_result(action))
