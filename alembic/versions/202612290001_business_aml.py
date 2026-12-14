"""Business customers AML additions (business plan Task B6).

Suspension columns on ``businesses``, ``business`` as a screening subject (the
business's own name) and the four business monitoring rules R16 to R19
(alert only; the engine stays governed by ``aml_engine_mode``).

Revision ID: 202612290001
Revises: 202612280001
"""

import sqlalchemy as sa

from alembic import op

revision = "202612290001"
down_revision = "202612280001"
branch_labels = None
depends_on = None

_SUBJECTS = "ck_screening_results_subject_type"

# (code, name, description, severity, action, params), the shape of the seed in
# 202612250007. The engine test compares both with the rules in code.
SEED = [
    (
        "R16",
        "Business receiving more than it declared",
        "Money received by a business in 30 days is above the monthly range it declared.",
        "medium",
        "alert",
        {"window_days": 30, "factor": "1.0", "high_risk_factor": "0.8"},
    ),
    (
        "R17",
        "Many new payers to a business",
        "Many people who only just joined pay the same business within a day.",
        "medium",
        "alert",
        {"window_hours": 24, "new_user_days": 7, "min_new_payers": 10, "high_risk_factor": "0.5"},
    ),
    (
        "R18",
        "Owner paying their own business",
        "The owner pays their own business several times within a week.",
        "medium",
        "alert",
        {"window_hours": 168, "min_payments": 3, "high_risk_factor": "0.67"},
    ),
    (
        "R19",
        "Large money soon after registration",
        "A business registered recently receives a large total.",
        "medium",
        "alert",
        {"new_days": 90, "min_total": "1000000", "high_risk_factor": "0.5"},
    ),
]


def upgrade() -> None:
    op.add_column(
        "businesses",
        sa.Column("compliance_suspended_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "businesses", sa.Column("compliance_suspend_reason", sa.String(40), nullable=True)
    )
    op.add_column("businesses", sa.Column("suspended_from", sa.String(32), nullable=True))
    op.drop_constraint(_SUBJECTS, "screening_results", type_="check")
    op.create_check_constraint(
        _SUBJECTS,
        "screening_results",
        "subject_type IN ('user', 'counterparty', 'business_officer', 'business')",
    )
    rules = sa.table(
        "aml_rules",
        sa.column("code", sa.String),
        sa.column("name", sa.String),
        sa.column("description", sa.String),
        sa.column("severity", sa.String),
        sa.column("action", sa.String),
        sa.column("params", sa.JSON),
    )
    op.bulk_insert(
        rules,
        [
            {
                "code": code,
                "name": name,
                "description": description,
                "severity": severity,
                "action": action,
                "params": params,
            }
            for code, name, description, severity, action, params in SEED
        ],
    )


def downgrade() -> None:
    op.execute("DELETE FROM aml_rules WHERE code IN ('R16', 'R17', 'R18', 'R19')")
    # Fails while business name screenings exist: they are evidence and are
    # never deleted by a downgrade.
    op.drop_constraint(_SUBJECTS, "screening_results", type_="check")
    op.create_check_constraint(
        _SUBJECTS,
        "screening_results",
        "subject_type IN ('user', 'counterparty', 'business_officer')",
    )
    op.drop_column("businesses", "suspended_from")
    op.drop_column("businesses", "compliance_suspend_reason")
    op.drop_column("businesses", "compliance_suspended_at")
