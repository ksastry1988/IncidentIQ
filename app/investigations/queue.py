from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import InvestigationQueueRecord

PENDING = "PENDING"
CLAIMED = "CLAIMED"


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

    def claim_next(self) -> UUID | None:
        """Atomically claim the oldest pending message for a worker."""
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
            result = self._session.execute(
                update(InvestigationQueueRecord)
                .where(
                    InvestigationQueueRecord.id == row.id,
                    InvestigationQueueRecord.status == PENDING,
                )
                .values(status=CLAIMED, claimed_at=datetime.now(timezone.utc))
            )
            self._session.commit()
            if result.rowcount == 1:
                return row.investigation_id

    def is_queued(self, investigation_id: UUID) -> bool:
        return (
            self._session.scalar(
                select(InvestigationQueueRecord.id).where(
                    InvestigationQueueRecord.investigation_id == investigation_id
                )
            )
            is not None
        )
