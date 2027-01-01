# How the service decides

```mermaid
flowchart TD
  M[Theft report] --> F{Is the payment<br/>in the records?}
  F -- no --> Ask[Ask the caller for proof]
  F -- yes --> T[Follow the money to every account]
  T --> S[Score each account]
  S -->|5 or more, and two signs| Fr[Freeze the stolen part]
  S -->|3 or 4| W[Watch it, and say that we are unsure]
  S -->|below 3| N[Leave it alone]
  Fr --> P{Permanent?}
  P -- no --> R[Renew it, and confirm with the police report]
  P -- yes --> G[Guard it until the end of the night]
```

## Scoring an account

Each sign adds or removes points and is written into the case with its reason. One sign proves nothing (City Notice 3), so a freeze needs at least two signs and 5 points.

Signs against an account are, for example: it never dealt with the sender before, the sum is far above its own usual month, it was silent for months, the money left again within minutes, or its phone is shared with another account in the case. Signs for it are, for example: a business with steady trade, earlier payments from the same sender, or an agent who cashes out for many people.

The amounts are compared with **the account's own history**, not with fixed limits. The points are in [`signals.py`](../backend/app/engine/signals.py).

## Following the money

Only payments that are large next to what arrived carry stolen money on. Otherwise a grocer who sold rice to a thief would become a suspect. The trail ends at honest shops. It is calculated again at every look, so new transfers are followed at once. See [`trace.py`](../backend/app/engine/trace.py).

## Corrections by officers

When an officer says that a decision was wrong, the signs of that account are kept with the officer's reason. A later account of the same type with similar signs gets 3 points less, or more, and the case shows the correction. It changes the balance but can't decide alone: strong new evidence still counts.

## Bank rules

Gemini reads each document once and fills in a form: proofs, limits, approvals, duration, night desk. Code then decides which document is in force, following City Notice 1: unknown offices have no authority, replaced and future documents don't count, and a circular wins over a manual. Nothing in the code names a certain bank's limit. When a rule changes during a run, the new document goes through the same path. See [`resolve.py`](../backend/app/rules/resolve.py).

If a bank's answer differs from its document, the answer wins, and the next request includes what the bank asked for.

## Releasing money

A release needs proof that the caller owns the account, a statement about the money, and records that support it, such as earlier payments from the same employer. A code sent to a phone proves nothing when the SIM changed within 72 hours (City Notice 2).
