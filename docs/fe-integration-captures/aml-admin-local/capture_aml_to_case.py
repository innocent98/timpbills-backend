"""Capture real responses for "open a case from an alert" (AML Task 8) of
docs/fe-integration-guide-admin-aml.md. Same setup and redaction as
``capture_aml_alerts.py`` (its helpers are reused). LOCAL app, fresh scratch database.
Writes ./to-case/NN-name.json.

NOT HTTP calls, and labelled in the guide: the engine mode row and the customer's
transactions are written straight to the scratch database, and ``Engine.run`` is called
in this process.
"""

import pathlib

_HERE = pathlib.Path(__file__).parent
_PRELUDE = (_HERE / "capture_aml_alerts.py").read_text().split("boss = Admin(")[0]
exec(_PRELUDE.replace('parent / "alerts"', 'parent / "to-case"'))  # noqa: S102

from app.db.models.app_setting import AppSetting  # noqa: E402

comp = Admin("compliance@tocase.example.com", AdminRole.compliance)  # noqa: F821
sup = Admin("support@tocase.example.com", AdminRole.support)  # noqa: F821

db = SessionLocal()  # noqa: F821
db.merge(AppSetting(key="aml_engine_mode", value="shadow"))
db.commit()
db.close()
who = customer("Capture Passthrough", age_days=6)  # noqa: F821
for days in (4, 2, 0):
    start = days * 24 * 60 + 90
    money(who, "600000.00", start, TransactionType.wallet_funding, "0000000001", "Sender One")  # noqa: F821
    money(who, "550000.00", start - 20, TransactionType.bank_transfer, "0000000002", "Payee Two")  # noqa: F821
db = SessionLocal()  # noqa: F821
print("engine:", len(Engine.run(db).raised))  # noqa: F821
db.close()

items = comp.c.get("/aml/alerts").json()["data"]["items"]
high = next(i for i in items if i["rule_code"] == "R04")
other = next(i for i in items if i["id"] != high["id"])
url = f"/aml/alerts/{high['id']}/to-case"
sup.req("support-cannot-open", "POST", url, {})
comp.req("alert-to-case", "POST", url, {"note": "Money is passed straight on"})
comp.req("alert-to-case-again", "POST", url, {})
comp.req("alert-detail-in-case", "GET", f"/aml/alerts/{high['id']}")
comp.req(
    "close-the-other-alert",
    "PATCH",
    f"/aml/alerts/{other['id']}",
    {"status": "closed_no_action", "closing_note": "Covered by the case"},
)
comp.req("closed-alert-to-case", "POST", f"/aml/alerts/{other['id']}/to-case", {})
comp.req("unknown-alert-to-case", "POST", f"/aml/alerts/{uuid4()}/to-case", {})  # noqa: F821
print("done:", n)  # noqa: F821
