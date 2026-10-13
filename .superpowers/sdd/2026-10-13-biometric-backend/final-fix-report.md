# Final review fixes

1. Logout (app/api/v1/endpoints/auth.py, end of logout): refresh-token revoke now runs first; biometric key delete is last, UUID parsed separately (malformed sub skipped), delete+commit inside `except SQLAlchemyError` -> rollback + warning log (user_id, error type). Tests tests/api/test_logout.py: test_logout_revokes_refresh_and_deletes_biometric_key, test_logout_survives_biometric_delete_db_error (commit monkeypatched to raise; still 204, refresh 401 on reuse).
2. Guide: error table + state machine + verification table corrected (TOKEN_REVOKED bearer-only; PIN_NOT_SET /enroll only; /unlock gives INVALID_TOKEN, USER_NOT_FOUND, ACCOUNT_DISABLED). Marked not captured live.
3. app/services/biometric_service.py `_verify_with_key`: last_used_at update+commit wrapped in `except SQLAlchemyError` (covers StaleDataError) -> rollback, log not_enrolled, raise BiometricNotEnrolled. Test: tests/services/test_biometric_service.py::test_verify_fails_closed_when_key_revoked_concurrently.
4. Guide UX consequences: logout on any device deletes the key (handle BIOMETRIC_NOT_ENROLLED quietly); unlock retries share pin-login 10/min budget (show retry-after on 429).

Verification: covering tests 49 passed; `ruff check app tests` clean; full suite 1183 passed, 1 skipped, 1 xfailed. .env moved aside and restored; _kyc_contract reverted.
