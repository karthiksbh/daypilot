"""HTTP API: send a message, read runs, decide on proposed actions."""

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.decorators import api_view
from rest_framework.request import Request
from rest_framework.response import Response

from agent import actions, loop
from agent.models import AgentRun, ProposedAction
from agent.tasks import advance_run


class _MessageIn(serializers.Serializer):
    text = serializers.CharField(max_length=2000)


class _RunOut(serializers.ModelSerializer):
    class Meta:
        model = AgentRun
        fields = [
            "id",
            "status",
            "user_message",
            "reply",
            "error",
            "steps",
            "cost_usd",
            "created_at",
        ]


class _ActionOut(serializers.ModelSerializer):
    class Meta:
        model = ProposedAction
        fields = ["id", "run", "kind", "summary", "status", "result", "error", "created_at"]


@api_view(["POST"])
def send_message(request: Request) -> Response:
    """Starts an agent run for the user's message."""
    data = _MessageIn(data=request.data)
    data.is_valid(raise_exception=True)
    with transaction.atomic():
        run = loop.start_run(request.user, data.validated_data["text"])
        transaction.on_commit(lambda: advance_run.delay(run.pk))
    return Response(_RunOut(run).data, status=status.HTTP_202_ACCEPTED)


@api_view(["GET"])
def run_detail(request: Request, pk: int) -> Response:
    """Returns one of the user's runs."""
    return Response(_RunOut(get_object_or_404(AgentRun, pk=pk, user=request.user)).data)


@api_view(["GET"])
def pending_actions(request: Request) -> Response:
    """Lists actions waiting for the user's approval."""
    rows = ProposedAction.objects.filter(user=request.user, status=ProposedAction.Status.PENDING)
    return Response(_ActionOut(rows.order_by("created_at"), many=True).data)


@api_view(["POST"])
def decide_action(request: Request, pk: int, decision: str) -> Response:
    """Approves or rejects a pending action."""
    if decision not in ("approve", "reject"):
        return Response(status=status.HTTP_404_NOT_FOUND)
    try:
        action = actions.decide(request.user, pk, approve=decision == "approve")
    except ProposedAction.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    except actions.ActionError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
    return Response(_ActionOut(action).data)
