"""The rules the engine knows (AML plan 4.3). R13 (screening hit) is raised by
the screening hook itself (Task 10), so it is not evaluated here."""

from app.services.aml.rules.base import Rule
from app.services.aml.rules.business import EarlyInflow, InflowOverDeclared, NewPayers, OwnerPays
from app.services.aml.rules.device import SharedDevice
from app.services.aml.rules.dormant import Dormant, NewAccount
from app.services.aml.rules.health import Health
from app.services.aml.rules.large import Large
from app.services.aml.rules.name_mismatch import NameMismatch
from app.services.aml.rules.pass_through import PassThrough
from app.services.aml.rules.pin import Lockouts, ProtectionOff
from app.services.aml.rules.recipients import ManySenders, NewRecipients
from app.services.aml.rules.structuring import Structuring
from app.services.aml.rules.velocity import VelocityCount, VelocityValue

REGISTRY: dict[str, Rule] = {
    rule.code: rule
    for rule in (
        VelocityCount(),
        VelocityValue(),
        Structuring(),
        PassThrough(),
        NewRecipients(),
        Dormant(),
        Large(),
        Lockouts(),
        SharedDevice(),
        NameMismatch(),
        ManySenders(),
        NewAccount(),
        Health(),
        ProtectionOff(),
        InflowOverDeclared(),
        NewPayers(),
        OwnerPays(),
        EarlyInflow(),
    )
}

__all__ = ["REGISTRY", "Rule"]
