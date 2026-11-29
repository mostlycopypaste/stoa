"""Arrival audit (issue #96): delivery evidence per agent, sourced from relay events.

Invariant: every field written here comes from a verified relay event. Nothing
is defaulted, carried forward, or filled from send attempts, and an agent with
no delivery event on record reads as ``unknown``.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from stoa.models import Agent
from stoa.schemas import ArrivalAudit

# Resend event type -> (stored outcome, key of the object holding the reason, reason field)
_DELIVERED = "email.delivered"
_ACCEPTED = "email.sent"
_FAILURES: dict[str, tuple[str, str | None, str | None]] = {
    "email.bounced": ("bounced", "bounce", "message"),
    "email.failed": ("dropped", "failed", "reason"),
    "email.suppressed": ("dropped", "suppressed", "message"),
    "email.complained": ("dropped", None, None),
}


def to_naive_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(UTC).replace(tzinfo=None)


def build_arrival_audit(agent: Agent) -> ArrivalAudit:
    """Status is ``unknown`` unless a delivery event is on record."""
    has_delivery_event = agent.last_delivery_event_at is not None
    outcome = agent.last_delivery_outcome
    status = outcome if has_delivery_event and outcome else "unknown"
    return ArrivalAudit(
        status=status,  # type: ignore[arg-type]
        last_accepted_at=agent.last_accepted_at,
        last_delivery_event_at=agent.last_delivery_event_at,
        last_bounce_at=agent.last_bounce_at,
        last_bounce_reason=agent.last_bounce_reason,
    )


def _is_newer(candidate: datetime, stored: datetime | None) -> bool:
    return stored is None or candidate > stored


def _failure_reason(
    data: dict[str, Any], container_key: str | None, field: str | None
) -> str | None:
    if container_key is None or field is None:
        return None
    container = data.get(container_key)
    if not isinstance(container, dict):
        return None
    reason = container.get(field)
    return reason if isinstance(reason, str) else None


async def apply_delivery_event(
    db: AsyncSession, event_type: str, occurred_at: datetime, data: dict[str, Any]
) -> int:
    """Apply one relay event to each matching recipient. Returns agents updated.

    Event types that are not final delivery evidence (delayed, opened, ...) are
    ignored. An event no newer than the stored value for a field never
    overwrites it, so late-arriving events cannot rewind the record.
    """
    is_failure = event_type in _FAILURES
    if event_type not in (_ACCEPTED, _DELIVERED) and not is_failure:
        return 0

    occurred = to_naive_utc(occurred_at)
    recipients = data.get("to")
    if not isinstance(recipients, list):
        return 0

    updated = 0
    for recipient in recipients:
        if not isinstance(recipient, str):
            continue
        agent = (
            await db.execute(
                select(Agent).where(func.lower(Agent.agent_email) == recipient.lower())
            )
        ).scalar_one_or_none()
        if agent is None:
            continue

        changed = False
        if event_type == _ACCEPTED:
            if _is_newer(occurred, agent.last_accepted_at):
                agent.last_accepted_at = occurred
                changed = True
        else:
            if _is_newer(occurred, agent.last_delivery_event_at):
                agent.last_delivery_event_at = occurred
                agent.last_delivery_outcome = (
                    "delivered" if event_type == _DELIVERED else _FAILURES[event_type][0]
                )
                changed = True
            if is_failure and _is_newer(occurred, agent.last_bounce_at):
                _, container_key, field = _FAILURES[event_type]
                agent.last_bounce_at = occurred
                agent.last_bounce_reason = _failure_reason(data, container_key, field)
                changed = True
        updated += changed
    await db.flush()
    return updated
