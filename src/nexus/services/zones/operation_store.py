"""Fenced SQL writes and outbox recovery for zone operations."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session

from nexus.storage.models import ZoneOperationModel, ZoneRuntimeOutboxModel

_RUNTIME_RECOVERY_STEP = "runtime-recovery-required"


def awaits_runtime_recovery(operation: ZoneOperationModel) -> bool:
    return operation.state == "waiting_dependency" and operation.step == _RUNTIME_RECOVERY_STEP


def fenced_update(
    session: Session,
    model: Any,
    row_id: str,
    *,
    fence: int | None,
    values: dict[str, Any],
    key_name: str = "operation_id",
) -> int:
    """UPDATE ... WHERE <key> AND (fence = :fence when given): a stale writer
    matches zero rows and changes nothing (§5.7 worker write-back rule)."""
    stmt = update(model).where(getattr(model, key_name) == row_id)
    if fence is not None:
        stmt = stmt.where(model.fence == fence)
    stmt = (
        stmt.values(**values, updated_at=datetime.now(UTC))
        if hasattr(model, "updated_at")
        else stmt.values(**values)
    )
    result = session.execute(stmt.execution_options(synchronize_session="fetch"))
    return int(getattr(result, "rowcount", 0) or 0)


def hold_for_recovery(
    session: Session, operation_id: str, fence: int, cause: str
) -> ZoneOperationModel:
    fenced_update(
        session,
        ZoneOperationModel,
        operation_id,
        fence=fence,
        values={
            "state": "waiting_dependency",
            "step": _RUNTIME_RECOVERY_STEP,
            "retryable": False,
            "lease_owner": None,
            "lease_expires_at": None,
            "error": {
                "code": "ZONE_RUNTIME_RECOVERY_REQUIRED",
                "retryable": False,
                "message": f"{cause}. After reconciliation, submit the original request with its original idempotency key.",
            },
        },
    )
    row = session.get(ZoneOperationModel, operation_id)
    assert row is not None
    return row


def reopen_for_retry(session: Session, operation: ZoneOperationModel) -> None:
    if not awaits_runtime_recovery(operation):
        return
    # An explicit retry of the original intent reopens its original
    # outbox event. Fence a worker that may still be acknowledging it.
    resumed = fenced_update(
        session,
        ZoneOperationModel,
        operation.operation_id,
        fence=operation.fence,
        values={
            "state": "queued",
            "step": "accepted",
            "retryable": True,
            "error": None,
            "lease_owner": None,
            "lease_expires_at": None,
            "fence": ZoneOperationModel.fence + 1,
        },
    )
    if resumed:
        event = session.execute(
            update(ZoneRuntimeOutboxModel)
            .where(ZoneRuntimeOutboxModel.operation_id == operation.operation_id)
            .values(
                processed_at=None,
                next_retry_at=None,
                attempt_count=0,
                lease_owner=None,
                lease_expires_at=None,
                fence=ZoneRuntimeOutboxModel.fence + 1,
            )
            .returning(ZoneRuntimeOutboxModel.id)
        )
        if event.scalar_one_or_none() is None:
            raise RuntimeError("cannot resume zone recovery without its original outbox event")
    session.refresh(operation)
