# A referred friend qualifies with any payment of 1,000 naira or more

Date: 2026-12-17. Branch `feature/referral-any-payment`.

## What shipped

Migration `202701010001` sets `REFERRAL_TRIGGER = both` and
`REFERRAL_MIN_TRANSFER_AMOUNT_NAIRA = 1000`. No service code changed: the
`both` mode already existed (`app/services/earn_program.py`).

## Why

Only a bill qualified. A friend who sends money should count too.

## What counts

| Payment by the friend | Counts | When the reward arrives |
|---|---|---|
| Any purchase of 1,000 or more (airtime, data, electricity, cable, education, gift card, betting, ePIN, international airtime) | yes | when the purchase succeeds, including delayed ones |
| Send to another Timpbills user, 1,000 or more | yes | about 24 hours later (hourly sweep) |
| Bank transfer of 1,000 or more to an account not in their own name | yes | about 24 hours later |
| Transfer to the inviter, or to the friend's own bank account | no | |

Transfers must be made within 30 days of sign up, and need a verified BVN.

## Known risk: the same money can be passed around

A transfer costs the friend nothing when the money comes back through a third
person. Bounded by: one BVN per friend, 5 paid referrals a day, 50,000 naira per
inviter for life, and no credit for a transfer to the inviter. Raised by the
automated security review on 2026-12-17; the owner asked for money sent to
count. If it is abused, set `REFERRAL_TRIGGER` back to `bill`.

## Text the app shows

`reward_settings._qualifies` builds it: "sends N1,000 or more to someone other
than you within 30 days, or pays a bill of N1,000 or more". Taken from the code,
not captured from a running server. Response shapes are unchanged.

## Verification

Single head, upgrade, downgrade and upgrade again on a scratch Postgres 16; the
three rows checked after each step.

## Operate and roll back

Applies on deploy. `alembic downgrade -1` removes the two rows, and the code
defaults (bills only, 5,000) apply again. A friend still pending who already made
a qualifying transfer inside the window is paid by the next sweep.

## Follow ups

* Neither key is editable in the admin console.
* The website FAQ and invite pages still say "first bill payment".
