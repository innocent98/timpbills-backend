"""Marks the two legs of a forced reversal (AML Task 9).

A reference is 12 digits of Lagos time, then the class prefix
(``app/utils/references.py``), so the prefix is matched at that position. A
returned amount is not a payment the customer chose to make: limits, rewards,
recent recipients and AML rules leave it out.
"""

RETURN_PREFIX = "TMRV"
_PREFIX_AT = 12


def is_return(reference: str | None) -> bool:
    return reference is not None and reference.startswith(RETURN_PREFIX, _PREFIX_AT)


def not_return(column):
    """SQL filter on a ``Transaction.reference`` column."""
    return ~column.like("_" * _PREFIX_AT + RETURN_PREFIX + "%")
