"""/favourites: saved Timpbills people and bank accounts of the signed-in user."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from app.api.deps import (
    get_bank_transfer_lookup_service,
    get_db,
    get_p2p_recipient_service,
    require_full_auth_gates,
)
from app.core.limiter import limiter, per_user_or_ip
from app.db.models.favourite import MAX_FAVOURITES
from app.db.models.user import User
from app.schemas.favourites import (
    FavouriteCreate,
    FavouriteDeleted,
    FavouriteOut,
    FavouritesResponse,
)
from app.services.bank_logos import bank_logo_url
from app.services.bank_transfer_lookup_service import BankTransferLookupService
from app.services.favourites_service import (
    FavouriteNotFound,
    FavouritesLimit,
    FavouritesService,
)
from app.services.p2p_errors import (
    BankNotSupported,
    BeneficiaryExpired,
    RecipientExpired,
    RecipientNotFound,
    http_error,
)
from app.services.p2p_recipient_service import P2PRecipientService
from app.utils.responses import success

# No build gate: favourites move no money (N10 keeps the 426 gate off lists).
router = APIRouter(prefix="/favourites", tags=["favourites"])


def _service(
    db: Session = Depends(get_db),
    recipients: P2PRecipientService = Depends(get_p2p_recipient_service),
    lookup: BankTransferLookupService = Depends(get_bank_transfer_lookup_service),
) -> FavouritesService:
    return FavouritesService(db, recipients, lookup)


def _with_logo(fav: dict, base_url: str) -> dict:
    return {**fav, "logo_url": bank_logo_url(fav.get("bank_code"), base_url)}


def _rid(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


@router.get("", response_model=None, status_code=200)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def list_favourites(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    svc: FavouritesService = Depends(_service),
):
    base = str(request.base_url)
    data = FavouritesResponse(favourites=[_with_logo(f, base) for f in svc.list(user)])
    data = data.model_dump(mode="json")
    return success(data, request_id=_rid(request))


@router.post("", response_model=None, status_code=201)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def add_favourite(
    request: Request,
    response: Response,
    body: FavouriteCreate,
    user: User = Depends(require_full_auth_gates),
    svc: FavouritesService = Depends(_service),
):
    """Save a person or bank account. Saving one that is already saved answers
    200 with the existing row (201 when it is new); the first name is kept."""
    try:
        if body.kind == "timpbills":
            assert body.recipient_ref is not None
            fav, created = svc.add_timpbills(user, body.recipient_ref)
        else:
            fav, created = await svc.add_bank(
                user,
                beneficiary_ref=body.beneficiary_ref,
                account_number=body.account_number,
                bank_code=body.bank_code,
                name=body.name,
            )
    except (RecipientExpired, RecipientNotFound, BeneficiaryExpired, BankNotSupported) as exc:
        raise http_error(exc) from None
    except FavouritesLimit:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "FAVOURITES_LIMIT",
                "message": f"You can save up to {MAX_FAVOURITES} favourites. Remove one to add another.",
            },
        ) from None
    if not created:
        response.status_code = 200
    data = FavouriteOut(**_with_logo(fav, str(request.base_url))).model_dump(mode="json")
    return success(data, request_id=_rid(request))


@router.delete("/{favourite_id}", response_model=None, status_code=200)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def delete_favourite(
    request: Request,
    favourite_id: str,
    user: User = Depends(require_full_auth_gates),
    svc: FavouritesService = Depends(_service),
):
    try:
        deleted = svc.delete(user, favourite_id)
    except FavouriteNotFound:
        raise HTTPException(
            status_code=404,
            detail={"code": "FAVOURITE_NOT_FOUND", "message": "Favourite not found."},
        ) from None
    data = FavouriteDeleted(id=deleted).model_dump(mode="json")
    return success(data, request_id=_rid(request))
