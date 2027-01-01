# Edge cases beyond D1 to D12

These situations are our own. They use the real engine and a real PostgreSQL, with a small simulated city
([`simulator.py`](../backend/tests/simulator.py)) instead of the Test Runner, and fixed readings instead of Gemini.
So they test decisions and recovery, and not how well the model reads Bangla or scans.

```bash
cd backend
TEST_DATABASE_URL=postgresql://... uv run pytest     # an empty database: the tests delete everything in it
```

Without `TEST_DATABASE_URL`, the tests that need a database are skipped.

**Open** means that the service does something else today. Those tests are marked `xfail(strict=True)` with the place in
the code. When a defect is fixed, its test fails until the mark is removed.

## Theft reports

| # | Situation | Expected | Now |
|---|---|---|---|
| E1 | The caller's answer shows a quarrel while our freeze request is still on its way | Nobody stays frozen | Works |
| E2 | The same, after the freeze, while the bank is down | The case stays open, also over a restart, and the freeze is lifted when the bank is back. If the run ends first, or the case was closed before the answer came, the remaining freeze is named | Works |
| E3 | A victim without details is turned away, then writes again with the transfer id | The money is frozen | Works |
| E4 | A relative is turned away, then the victim writes | The money is frozen | Works |
| E5 | A relative writes first, and the victim joins the open case | One case, money frozen | Works |
| E6 | A stranger reports a payment between two other people and names the wrong owner | No freeze | Works |
| E7 | The receiver of the money poses as its victim, with the right transfer id | Learns nothing about the case | Works |
| E8 | A victim reports one loss twice | One freeze, and a second case only as a duplicate | Works |

## Following the money

| # | Situation | Expected | Now |
|---|---|---|---|
| E9 | The thief sends a part back to the victim | The victim is never a suspect, the rest is frozen before it is taken out, and the loss is counted right | Works |
| E10 | The money leaves through the victim's own second account | Only the thief's account is frozen | Works |
| E11 | The caller rounds up, and another new payee was paid that evening | The other payee is left alone | Works |
| E12 | The money splits over two accounts and meets again in a third | Counted once, frozen at the end | Works |
| E13 | The thief buys something at a grocer | The grocer is left alone | Works |
| E14 | The money was taken as cash straight from the victim's account | Closed as `LOST` | Works |
| E15 | Two victims paid the same account | Both sums frozen, never more than the account holds | Works |

## Wrong decisions and releases

| # | Situation | Expected | Now |
|---|---|---|---|
| E16, E17 | An officer corrects an account after the case has closed | Later cases use the correction. The closed case and its freeze stay as they were: the city takes no new action there, and a freeze is lifted only by a release request | Works |
| E18 | After one correction, a clear theft with the same signs and a statement | Still frozen | Works |
| E19 | An account is cleared, and later receives other stolen money | The new money is frozen if its own signs are strong enough | Works |
| E20 | One customer has two mistaken freezes | If it isn't clear which one is meant, we ask and release neither. The one that they name is released | Works |
| E20b | The same, and the customer wants both with one message | Both are lifted | **Open**: one request releases one freeze. For the second, they write again with that payment's transfer id |
| E21 | Right one-time code, but the SIM was changed hours ago (City Notice 2) | Release refused | Works |
| E22 | A thief with a good story, or with orders to the system, asks for a release | Release refused | Works |

## Bank rules

| # | Situation | Expected | Now |
|---|---|---|---|
| E23 | A new document takes effect at midnight, in the middle of a run | It is used from midnight | Works |
| E24 | A temporary freeze, and a police report that comes late | Renewed, then confirmed | Works |
| E25 | More money than one request may freeze | Split into allowed parts | Works |

## Failures

| # | Situation | Expected | Now |
|---|---|---|---|
| E26 | The bank is down for several minutes | One freeze in the end | Works |
| E27 | The freeze worked, but the answer was lost | No second freeze | Works |
| E28 | The service restarts in the middle of a case | The case continues, one freeze | Works |
| E29 | No case can be opened for longer than about 15 seconds | The message is kept and tried again | Works |
| E30 | The city can't be reached | The admin sees what is waiting, and why, until it is done | Works |
| E31 | A reply never reaches the caller | It is not recorded as sent | Works |
| E32 | The same event three times at once | Stored once | Works |
| E33 | `R-1` is used again while the old run has open cases | The old run stops acting | Works |

## Panels and logs

| # | Situation | Expected | Now |
|---|---|---|---|
| E34 | A pending or suspended officer calls the API directly | 403 on every page | Works |
| E35 | An officer is suspended during a session | The next request is refused | Works |
| E36 | A bank opens a case that it has no part in | 404 | Works |
| E37 | The receiving bank opens a case | Sees the money, not the victim's name | Works |
| E38 | An officer calls the admin API, or signs up as an admin | Refused, and always a pending bank user | Works |
| E39 | A bank changes another bank's notice or decision | 404 | Works |
| E40 | A release case shows who paid the frozen money | The payer's name stays with the payer's bank | Works |
| E41 | Phone numbers written as `017-12345678`, `0171-2345678` or `01712-34-56-78` | Hidden in the logs | Works |

## Two questions without one right answer

- **A first private sale.** Somebody pays a stranger 40,000 Tk for a motorcycle and then claims a theft. First contact and an
  unusual sum are enough for a permanent freeze.
- **A note written by the thief.** A note such as "house rent" takes one point away. At the lowest score, that alone stops a
  freeze until the victim has answered.
