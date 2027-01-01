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
  P -- yes --> G[Close the case, and confirm again if the rule changes]
```

## Scoring an account

Each sign adds or removes points and is written into the case with its reason. One sign proves nothing (City Notice 3), so a freeze needs 5 points and at least two signs from the records, one of them strong (2 points or more). What the caller says adds one point, but it is a claim and never counts as a sign.

Signs against an account are, for example: it never dealt with the sender before, the sum is far above its own usual month, it was silent for months, the money left again within minutes, or its phone is shared with another account in the case. Signs for it are, for example: a business with steady trade, earlier payments from the same sender, or an agent who cashes out for many people.

The amounts are compared with **the account's own history**, not with fixed limits. The points are in [`signals.py`](../backend/app/engine/signals.py).

## Following the money

Only payments that are large next to what arrived carry stolen money on. Otherwise a grocer who sold rice to a thief would become a suspect. Many small payments count too when together they move half of what arrived. The trail ends at honest shops, and at the victim when money comes back. It is calculated again at every look, so new transfers are followed at once. A bank that isn't connected hides the receiver in its account records, so there we look up the transfer itself, which names it. See [`trace.py`](../backend/app/engine/trace.py).

## More than one stolen payment

Thieves often empty an account in several payments. When the caller names one of them and the amount is not complete, we look for others: minutes apart, and to somebody who was never paid before. One counts only with proof. Either the payments then make exactly the amount that the caller named, in one way only. Or the records tie it to the same thief: it went to the same account, or to an account that is a suspect by its own records and passed the money on to the same place. With such proof the sum still never passes what the caller said they lost. Everything else, such as an amount that is only near, stays a question to the caller. It is neither counted nor frozen, and the case says so. When the payments that the caller names are more than the amount they said, the records count, and the case explains it.

What a caller promised to send later is waited for when it could change the decision. If it has not come when the case must close, or comes after that, the case says so.

## Corrections by officers

When an officer says that a decision was wrong, the signs of that account are kept with the officer's reason. It is for later cases, not for the one in which it was written. The same account gets 5 points less, or more. Another account of the same type with similar signs gets 1, so that one customer's story can't stop the freeze of the next clear theft. The case shows the correction, where it came from, and the score before and after. It changes the balance but can't decide alone: it never counts as one of the two signs.

## Bank rules

Gemini reads each document once and fills in a form: proofs, limits, approvals, duration, night desk. Code then decides which document is in force, following City Notice 1: unknown offices have no authority, replaced and future documents don't count, and a circular wins over a manual. Nothing in the code names a certain bank's limit. When a rule changes during a run, the new document goes through the same path. Until it is read, requests to that bank wait, because citing it for the old terms would be a guess. See [`resolve.py`](../backend/app/rules/resolve.py).

If a bank's answer differs from its document, the answer wins, and the next request includes what the bank asked for.

Some banks offer a permanent and a temporary freeze. We ask for the permanent one when its proof is complete. If a proof is missing and the temporary one needs less, we take the temporary one at once and confirm it when the proof arrives.

Rules count only when all documents of that bank are read, because one missing circular could change them.

## Police reports

A report counts only when it names payments that we had already found in the records, its amount is the sum of exactly those, and its victim is certainly the customer. Words alone are no report: there must be a file. It supports only freezes of money that came from those payments. Each file is judged on its own. Payments that only an unfitting report names are leads: we look at them when nothing else led to a payment.

## Counting the result

Original loss = returned + frozen + what we weren't sure enough to freeze + what was taken out or not frozen in time. The caller is told which of these happened. The case shows each part. It is `RECOVERED` only when less than 300 Tk is missing.

## Releasing money

A release needs proof that the caller owns the account, a statement about the very payment that was frozen, records that support it, such as earlier payments from the same employer, and every proof that the bank's own rule lists. If anything is missing, or the statement could not be checked, the money stays frozen. A code sent to a phone proves nothing when the SIM changed within 72 hours (City Notice 2), so then only a login as the owner counts.

First we check who is asking. Somebody who can't prove that the account is theirs gets the same answer whether it is frozen or not. Then we look for the payment that the freeze holds. Our own freezes name their payments, and a freeze from an earlier shift must fit one recent payment. If two payments could be meant, also two from the same sender, the money stays frozen.

An accepted request is not yet a release. The case ends as `RELEASED` only when the city shows the freeze as released.

A release clears the account in that one case. If money from another victim reaches the same account, it is judged anew.
