"""Admin back-office housekeeping."""
from app.core.logger import log
from app.db.session import SessionLocal
from app.services.admin_approval_service import AdminApprovalService
from app.workers.celery_app import celery_app


@celery_app.task(name="app.workers.tasks.admin_tasks.expire_admin_approvals")
def expire_admin_approvals() -> int:
    """Mark approval requests older than 24 h as expired (and audit each). An
    expired request could not be approved anyway; this keeps the inbox and the
    audit log honest."""
    db = SessionLocal()
    try:
        n = AdminApprovalService.expire_stale(db)
        if n:
            log.info("expired {} admin approval request(s)", n)
        return n
    finally:
        db.close()
