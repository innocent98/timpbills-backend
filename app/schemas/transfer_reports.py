"""Transfer report request and response bodies (L20)."""

from pydantic import BaseModel, Field

from app.db.models._enums import TransferReportReason


class ReportRequest(BaseModel):
    reason: TransferReportReason
    # No raw length cap here: a schema error would be a different shape. The
    # 500 character rule is enforced after cleaning, as NOTE_TOO_LONG.
    note: str | None = None


class ReportResponse(BaseModel):
    id: str
    status: str


class ResolveReportRequest(BaseModel):
    resolution_note: str = Field(min_length=3, max_length=500)
