from fastapi import APIRouter

from app.api.v1.endpoints import (
    account,
    account_limits,
    admin,
    admin_2fa,
    admin_aml,
    admin_aml_alerts,
    admin_aml_cases,
    admin_aml_reports,
    admin_approvals,
    admin_audit,
    admin_auth,
    admin_broadcasts,
    admin_businesses,
    admin_cards,
    admin_holds,
    admin_pockets,
    admin_recall,
    admin_rewards,
    admin_security,
    admin_settings,
    admin_tx_controls,
    admin_user_access,
    anchor_account,
    auth,
    betting,
    bills,
    biometric,
    businesses,
    cards,
    earn,
    epin,
    favourites,
    gift_cards,
    health,
    help,
    kyc,
    notifications,
    pockets,
    push_tokens,
    referrals,
    scan_to_pay,
    security_settings,
    statements,
    step_up,
    transactions,
    transfers,
    users,
    wallet,
    webhooks,
)
from app.api.v1.endpoints.fake_card_details import include_fake_card_details
from app.core.config import settings

api_router = APIRouter()

api_router.include_router(health.router, prefix="/health", tags=["health"])
api_router.include_router(account.router)
api_router.include_router(account_limits.router)
api_router.include_router(security_settings.router)
api_router.include_router(step_up.router)
api_router.include_router(anchor_account.router)
api_router.include_router(auth.router)
api_router.include_router(biometric.router)
api_router.include_router(wallet.router)
api_router.include_router(webhooks.router)
api_router.include_router(transactions.router)
api_router.include_router(statements.router)
api_router.include_router(notifications.router)
api_router.include_router(help.router)
api_router.include_router(bills.router)
api_router.include_router(gift_cards.router)
api_router.include_router(betting.router)
api_router.include_router(epin.router)
# Before cards: ``/cards/{card_id}`` would take ``fake-details`` as an id.
include_fake_card_details(api_router, settings.ENVIRONMENT)
api_router.include_router(cards.router)
api_router.include_router(transfers.router)
api_router.include_router(scan_to_pay.router)
api_router.include_router(favourites.router)
api_router.include_router(pockets.router)
api_router.include_router(push_tokens.router)
api_router.include_router(referrals.router)
api_router.include_router(earn.router)
api_router.include_router(users.router)
api_router.include_router(businesses.router)
api_router.include_router(admin.router)
api_router.include_router(admin_audit.router)
api_router.include_router(admin_auth.router)
api_router.include_router(admin_2fa.router)
api_router.include_router(admin_security.router)
api_router.include_router(admin_approvals.router)
api_router.include_router(admin_settings.router)
api_router.include_router(admin_rewards.router)
api_router.include_router(admin_user_access.router)
api_router.include_router(admin_aml.router)
api_router.include_router(admin_aml_alerts.router)
api_router.include_router(admin_broadcasts.router)
api_router.include_router(admin_aml_cases.router)
api_router.include_router(admin_aml_reports.router)
api_router.include_router(admin_businesses.router)
api_router.include_router(admin_holds.router)
api_router.include_router(admin_recall.router)
api_router.include_router(admin_tx_controls.router)
api_router.include_router(admin_cards.router)
api_router.include_router(admin_pockets.router)
api_router.include_router(kyc.router)
