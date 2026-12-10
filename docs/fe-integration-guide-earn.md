# FE integration guide: Earn (cashback, referrals, weekly tasks)

The contract for the app's Earn tab (C5). It grows with each backend step; each section says which step shipped it and how far it was verified.

| Step | What the app gets | State |
|---|---|---|
| C2 | Cashback accrues on successful bills into the user's Earn pot | Shipped, **no endpoint yet** |
| C3 | `POST /earn/move`, cashback removed when a bill is refunded | Not shipped |
| C4 | `GET /earn`, `POST /earn/tasks/{id}/claim`, referral milestones | Not shipped |

## C2: what changes for the app

Nothing the app can call yet. From C2, when `CASHBACK_ENABLED` is on for an environment, each successful airtime, data, electricity or cable bill may add cashback to the user's Earn pot. The pot is not part of the wallet balance and the wallet balance does not change. There is no response field, push or history row for it in this step: the first time the app sees cashback is `GET /earn` (C4).

Facts the Earn tab design can rely on (from the engine, not from a capture):
- Cashback is never more than the rule line says, and is often less: each bill's cashback is capped at half of what our provider pays us on it. Do not compute or promise cashback in the app; show what `GET /earn` returns.
- Airtime and data share one daily cap (₦200 by default).
- Card cashback is off.

## Verification

| Behaviour | Verified live | Notes |
|---|---|---|
| C2 accrual | Not applicable | No endpoint; covered by tests against the real VTPass airtime capture |
