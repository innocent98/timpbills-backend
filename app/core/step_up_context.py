"""The ``X-Step-Up-Token`` of the current request (N18).

Set once per request by ``StepUpTokenMiddleware`` and read by the transaction
gate when a money path does not pass a token itself. One place for every rail
(P2P, bank, request pay, bills, gift cards, betting, ePIN), so a money endpoint
cannot forget the header. Celery tasks never see a value: a background retry
can never spend a customer's step-up.
"""

from contextvars import ContextVar

STEP_UP_HEADER = "X-Step-Up-Token"
MAX_TOKEN_LENGTH = 256

current_step_up_token: ContextVar[str | None] = ContextVar("step_up_token", default=None)
