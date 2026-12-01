from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import InvestigationQueueRecord

PENDING = "PENDING"
CLAIMED = "CLAIMED"
DEFAULT_LEASE_SECONDS = 120


@dataclass(frozen=True)
class QueueClaim:
    investigation_id: UUID
    token: UUID


class InvestigationQueue:
    """Durable queue between the API and the investigation worker.

    Enqueueing is idempotent per investigation, so a retried request can safely
    repair a dispatch that failed after the investigation was persisted.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    def enqueue(self, investigation_id: UUID) -> bool:
        """Returns True if a new message was queued, False if already queued."""
        self._session.add(InvestigationQueueRecord(investigation_id=investigation_id))
        try:
            self._session.commit()
        except IntegrityError:
            self._session.rollback()
            return False
        return True

    def claim_next(
        self, lease_seconds: int = DEFAULT_LEASE_SECONDS
    ) -> QueueClaim | None:
        """Claim pending work or reclaim a claim whose lease has expired."""
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        now = datetime.now(timezone.utc)
        self._session.execute(
            update(InvestigationQueueRecord)
            .where(
                InvestigationQueueRecord.status == CLAIMED,
                InvestigationQueueRecord.claimed_at
                < now - timedelta(seconds=lease_seconds),
            )
            .values(status=PENDING, claimed_at=None, claim_token=None)
        )
        self._session.commit()
        while True:
            row = self._session.execute(
                select(
                    InvestigationQueueRecord.id,
                    InvestigationQueueRecord.investigation_id,
                )
                .where(InvestigationQueueRecord.status == PENDING)
                .order_by(InvestigationQueueRecord.enqueued_at)
                .limit(1)
            ).first()
            if row is None:
                return None
            token = uuid4()
            result = self._session.execute(
                update(InvestigationQueueRecord)
                .where(
                    InvestigationQueueRecord.id == row.id,
                    InvestigationQueueRecord.status == PENDING,
                )
                .values(status=CLAIMED, claimed_at=now, claim_token=token)
            )
            self._session.commit()
            if result.rowcount == 1:
                return QueueClaim(row.investigation_id, token)

    def renew(self, claim: QueueClaim) -> bool:
        result = self._session.execute(
            update(InvestigationQueueRecord)
            .where(
                InvestigationQueueRecord.investigation_id == claim.investigation_id,
                InvestigationQueueRecord.status == CLAIMED,
                InvestigationQueueRecord.claim_token == claim.token,
            )
            .values(claimed_at=datetime.now(timezone.utc))
        )
        self._session.commit()
        return result.rowcount == 1

    def acknowledge(self, claim: QueueClaim) -> bool:
        result = self._session.execute(
            delete(InvestigationQueueRecord).where(
                InvestigationQueueRecord.investigation_id == claim.investigation_id,
                InvestigationQueueRecord.status == CLAIMED,
                InvestigationQueueRecord.claim_token == claim.token,
            )
        )
        self._session.commit()
        return result.rowcount == 1

    def is_queued(self, investigation_id: UUID) -> bool:
        return (
            self._session.scalar(
                select(InvestigationQueueRecord.id).where(
                    InvestigationQueueRecord.investigation_id == investigation_id
                )
            )
            is not None
        )
