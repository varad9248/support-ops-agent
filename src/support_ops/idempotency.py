import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from support_ops.models import IdempotencyKey


@dataclass(frozen=True)
class IdempotentResult:
    status_code: int
    body: dict[str, Any] | list[Any]


def compute_request_hash(method: str, path: str, payload: Any) -> str:
    canonical = json.dumps(
        {
            "method": method.upper(),
            "path": path,
            "body": payload,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def run_idempotent(
    db: Session,
    *,
    idempotency_key: str | None,
    method: str,
    path: str,
    payload: Any,
    fn: Callable[[Session], IdempotentResult],
) -> JSONResponse:
    """Claim idempotency key, execute business write, and store response in ONE DB transaction.

    Concurrent callers using the same key block on PostgreSQL's unique index until the first
    transaction commits (or rolls back), ensuring deterministic replay or 409 conflict.
    """
    if not idempotency_key or not idempotency_key.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing required Idempotency-Key header.",
        )

    key = idempotency_key.strip()
    request_hash = compute_request_hash(method, path, payload)

    try:
        claim_stmt = (
            pg_insert(IdempotencyKey)
            .values(
                id=uuid.uuid4(),
                idempotency_key=key,
                method=method.upper(),
                path=path,
                request_hash=request_hash,
                response_status=0,
                response_body={},
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(IdempotencyKey.id)
        )
        claimed_id = db.execute(claim_stmt).scalar_one_or_none()

        if claimed_id is None:
            existing = db.execute(
                select(IdempotencyKey).where(IdempotencyKey.idempotency_key == key)
            ).scalar_one()
            if (
                existing.request_hash != request_hash
                or existing.method != method.upper()
                or existing.path != path
            ):
                db.rollback()
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={
                        "detail": "Idempotency-Key was already used with a different request payload."
                    },
                )
            replayed_status = existing.response_status
            replayed_body = existing.response_body
            db.rollback()
            return JSONResponse(
                status_code=replayed_status,
                content=replayed_body,
                headers={"X-Idempotency-Replay": "true"},
            )

        # We own the idempotency key claim inside this single transaction.
        try:
            result = fn(db)
        except HTTPException as exc:
            result = IdempotentResult(
                status_code=exc.status_code,
                body={"detail": exc.detail},
            )

        db.execute(
            update(IdempotencyKey)
            .where(IdempotencyKey.idempotency_key == key)
            .values(
                response_status=result.status_code,
                response_body=result.body,
            )
        )
        db.commit()
        return JSONResponse(status_code=result.status_code, content=result.body)
    except Exception:
        db.rollback()
        raise
