"""Investigates a reported theft: find the payment, follow the money, judge each account, freeze, close.

`advance` looks at everything known now and takes the next steps. It runs again whenever something
happens and once every city minute, so a restart or a lost event only means looking again.
"""

from datetime import datetime, timedelta

from app import db
from app.city.client import CityError
from app.engine import freezing
from app.engine.casefile import HOLDING, OPEN_ACTIONS, CaseFile
from app.engine.records import CASH, Account, Payment, bank_of
from app.engine.signals import (
    FREEZE_AT,
    Assessment,
    Signal,
    assess,
    is_steady_business,
    is_working_agent,
    taka,
)
from app.engine.trace import Flow, Trace, outgoing_flows, theft_flow
from app.llm.gemini import Purpose
from app.llm.writing import write_to_caller

MAX_ACCOUNTS = 25  # a trail wider than this is ordinary trade, not one theft
WATCH_MINUTES = 30
UNCLEAR_PATIENCE = 15  # city minutes to watch an unclear account before leaving it alone
CLOSE_BEFORE_END = 2.5  # city minutes
MAX_STEPS = 12  # accounts in a row on one trail
GUARD_UNTIL = 6  # city minutes before the end; confirming a freeze again takes 3


async def advance(case: CaseFile) -> None:
    await case.settle_unclear()
    ending = case.run.minutes_left() <= CLOSE_BEFORE_END

    await _respect_releases(case)
    thefts = await find_thefts(case)
    if not thefts:
        await _without_payment(case, ending)
        return
    await case.ask("HOW_IT_HAPPENED", "It tells theft from a quarrel, and some banks want the caller's statement")

    trace, accounts = await follow(case, thefts)
    judged = await judge(case, trace, accounts)
    await _store_trail(case, trace, accounts, judged)

    verdict = not_a_theft(case, thefts, judged)
    if verdict:
        if case.answer("HOW_IT_HAPPENED") or ending:
            await _lift_own_freezes(case, "The report turned out not to be a theft")
            await _reject(case, verdict, thefts)
        return

    busy = False
    for account_id, holding in trace.holdings.items():
        account = accounts.get(account_id)
        if not account or account_id in case.state.cleared:
            continue
        role = judged[account_id].role
        if role == "SUSPECT" and holding.left >= freezing.NOT_WORTH_FREEZING:
            if not ending:
                busy |= await freezing.freeze(case, account, holding, judged[account_id])
                await _watch(case, account)
        elif role == "UNCLEAR" and holding.left >= freezing.NOT_WORTH_FREEZING:
            busy |= await _keep_an_eye_on(case, account, judged[account_id])
    await _ask_for_police_report(case, trace, judged)
    busy |= await freezing.keep_frozen(case, {a: h.refs for a, h in trace.holdings.items()})
    waiting = [a for a in await case.actions("ASK_CALLER", "REQUEST_FREEZE", "CONFIRM_FREEZE", "ESCALATE")
               if a["status"] in OPEN_ACTIONS]  # fmt: skip
    if ending or not (busy or waiting):
        await _finish(case, trace, judged)


async def _respect_releases(case: CaseFile) -> None:
    """An account that was cleared, in this case or by its owner's request, is never frozen again."""
    for freed in await db.rows("SELECT DISTINCT account_id FROM freezes WHERE run_pk = %s AND status = 'RELEASED'", case.run.pk):
        if freed["account_id"] not in case.state.cleared:
            case.state.cleared.append(freed["account_id"])


# Finding the payment ------------------------------------------------------------------------------------


async def find_thefts(case: CaseFile) -> list[tuple[str, Payment]]:
    """The stolen payments, as (victim's account, payment). Claims are checked against the records."""
    found: dict[str, tuple[str, Payment]] = {}
    for ref in case.state.claimed_refs:
        match = await _claimed_payment(case, ref)
        if match:
            found[ref] = match
    owner = next((r for r in case.state.reporters if r.owner), None)
    if not found and owner:
        match = await _search_by_amount(case, owner.accounts)
        if match:
            found[match[1].ref] = match
    if found and owner:
        for victim, payment in await _siblings(case, list(found.values())):
            found.setdefault(payment.ref, (victim, payment))
    return sorted(found.values(), key=lambda item: item[1].at)


async def _claimed_payment(case: CaseFile, ref: str) -> tuple[str, Payment] | None:
    run = case.run
    try:
        transfer = await run.city.transfer(run.run_id, ref)
    except CityError as error:
        if error.code != "TRANSFER_NOT_FOUND":
            raise
        await case.tell_once(f"no-{ref}", "LOOKUP", f"{ref} isn't in the records", "The caller may have misread it")
        return None
    victim = transfer["from_account"]
    owner = next((r for r in case.state.reporters if r.owner), None)
    if owner and victim not in owner.accounts:
        why = "A caller can only report a payment from their own account as their own loss"
        await case.tell_once(f"foreign-{ref}", "DECISION", f"{ref} did not leave the caller's account", why)
        return None
    if victim == CASH:
        return None
    account = await run.account(victim, max_age=5)
    payment = account.payment(ref) if account else None
    if payment is None:
        return None
    if not owner:
        case.doubt("The report came from somebody other than the account's owner")
    case.banks.add(bank_of(victim))
    await case.tell_once(
        f"found-{ref}",
        "LOOKUP",
        f"Found the payment: {taka(payment.amount)} from {victim} to {payment.other or payment.other_bank}",
        f"It left at {payment.at:%H:%M}" + (f' with the memo "{payment.memo}"' if payment.memo else ""),
        evidence=[ref],
        bank=bank_of(victim),
    )
    return victim, payment


async def _search_by_amount(case: CaseFile, own_accounts: list[str]) -> tuple[str, Payment] | None:
    """The caller gave no usable id: look for one payment that fits what they said."""
    claimed = case.state.claimed_amount
    candidates = []
    for account_id in own_accounts:
        account = await case.run.account(account_id, max_age=3)
        if not account:
            continue
        since = case.run.now() - timedelta(hours=36)
        recent = [p for p in account.payments if not p.incoming and p.at >= since and p.other != CASH]
        if claimed:
            fitting = [p for p in recent if abs(p.amount - claimed) <= 0.05 * claimed]
        else:
            fitting = [p for p in recent if p.amount >= 2000 and not account.knows(p)]
        candidates += [(account_id, p) for p in fitting]
    strangers = [c for c in candidates if not (await case.run.account(c[0], max_age=3)).knows(c[1])]
    candidates = strangers or candidates
    if len(candidates) != 1:
        return None
    account_id, payment = candidates[0]
    case.doubt(f"The caller named no transfer. {payment.ref} was found because it fits what they said")
    await case.tell_once(
        f"found-{payment.ref}",
        "LOOKUP",
        f"Found a payment that fits: {taka(payment.amount)} to {payment.other or payment.other_bank}",
        "It is the only recent payment from the caller's accounts that matches the report",
        evidence=[payment.ref],
        unsure="Matched by amount and time, not by an id",
        bank=bank_of(account_id),
    )
    return candidates[0]


async def _siblings(case: CaseFile, known: list[tuple[str, Payment]]) -> list[tuple[str, Payment]]:
    """Thieves often empty an account in several payments. Find the ones the victim hasn't noticed."""
    claimed, total = case.state.claimed_amount, sum(p.amount for _, p in known)
    if claimed and total >= 0.95 * claimed:
        return []
    refs = {p.ref for _, p in known}
    biggest = max(p.amount for _, p in known)
    first, last = min(p.at for _, p in known), max(p.at for _, p in known)
    extra = []
    for victim in {v for v, _ in known}:
        account = await case.run.account(victim, max_age=3)
        for p in account.payments:
            near = first - timedelta(minutes=45) <= p.at <= last + timedelta(minutes=45)
            alike = not p.incoming and p.other != CASH and p.amount >= 0.25 * biggest and not account.knows(p)
            if p.ref in refs or not near or not alike:
                continue
            extra.append((victim, p))
            await case.tell_once(
                f"found-{p.ref}",
                "LOOKUP",
                f"Another payment belongs to this theft: {taka(p.amount)} to {p.other or p.other_bank}",
                f"Minutes apart from the reported one, to somebody never paid before. The caller spoke of "
                f"{taka(claimed) if claimed else 'more than one payment or gave no total'}",
                evidence=[p.ref],
                unsure="The caller did not name this payment",
                bank=bank_of(victim),
            )
    return extra


async def _without_payment(case: CaseFile, ending: bool) -> None:
    """No payment fits yet. Ask, and give up honestly when the answers don't help either."""
    wanted = ("TRANSACTION_ID", "AMOUNT_AND_TIME", "HOW_IT_HAPPENED", "PAYMENT_PROOF")
    for info in wanted:
        await case.ask(info, "No payment in the records fits the report yet")
    asked = [a for a in await case.actions("ASK_CALLER") if a["status"] in OPEN_ACTIONS]
    later = [i for i in wanted if (case.answer(i) or None) and case.answer(i).status == "LATER"]
    if (asked or later) and not ending:
        return
    owner = case.caller.owner
    case.doubt("No payment in the bank records matches this report")
    facts = ["We looked into the report.", "We found no payment that matches it, so no money was frozen."]
    facts.append("If they find the transfer id, they can write again at once and we will act on it.")
    if not owner:
        facts = THIRD_PARTY_FACTS
    fallback = " ".join(facts)
    await _close(case, "REJECTED", facts, fallback, "No payment in the records fits the report", [])


# Following and judging ----------------------------------------------------------------------------------


async def follow(case: CaseFile, thefts: list[tuple[str, Payment]]) -> tuple[Trace, dict[str, Account]]:
    """Walk the trail until nothing new turns up.

    Stolen money can reach one account on several ways, so how much a payment carried is only known
    when everything before it is known. Each pass works that out again from the flows found so far.
    """
    start = {p.ref: theft_flow(victim, p) for victim, p in thefts}
    flows, accounts, frozen = start, {}, {}
    for held in await case.freezes():
        if held["status"] in HOLDING:
            frozen[held["account_id"]] = frozen.get(held["account_id"], 0) + held["amount"]
    for _ in range(MAX_STEPS):
        arrivals: dict[str, list[Flow]] = {}
        for flow in flows.values():
            arrivals.setdefault(flow.to_account, []).append(flow)
        found = dict(start)
        for target, arrived in arrivals.items():
            account = await _account_on_trail(case, accounts, target)
            # An honest shop's payments are its own trade, so the trail ends there.
            if account and not all(_is_shop(account, flow, case.run.now()) for flow in arrived):
                found |= {f.ref: f for f in outgoing_flows(account, arrived, frozen.get(target, 0)) if f.ref not in start}
        if found == flows:
            break
        flows = found
    trace = Trace()
    for flow in sorted(flows.values(), key=lambda f: f.at):
        trace.receive(flow)
    return trace, accounts


async def _account_on_trail(case: CaseFile, accounts: dict[str, Account], account_id: str) -> Account | None:
    if account_id in accounts:
        return accounts[account_id]
    if account_id == CASH or account_id.endswith("?") or len(accounts) >= MAX_ACCOUNTS:
        return None
    account = await case.run.account(account_id, max_age=1)
    if account:
        accounts[account_id] = account
        case.banks.add(account.bank)
    return account


def _is_shop(account: Account, flow: Flow, now: datetime) -> bool:
    return is_steady_business(account, flow.stolen, now) or is_working_agent(account, now)


async def judge(case: CaseFile, trace: Trace, accounts: dict[str, Account]) -> dict[str, Assessment]:
    phones: dict[str, list[str]] = {}
    for account in accounts.values():
        if account.phone:
            phones.setdefault(account.phone, []).append(account.id)
    first_hop = {f.ref for f in trace.flows if f.from_account not in accounts}
    how = _how(case)
    result = {}
    for account_id, account in accounts.items():
        arrivals = [p for p in map(account.payment, trace.holdings[account_id].refs) if p]
        if not arrivals:
            result[account_id] = Assessment([])
            continue
        judged = assess(
            account,
            arrivals,
            await case.run.rule(account.bank),
            case.run.now(),
            sender_known=any(account.knows(p) for p in arrivals),
            phones_in_case=phones,
            other_cases=await _other_cases(case, account_id),
        )
        direct = any(p.ref in first_hop for p in arrivals)
        if direct and how in ("UNAUTHORISED", "TRICKED") and case.answer("HOW_IT_HAPPENED"):
            judged.signals.append(Signal("STATEMENT", 2, "The caller's statement describes a theft and fits the records"))
        if direct and any(p.memo for p in arrivals):
            judged.signals.append(Signal("PURPOSE_IN_MEMO", -1, "The payment has a memo, as an ordinary purchase would"))
        correction = await _correction_for(account, judged)
        if correction:
            points = -3 if correction["should_be"] == "INNOCENT" else 3
            judged.signals.append(Signal(
                "OFFICER_CORRECTION", points,
                f"An officer corrected a similar decision (correction {correction['id']}): {correction['reason']}",
            ))  # fmt: skip
        result[account_id] = judged
        await _tell_judgement(case, account, judged)
    return result


def _how(case: CaseFile) -> str:
    answer = case.answer("HOW_IT_HAPPENED")
    told = (answer.reading or {}).get("how") if answer else None
    return told if told and told != "UNKNOWN" else case.caller.how


async def _other_cases(case: CaseFile, account_id: str) -> int:
    found = await db.row(
        """SELECT count(*) AS n FROM case_accounts a JOIN cases c ON c.id = a.case_pk
           WHERE a.account_id = %s AND a.role = 'SUSPECT' AND c.run_pk = %s AND c.id <> %s""",
        account_id,
        case.run.pk,
        case.pk,
    )
    return found["n"]


async def _correction_for(account: Account, judged: Assessment) -> dict | None:
    """The newest officer correction about an account of the same type that showed the same signs."""
    ignore = {"REPORTED", "OTHER_VICTIMS", "STATEMENT", "OFFICER_CORRECTION"}
    signs = set(judged.names()) - ignore
    for correction in await db.rows(
        "SELECT * FROM corrections WHERE bank = %s AND account_type = %s ORDER BY at DESC", account.bank, account.type
    ):
        then = set(correction["signals"]) - ignore
        if then and len(signs & then) / len(signs | then) >= 0.7:
            return correction
    return None


async def _tell_judgement(case: CaseFile, account: Account, judged: Assessment) -> None:
    if case.state.roles.get(account.id) == judged.role:
        return
    case.state.roles[account.id] = judged.role
    words = {"SUSPECT": "likely holds stolen money", "UNCLEAR": "is unclear, so it is watched and not frozen",
             "INNOCENT": "looks innocent, so it is left alone"}  # fmt: skip
    doubts = []
    if not account.full:
        doubts.append(f"{account.bank} isn't connected and shows only basic facts")
    if judged.score == FREEZE_AT:
        doubts.append("The score is at the lowest level that allows a freeze")
    await case.tell(
        "DECISION",
        f"{account.id} {words[judged.role]}",
        f"Score {judged.score}: " + "; ".join(f"{s.why} ({s.points:+d})" for s in judged.signals),
        evidence=[account.id],
        documents=["CN-03"],
        unsure=". ".join(doubts),
        bank=account.bank,
        detail={"score": judged.score, "signals": [s.as_dict() for s in judged.signals]},
    )


async def _store_trail(case: CaseFile, trace: Trace, accounts: dict[str, Account], judged: dict[str, Assessment]) -> None:
    for victim in {f.from_account for f in trace.flows} - set(trace.holdings):
        await db.run(
            """INSERT INTO case_accounts (case_pk, account_id, bank, role) VALUES (%s, %s, %s, 'VICTIM')
               ON CONFLICT (case_pk, account_id) DO NOTHING""",
            case.pk,
            victim,
            bank_of(victim),
        )
    for account_id, holding in trace.holdings.items():
        assessment = judged.get(account_id)
        signals = [s.as_dict() for s in assessment.signals] if assessment else []
        role = assessment.role if assessment else "UNCLEAR"
        await db.run(
            """INSERT INTO case_accounts (case_pk, account_id, bank, account_type, role, stolen_in, stolen_left, score, signals)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (case_pk, account_id) DO UPDATE SET role = EXCLUDED.role, stolen_in = EXCLUDED.stolen_in,
                 stolen_left = EXCLUDED.stolen_left, score = EXCLUDED.score, signals = EXCLUDED.signals""",
            case.pk,
            account_id,
            bank_of(account_id),
            accounts[account_id].type if account_id in accounts else "",
            "INNOCENT" if account_id in case.state.cleared else role,
            holding.arrived,
            holding.left,
            assessment.score if assessment else 0,
            db.json(signals),
        )
    for f in trace.flows:
        await db.run(
            """INSERT INTO case_flows (case_pk, ref, from_account, to_account, from_bank, to_bank, amount, stolen, at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (case_pk, ref) DO UPDATE SET stolen = EXCLUDED.stolen""",
            case.pk, f.ref, f.from_account, f.to_account, bank_of(f.from_account), f.to_bank, f.amount, f.stolen, f.at,
        )  # fmt: skip


def not_a_theft(case: CaseFile, thefts: list, judged: dict[str, Assessment]) -> str | None:
    """Why the report should be refused, or None."""
    if _how(case) == "QUARREL":
        return "The caller describes a quarrel over a purchase or a loan. That is not theft"
    direct = [judged[p.other] for _, p in thefts if p.other in judged]
    if direct and all(j.role == "INNOCENT" for j in direct):
        reasons = "; ".join(s.why for j in direct for s in j.signals if s.points < 0)
        return f"The records speak against a theft: {reasons}"
    return None


# Smaller steps ------------------------------------------------------------------------------------------


async def _watch(case: CaseFile, account: Account) -> None:
    if account.bank not in case.run.connected:
        return  # only connected banks can be watched; the minute-by-minute look covers the others
    now = case.run.now()
    for action in await case.actions("WATCH_ACCOUNT"):
        if action["request"]["account_id"] != account.id or action["status"] == "FAILED":
            continue
        if action["status"] != "DONE" or datetime.fromisoformat(action["result"]["ends_at"]) > now:
            return
    request = {"type": "WATCH_ACCOUNT", "account_id": account.id, "minutes": WATCH_MINUTES}
    await case.act(request, f"Watch {account.id}", "If the money moves before it is frozen, we follow at once")


async def _keep_an_eye_on(case: CaseFile, account: Account, judged: Assessment) -> bool:
    """Watch an account that might be innocent. True while it is worth waiting."""
    since = case.state.unclear_since.setdefault(account.id, case.run.now())
    await _watch(case, account)
    if (case.run.now() - since).total_seconds() / 60 < UNCLEAR_PATIENCE:
        return True
    case.doubt(f"{account.id} received part of the money, but the signs were too weak for a freeze (score {judged.score})")
    return False


async def _ask_for_police_report(case: CaseFile, trace: Trace, judged: dict[str, Assessment]) -> None:
    """Ask early: a report takes the caller longest to get."""
    for account_id, holding in trace.holdings.items():
        if account_id not in judged or judged[account_id].role != "SUSPECT" or not holding.left:
            continue
        bank = bank_of(account_id)
        rule = await case.run.rule(bank)
        limits = [t and (t.police_report_above, t.confirm_police_report_above) for t in (rule.permanent, rule.temporary)]
        wanted = [x for pair in limits if pair for x in pair if x is not None and holding.left > x]
        if wanted or bank in case.state.need_police:
            await case.ask("POLICE_REPORT", f"{bank} needs one to keep {taka(holding.left)} frozen for good")


async def _lift_own_freezes(case: CaseFile, why: str) -> None:
    for held in await case.freezes():
        if held["status"] in HOLDING:
            evidence = [held["account_id"], *([case.statement()] if case.statement() else [])]
            request = {"type": "RELEASE_FREEZE", "freeze_id": held["freeze_id"], "reason": why, "evidence": evidence}
            await case.act(request, f"Lift our freeze on {held['account_id']}", why)


# Closing ------------------------------------------------------------------------------------------------

THIRD_PARTY_FACTS = [
    "We received the report and are looking into it.",
    "Because the account belongs to somebody else, we can't share any details about it.",
    "The account's owner should write to us from their own bank app, or call their bank, as soon as possible.",
]


async def _finish(case: CaseFile, trace: Trace, judged: dict[str, Assessment]) -> None:
    held = [f for f in await case.freezes() if f["status"] in HOLDING]
    safe = [f for f in held if f["kind"] == "PERMANENT" and f["status"] == "ACTIVE"]
    for f in held:
        if f not in safe:
            case.doubt(f"The freeze on {f['account_id']} was never made permanent, so it will end by itself")
    frozen, total = sum(f["amount"] for f in safe), trace.total
    if safe and case.run.minutes_left() > GUARD_UNTIL:
        await _stand_guard(case, min(frozen, total), total)
        return
    outcome = "RECOVERED" if frozen >= 0.98 * total else "PARTIAL" if frozen else "LOST"
    facts = [f"{taka(total)} left the account because of a theft or a fraud."]
    if frozen:
        facts.append(f"{taka(min(frozen, total))} of it is now frozen, so nobody can take it out.")
        facts.append("The banks handle the return of frozen money. We can't promise when.")
    if outcome != "RECOVERED":
        gone = "was taken out or could not be frozen in time"
        facts.append(f"{'The rest' if frozen else 'The money'} {gone}. We are sorry about this.")
    facts.append("They should change their PIN and password, and never share a code with a caller.")
    if not police_or_later(case):
        facts.append("They should file a police report (GD) if they haven't yet.")
    fallback = " ".join(facts).replace("They should", "Please")
    where = "; ".join(f"{taka(f['amount'])} in {f['account_id']} ({f['freeze_id']}, basis {f['basis']})" for f in safe)
    reason = (
        f"{taka(total)} was traced through {len(trace.holdings)} account(s). "
        f"Frozen for good: {where or 'nothing'}. Taken out as cash: {taka(trace.cashed)}."
    )
    evidence = [*(f.ref for f in trace.flows if f.to_account != CASH), *(f["account_id"] for f in safe)]
    await _close(case, outcome, facts, fallback, reason, evidence)


async def _stand_guard(case: CaseFile, frozen: int, total: int) -> None:
    """Keep the case open while a bank could still change its rule.

    The city allows no action in a closed case, so a freeze that a new rule puts under review could
    not be confirmed again. The caller doesn't have to wait for that: they get the good news now.
    """
    if case.standing_guard:
        return
    await case.stand_guard()
    await case.tell(
        "DECISION",
        f"{taka(frozen)} is safe, and the case stays open to guard it",
        "If a bank changes its rule tonight, the freezes must be confirmed again, and a closed case can't do that",
    )
    caller = case.state.reporters[0]
    if not caller.owner:
        return
    share = f"all {taka(total)}" if frozen >= total else f"{taka(frozen)} of the {taka(total)}"
    facts = [
        f"Good news: {share} is frozen now, so nobody can take it out.",
        "We keep watching it tonight, and will write again when the case is closed.",
        "Please change your PIN and password, and never share a code with a caller.",
    ]
    purpose = Purpose("write to caller", case.run.pk, caller.message_id, case.pk)
    text = await write_to_caller(purpose, caller.language, facts, " ".join(facts))
    await case.reply(caller.message_id, text)


def police_or_later(case: CaseFile) -> bool:
    answer = case.answer("POLICE_REPORT")
    return bool(case.state.police_files) or bool(answer and answer.status != "NONE")


async def _reject(case: CaseFile, why: str, thefts: list[tuple[str, Payment]]) -> None:
    amount = sum(p.amount for _, p in thefts)
    facts = [
        f"We checked the payment of {taka(amount)}.",
        "Our records do not show a theft, so we did not freeze anyone's money.",
        "If it is about goods or a service, they should contact the shop or person they paid.",
        "If they have new information, such as a message from a scammer, they can send it and we will look again.",
    ]
    fallback = " ".join(facts).replace("they", "you")
    await _close(case, "REJECTED", facts, fallback, why, [p.ref for _, p in thefts])


async def _close(case: CaseFile, outcome: str, facts: list[str], fallback: str, reason: str, evidence: list[str]) -> None:
    caller = case.state.reporters[0]
    if not caller.owner:
        facts, fallback = THIRD_PARTY_FACTS, " ".join(THIRD_PARTY_FACTS)
    purpose = Purpose("write to caller", case.run.pk, caller.message_id, case.pk)
    message = await write_to_caller(purpose, caller.language, facts, fallback)
    statement = case.statement()
    evidence = list(dict.fromkeys([*evidence, *([statement] if statement else []), *case.state.police_files]))
    unsure = f" Unsure: {'; '.join(case.unsure)}." if case.unsure else ""
    report = f"Outcome: {outcome}. {reason}{unsure}"
    await case.close(outcome, message, report, reason, evidence)
