# Known limits and rejected options

## Known limits

We know about these and chose not to hide them.

- **An honest private seller can be frozen.** Somebody sells a motorcycle, and the buyer pays with stolen money. A stranger's large payment that is far above the seller's usual month looks the same in the records as a thief's account, so it can reach the 5 points for a freeze. A release is then hard as well: it needs records that support the seller, such as two earlier payments of a similar size from the same sender or the steady trade of a shop, and a one-time sale has neither. Only the stolen part is frozen, never the whole account. The seller's bank has to sort it out with them.
- **A correction does not reopen a closed case.** An officer can say that a decision was wrong after the case closed. That counts for later cases only. The city refuses new actions in a closed case, unless one of its freezes is under review, so the old freeze stays until a release request succeeds.
- **When Gemini is down, some messages are not read again.** Simple keyword rules then sort the messages, so clear theft reports are still handled. But a message that these rules take for a general question is answered with "We can't look this up now", and it is not read again when Gemini is back. If it was really an unusual theft report, the customer has to write again.
- **When Gemini is down, files and new rules wait.** Nothing else can read a police report that was scanned, so a temporary freeze that needs one may end before it is confirmed. Requests to a bank with a new, unread document wait too.
- **One message starts one request.** If a customer reports a theft and asks about a salary in the same message, we handle only one of the two, and the other needs its own message.
- **We see less at a bank that isn't connected.** Its records show only tonight's transfers and no balance. We follow the money through it by looking up each transfer, but there are fewer signs to judge its accounts by.
- **The admin approves and suspends officers one at a time.** There is no switch for all officers of a bank.
- **One process handles each deployment.** That is enough for the runs here, but a country's banks would need the work to be shared by several.

## Options we rejected

- **Letting the language model decide or give the points.** It can be talked into things by the text it reads, and the same case could end differently twice. It reads and writes language, and code decides.
- **Fixed amount limits, such as "freeze above 50,000 Tk".** A large sum is normal for a shop and strange for a student. So each account is compared with its own history.
- **Freezing because the caller says so.** Then anybody could block a neighbour or a seller after a quarrel. The caller's words can add a point, but the records must show two signs.
- **A higher score for a freeze, to protect honest sellers.** In the records, the honest seller of a motorcycle and a thief's account get the same points. A higher limit would let the thieves through as well.
- **Freezing when we are unsure.** We watch the account for 15 city minutes. If nothing new turns up, we leave it alone and tell the victim that we weren't sure enough.
- **A release button for officers.** One click could hand stolen money to a thief with a good story. Officers can correct us and explain why, but every release goes through the same proof.
- **A message queue and several services.** PostgreSQL already stores the events and the work. A second system could disagree with it, and there would be more to restart when something breaks.
