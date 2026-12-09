"""Translate ``AdminManagementError`` into ``AdminApprovalError`` for executors."""
from contextlib import contextmanager

from app.services.admin_approval_service import AdminApprovalError
from app.services.admin_management_service import AdminManagementError


@contextmanager
def wrap_management_errors():
    try:
        yield
    except AdminManagementError as exc:
        raise AdminApprovalError(exc.code, exc.status, exc.message) from None
