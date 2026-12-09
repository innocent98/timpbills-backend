"""The permission matrix (AML plan 4.8): who can do what."""
from app.db.models.admin_user import AdminRole
from app.services.admin_permissions import ALL_PERMISSIONS, PERMISSIONS, has_permission


def test_every_role_has_an_entry_and_only_known_permissions():
    assert set(PERMISSIONS) == set(AdminRole)
    for role, perms in PERMISSIONS.items():
        assert perms <= ALL_PERMISSIONS, (role, perms - ALL_PERMISSIONS)


def test_superadmin_has_every_permission_except_the_request_only_ones():
    sup = PERMISSIONS[AdminRole.superadmin]
    # request-only permissions belong to roles that need a second approver
    request_only = {p for p in ALL_PERMISSIONS if p.endswith(".request")}
    assert ALL_PERMISSIONS - sup <= request_only | {"users.reactivate.request"}


def test_matrix_spot_checks_from_the_plan():
    P = PERMISSIONS
    S, C, U, F = AdminRole.superadmin, AdminRole.compliance, AdminRole.support, AdminRole.finance
    assert "refund.trigger" in P[S] and "refund.trigger" in P[F]
    assert "refund.trigger" not in P[U] and "refund.trigger" not in P[C]
    assert "refund.request" in P[U]
    assert "users.edit" in P[S] and "users.edit" in P[U]
    assert "users.edit" not in P[C] and "users.edit" not in P[F]
    assert "users.view" not in P[F]
    assert "users.restrict" in P[C] and "users.restrict" in P[S] and "users.restrict" not in P[U]
    assert not any(p.startswith("aml.") for p in P[U] | P[F])  # tipping-off: no AML for support or finance
    assert "aml.work" in P[C] and "aml.work" in P[S]
    assert "audit.view" in P[S] and "audit.view" in P[C]
    assert "audit.view" not in P[U] and "audit.view" not in P[F]
    assert "audit.view_own" in P[U] and "audit.view_own" in P[F]
    assert "admins.manage" in P[S] and all("admins.manage" not in P[r] for r in (C, U, F))
    assert "anchor.view" in P[U] and "anchor.retry" in P[F] and "anchor.retry" not in P[U]
    assert "settings.limits.approve" in P[S] and "settings.limits.approve" not in P[C]
    assert "settings.limits.request" in P[C] and "settings.limits.request" in P[F]


def test_has_permission_helper_and_unknown_permission_is_denied():
    assert has_permission(AdminRole.superadmin, "admins.manage") is True
    assert has_permission(AdminRole.support, "admins.manage") is False
    assert has_permission(AdminRole.superadmin, "no.such.permission") is False
