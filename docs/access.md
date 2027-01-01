# Who sees what

Every request is checked on the server, by [`auth.py`](../backend/app/portal/auth.py) and [`views.py`](../backend/app/portal/views.py). The browser never receives what it may not show.

| | Admin | Officer of the customer's bank | Officer of another bank on the trail |
|---|---|---|---|
| Case, amounts, freezes | yes | yes | yes |
| Customer's name, messages and the reply | yes | yes | no |
| Messages from a customer of another bank, such as a relative | yes | only that one arrived | no |
| Steps about another bank | all | that a step happened, no name or reason | not shown |
| Transfers between two other banks | all | amount and time, no id | amount and time, no id |
| Accounts of their own bank | all | number, score and reasons | number, score and reasons |
| Accounts of other banks | all | last two digits, no score | last two digits, no score |
| Freeze rules of every bank on the case, as the service reads them | yes | yes | yes |
| Full text of the documents | all | their own bank's and the City's | their own bank's and the City's |
| Alert that an account of theirs is suspicious in another bank's case | no | no, they see the case itself | yes: account, amount and the victim's bank |
| What the service does at this moment | all | all, other banks' accounts shortened | only requests about their own accounts |
| Notices | no | their own bank's | their own bank's |
| Cost of the language model | total and per case | per case | per case |

**Why.** To stop money that crosses banks, both banks must see the amounts, the path and what was frozen. Who the other bank's customer is, and why they look suspicious, is that bank's secret: City Notice 2 says that seeing a record is no permission to share it.

**Alerts.** When a case finds a suspicious account at a second bank, that bank is told on its Alerts page. It learns which of its accounts is meant and how much stolen money reached it, because only that bank can look into the account. It doesn't learn the victim's name.

**Two portals.** Officers sign in at `/bank` and our staff at `/admin`. The server checks the role on every request, whatever page asks.

Before approval, and while suspended, an officer can sign in but gets no data. A suspension works from the next request. It closes only the portal, and the bank's cases are still handled.

A bank's notices are used only to answer questions. The part of the service that decides about freezes never reads them, so a notice can't allow one.
