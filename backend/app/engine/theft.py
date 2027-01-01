"""Investigates a reported theft: find the payment, follow the money, judge each account, freeze, close.

`advance` looks at everything known now and takes the next steps. It runs again whenever something
happens and once every city minute, so a restart or a lost event only means looking again.
"""

from datetime import datetime, timedelta
from itertools import combinations

from app import db
from app.city.client import CityError
from app.engine import freezing
from app.engine.casefile import HOLDING, OPEN_ACTIONS, SAME_VICTIM, CaseFile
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
from app.engine.trace import Flow, Trace, origins, outgoing_flows, theft_flow
from app.llm.gemini import Purpose
from app.llm.writing import write_to_caller

MAX_ACCOUNTS = 25  # a trail wider than this is ordinary trade, not one theft
WATCH_MINUTES = 30
UNCLEAR_PATIENCE = 15  # city minutes to watch an unclear account before leaving it alone
CLOSE_BEFORE_END = 2.5  # city minutes
LIFT_BEFORE_END = 12  # city minutes: a bank needs time to lift a freeze before the case closes
UNCLEAR_SIBLINGS = "Not clear whether other payments belong to the theft"
MAX_SIBLINGS = 10  # more payments than this in one hour are trade, and fit any amount
MAX_STEPS = 12  # accounts in a row on one trail


async def advance(case: CaseFile) -> None:
    await case.settle_unclear()
    await case.refresh_freezes()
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
    case.origins = origins([(f.ref, f.from_account, f.to_account) for f in trace.flows], trace.victims)

    verdict = not_a_theft(case, thefts, judged)
    if verdict:
        told = case.answer("HOW_IT_HAPPENED")
        # Records that look innocent can be wrong, so what was promised is waited for. A quarrel is the caller's own word.
        settled = told and (not promised(case) or _how(case) == "QUARREL")
        if settled or case.run.minutes_left() <= LIFT_BEFORE_END:
            lifting = await _lift_own_freezes(case, trace, "The report turned out not to be a theft")
            if ending or (settled and not lifting):  # a proof can still come until the end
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
    coming = promised(case)
    unclear = any(u.startswith(UNCLEAR_SIBLINGS) for u in case.unsure)
    # A quarrel that comes out after closing can't be undone. Other proof is waited for when it can change the sum.
    wait_for = "HOW_IT_HAPPENED" in coming or (unclear and bool({*coming} - {"POLICE_REPORT"}))
    if ending or not (busy or waiting or wait_for):
        await _finish(case, trace, judged)


def promised(case: CaseFile) -> list[str]:
    """What the caller said they would send later, and hasn't sent."""
    wanted = ("HOW_IT_HAPPENED", "TRANSACTION_ID", "AMOUNT_AND_TIME", "PAYMENT_PROOF", "POLICE_REPORT")
    return [info for info in wanted if (answer := case.answer(info)) and answer.status == "LATER"]


async def _respect_releases(case: CaseFile) -> None:
    """Once a freeze of this case was lifted, the case leaves that account alone.

    Only this case: money of another victim that reaches the same account is judged anew.
    """
    for held in await case.freezes():
        if held["status"] == "RELEASED" and held["account_id"] not in case.state.cleared:
            case.state.cleared.append(held["account_id"])


async def review_after_close(case: CaseFile) -> None:
    """A bank changed its rule after we closed. The city still lets a closed case confirm those freezes."""
    await case.settle_unclear()
    await case.refresh_freezes()
    flows = await db.rows("SELECT ref, from_account, to_account FROM case_flows WHERE case_pk = %s ORDER BY at", case.pk)
    victims = await db.rows("SELECT account_id FROM case_accounts WHERE case_pk = %s AND role = 'VICTIM'", case.pk)
    left_victim = {v["account_id"] for v in victims}
    case.origins = origins([(f["ref"], f["from_account"], f["to_account"]) for f in flows], left_victim)
    refs: dict[str, list[str]] = {}
    for flow in flows:
        refs.setdefault(flow["to_account"], []).append(flow["ref"])
    await freezing.keep_frozen(case, refs)


# Finding the payment ------------------------------------------------------------------------------------


async def find_thefts(case: CaseFile, leads: bool = True) -> list[tuple[str, Payment]]:
    """The stolen payments, as (victim's account, payment). Claims are checked against the records.

    Without `leads`, payments that only an unfitting police report named are left out. A report must be
    checked against those: otherwise it would prove itself when it is sent a second time.
    """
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
    if not found and leads:
        for ref in case.state.leads:  # nothing else led to a payment, so see whether the records know these
            match = await _claimed_payment(case, ref)
            if match:
                case.doubt(f"Only a police report that did not fit named {ref}. The records alone decide about it")
                found[ref] = match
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
    named = (case.state.owner_name or "").lower().split()
    real = (account.owner or "").lower().split()
    if not owner and named and real and not set(named) & set(real):
        why = "The caller names another owner than the bank does, so this may be a stranger with a transfer id"
        await case.tell_once(f"owner-{ref}", "DECISION", f"{ref} does not belong to the person the caller named", why)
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


def payments_that_fit(account: Account, amount: int | None, since: datetime) -> list[Payment]:
    """Recent payments out of this account that a report without a transfer id could mean."""
    recent = [p for p in account.payments if not p.incoming and p.at >= since and p.other != CASH]
    if amount:
        return [p for p in recent if abs(p.amount - amount) <= 0.05 * amount]
    return [p for p in recent if p.amount >= 2000 and not account.knows(p)]


async def payments_of_other_cases(run_pk: int, case_pk: int, accounts: list[str]) -> set[str]:
    """Payments out of these accounts that other cases already look into. A refused case holds on to none."""
    found = await db.rows(
        """SELECT f.ref FROM case_flows f JOIN cases c ON c.id = f.case_pk
           WHERE c.run_pk = %s AND c.id <> %s AND f.from_account = ANY(%s)
             AND c.outcome IS DISTINCT FROM 'REJECTED'""",
        run_pk,
        case_pk,
        accounts,
    )
    return {f["ref"] for f in found}


async def _search_by_amount(case: CaseFile, own_accounts: list[str]) -> tuple[str, Payment] | None:
    """The caller gave no usable id: look for one payment that fits what they said."""
    claimed = case.state.claimed_amount
    taken = await payments_of_other_cases(case.run.pk, case.pk, own_accounts)
    candidates = []
    for account_id in own_accounts:
        account = await case.run.account(account_id, max_age=3)
        if not account:
            continue
        since = case.run.now() - timedelta(hours=36)
        fitting = [p for p in payments_that_fit(account, claimed, since) if p.ref not in taken]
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
    """Thieves often empty an account in several payments. Find the ones the victim hasn't noticed.

    One counts only when it makes up exactly what is missing, or when the records tie it to the same thief.
    Everything else stays a question to the caller, and is neither counted nor frozen.
    """
    claimed, total = case.state.claimed_amount, sum(p.amount for _, p in known)
    case.unsure[:] = [u for u in case.unsure if not u.startswith(UNCLEAR_SIBLINGS)]  # the caller may have told us since
    if claimed and total >= 0.95 * claimed:
        if total > 1.05 * claimed:
            why = f"The caller spoke of {taka(claimed)}, and the payments that they named make {taka(total)}. The records count"
            await case.tell_once(f"larger-{total}", "DECISION", "The loss is larger than the caller said", why,
                                 evidence=[p.ref for _, p in known])  # fmt: skip
        return []
    refs = {p.ref for _, p in known}
    biggest = max(p.amount for _, p in known)
    first, last = min(p.at for _, p in known), max(p.at for _, p in known)
    found = []
    for victim in {v for v, _ in known}:
        account = await case.run.account(victim, max_age=3)
        for p in account.payments:
            near = first - timedelta(minutes=45) <= p.at <= last + timedelta(minutes=45)
            alike = not p.incoming and p.other != CASH and p.amount >= 0.25 * biggest and not account.knows(p)
            if p.ref not in refs and near and alike:
                found.append((victim, p))
    receivers = {p.other for _, p in known}
    extra = those_that_fit(found, claimed - total, receivers) if claimed else None
    why = "With it, the payments make exactly the amount that the caller named"
    if extra is None:
        why = "Its money went to the same hands as the reported payment"
        hands = receivers.union(*[await _passed_on_to(case, p) for _, p in known])
        extra = [(v, p) for v, p in found if p.other in receivers or await _same_hands(case, p, hands)]
        if claimed and total + sum(p.amount for _, p in extra) > claimed:
            extra = []  # more than the caller lost, so at least one of them is something else
        total += sum(p.amount for _, p in extra)
        open_ones = [p.ref for v, p in found if (v, p) not in extra]
        if open_ones and (not claimed or total < 0.95 * claimed):
            case.doubt(f"{UNCLEAR_SIBLINGS}: {', '.join(open_ones)}. They were not counted")
            missing = f"{taka(claimed - total)} is still missing" if claimed else "The caller gave no total"
            await case.tell_once("siblings", "DECISION", "Other payments could belong to this theft, so we ask",
                                 f"{missing}, and nothing proves that these are a part of it", evidence=open_ones)  # fmt: skip
            await case.ask("TRANSACTION_ID" if claimed else "AMOUNT_AND_TIME", "Only the caller can tell which were not theirs")
    for victim, p in extra:
        await case.tell_once(
            f"found-{p.ref}",
            "LOOKUP",
            f"Another payment belongs to this theft: {taka(p.amount)} to {p.other or p.other_bank}",
            f"Minutes apart from the reported one, to somebody never paid before. {why}",
            evidence=[p.ref],
            unsure="The caller did not name this payment",
            bank=bank_of(victim),
        )
    return extra


async def _passed_on_to(case: CaseFile, payment: Payment) -> set[str]:
    """The accounts that got money from this payment's receiver within an hour after it arrived."""
    account = await case.run.account(payment.other, max_age=3) if payment.other else None
    until = payment.at + timedelta(hours=1)
    sent = [p for p in (account.payments if account else []) if not p.incoming and payment.at <= p.at <= until]
    return {p.other or await case.run.receiver(p.ref) for p in sent} - {CASH, None}


async def _same_hands(case: CaseFile, payment: Payment, hands: set[str]) -> bool:
    """Whether the receiver is a suspect by its own records, and sent the money where the reported theft went too."""
    if not await _passed_on_to(case, payment) & hands:
        return False
    account = await case.run.account(payment.other, max_age=3)
    arrived = account.payment(payment.ref)
    if arrived is None:
        return False
    rule, known = await case.run.rule(account.bank), account.knows(arrived)
    return assess(account, [arrived], rule, case.run.now(), sender_known=known, phones_in_case={}).role == "SUSPECT"


def those_that_fit(found: list[tuple[str, Payment]], missing: int, receivers: set[str]) -> list[tuple[str, Payment]] | None:
    """The payments that make up exactly the missing amount, first among those to somebody who got stolen money.

    None when none do, or more than one choice does. An amount that is only near is no proof: people round.
    """
    for pool in ([f for f in found if f[1].other in receivers], found):
        if len(pool) > MAX_SIBLINGS:
            return None
        choices = [c for n in range(1, len(pool) + 1) for c in combinations(pool, n) if sum(p.amount for _, p in c) == missing]
        if choices:
            return list(choices[0]) if len(choices) == 1 else None
    return None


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
    victims = {victim for victim, _ in thefts}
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
            if target in victims:
                continue
            account = await _account_on_trail(case, accounts, target)
            # An honest shop's payments are its own trade, so the trail ends there.
            if account and not all(_is_shop(account, flow, case.run.now()) for flow in arrived):
                for flow in outgoing_flows(account, arrived, frozen.get(target, 0)):
                    if flow.ref not in start:
                        found[flow.ref] = await _with_receiver(case, flow)
        if found == flows:
            break
        flows = found
    trace = Trace(thefts=set(start), victims=victims)
    for flow in sorted(flows.values(), key=lambda f: f.at):
        trace.receive(flow)
    return trace, accounts


async def _with_receiver(case: CaseFile, flow: Flow) -> Flow:
    if flow.to_account.endswith("?"):
        flow.to_account = await case.run.receiver(flow.ref) or flow.to_account
    return flow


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
    first_hop = trace.thefts
    how = _how(case)
    own = {a for r in case.state.reporters if r.owner for a in r.accounts}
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
        if account_id in own:
            judged.signals.append(Signal("OWN_ACCOUNT", -10, "The account belongs to the victim"))
        spread = {f.to_account for f in trace.flows if f.from_account in {p.other for p in arrivals}
                  and f.ref not in first_hop and f.to_account != CASH}  # fmt: skip
        signs = set(judged.names())
        if len(spread) >= 3 and "FIRST_CONTACT" in signs and not signs & {"STEADY_BUSINESS", "WORKING_AGENT"}:
            judged.signals.append(Signal("SPLIT_UP", 2, f"The stolen money was split over {len(spread)} accounts"))
        direct = any(p.ref in first_hop for p in arrivals)
        if direct and how in ("UNAUTHORISED", "TRICKED") and case.answer("HOW_IT_HAPPENED"):
            judged.signals.append(
                Signal("STATEMENT", 1, "The caller's statement describes a theft. It is a claim, so it counts little")
            )
        if direct and any(p.memo for p in arrivals):
            judged.signals.append(Signal("PURPOSE_IN_MEMO", -1, "The payment has a memo, as an ordinary purchase would"))
        correction = await _correction_for(case, account, judged)
        before = judged.score, judged.role
        if correction:
            weight = 5 if correction["account_id"] == account_id else 1  # one customer's story is no rule for all
            points = -weight if correction["should_be"] == "INNOCENT" else weight
            judged.signals.append(Signal(
                "OFFICER_CORRECTION", points,
                f"An officer corrected a similar decision (correction {correction['id']}): {correction['reason']}",
            ))  # fmt: skip
            await _tell_correction(case, account, correction, before, judged)
        result[account_id] = judged
        await _tell_judgement(case, account, judged)
    return result


def _how(case: CaseFile) -> str:
    answer = case.answer("HOW_IT_HAPPENED")
    told = (answer.reading or {}).get("how") if answer else None
    return told if told and told != "UNKNOWN" else case.caller.how


async def _other_cases(case: CaseFile, account_id: str) -> int:
    """How many other victims' money reached this account. Two cases of one victim count once."""
    found = await db.row(
        f"""SELECT count(DISTINCT coalesce(
                (SELECT r->>'customer_id' FROM jsonb_array_elements(c.state->'reporters') r WHERE (r->>'owner')::boolean LIMIT 1),
                (SELECT min(v.account_id) FROM case_accounts v WHERE v.case_pk = c.id AND v.role = 'VICTIM'), c.case_id)) AS n
           FROM case_accounts a JOIN cases c ON c.id = a.case_pk JOIN cases me ON me.id = %s
           WHERE a.account_id = %s AND a.role = 'SUSPECT' AND c.run_pk = me.run_pk AND c.id <> me.id AND NOT {SAME_VICTIM}""",
        case.pk,
        account_id,
    )
    return found["n"]


async def _correction_for(case: CaseFile, account: Account, judged: Assessment) -> dict | None:
    """An officer's correction about an account of the same type that showed the same signs.

    One about this very account comes first, and then the newest. It is for later cases: the case in which
    the officer wrote it keeps the decision that the officer saw.
    """
    ignore = {"REPORTED", "OTHER_VICTIMS", "STATEMENT", "OFFICER_CORRECTION"}
    signs = set(judged.names()) - ignore
    for correction in await db.rows(
        """SELECT k.*, c.case_id, r.run_id FROM corrections k JOIN cases c ON c.id = k.case_pk JOIN runs r ON r.id = c.run_pk
           WHERE k.bank = %s AND k.account_type = %s AND k.case_pk <> %s ORDER BY k.account_id = %s DESC, k.at DESC""",
        account.bank,
        account.type,
        case.pk,
        account.id,
    ):
        then = set(correction["signals"]) - ignore
        if then and len(signs & then) / len(signs | then) >= 0.7:
            return correction
    return None


async def _tell_correction(case: CaseFile, account: Account, correction: dict, before: tuple[int, str], judged: Assessment) -> None:
    """Say once that an officer's correction was used, where it came from, and what it changed."""
    changed = "the decision stays the same" if before[1] == judged.role else f"{before[1].lower()} became {judged.role.lower()}"
    await case.tell_once(
        f"correction-{correction['id']}-{correction['at']}-{account.id}",
        "DECISION",
        f"Used an officer's correction for {account.id}",
        f"Correction {correction['id']} from {correction['case_id']} in {correction['run_id']}: {correction['reason']}. "
        f"Score {before[0]} became {judged.score}, and {changed}",
        evidence=[account.id],
        bank=account.bank,
    )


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
    """Replace the stored trail. What no longer belongs to it, such as cash that was frozen in time, goes.

    All in one piece: whoever reads meanwhile sees the whole old trail or the whole new one.
    """
    async with db.transaction() as connection:
        await _replace_trail(connection, case, trace, accounts, judged)


async def _replace_trail(
    connection, case: CaseFile, trace: Trace, accounts: dict[str, Account], judged: dict[str, Assessment]
) -> None:
    await _run(connection, "DELETE FROM case_flows WHERE case_pk = %s AND ref <> ALL(%s)", case.pk, [f.ref for f in trace.flows])
    on_trail = [*trace.holdings, *(f.from_account for f in trace.flows)]
    await _run(connection, "DELETE FROM case_accounts WHERE case_pk = %s AND account_id <> ALL(%s)", case.pk, on_trail)
    for victim in {f.from_account for f in trace.flows} - set(trace.holdings):
        await _run(
            connection,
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
        await _run(
            connection,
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
        await _run(connection, 
            """INSERT INTO case_flows (case_pk, ref, from_account, to_account, from_bank, to_bank, amount, stolen, at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (case_pk, ref) DO UPDATE SET stolen = EXCLUDED.stolen""",
            case.pk, f.ref, f.from_account, f.to_account, bank_of(f.from_account), f.to_bank, f.amount, f.stolen, f.at,
        )  # fmt: skip


async def _run(connection, query: str, *values) -> None:
    await connection.execute(query, values)


def not_a_theft(case: CaseFile, thefts: list, judged: dict[str, Assessment]) -> str | None:
    """Why the report should be refused, or None."""
    if _how(case) == "QUARREL":
        return "The caller describes a quarrel over a purchase or a loan. That is not theft"
    own = {a for r in case.state.reporters if r.owner for a in r.accounts}
    direct = [judged[p.other] for _, p in thefts if p.other in judged and p.other not in own]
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
    case.doubt(f"{account.id} received part of the money, but the signs were too weak for a freeze")
    return False


async def _ask_for_police_report(case: CaseFile, trace: Trace, judged: dict[str, Assessment]) -> None:
    """Ask early: a report takes the caller longest to get."""
    for account_id, holding in trace.holdings.items():
        if account_id not in judged or judged[account_id].role != "SUSPECT" or not holding.left:
            continue
        bank = bank_of(account_id)
        rule = await case.run.rule(bank)
        terms = [t for t in (rule.permanent, rule.temporary) if t]
        limits = [x for t in terms for x in (t.police_report_above, t.confirm_police_report_above) if x is not None]
        always = any("POLICE_REPORT" in (*t.proofs, *t.confirm_proofs) for t in terms)
        if always or any(holding.left > x for x in limits) or bank in case.state.need_police:
            await case.ask("POLICE_REPORT", f"{bank} needs one to keep {taka(holding.left)} frozen for good")


async def _lift_own_freezes(case: CaseFile, trace: Trace, why: str) -> bool:
    """Give back money that we froze by mistake. True until every bank has confirmed it."""
    kinds = ("REQUEST_FREEZE", "CONFIRM_FREEZE", "RELEASE_FREEZE")
    waiting = any(a["status"] in OPEN_ACTIONS for a in await case.actions(*kinds))
    for held in await case.freezes():
        if held["status"] not in HOLDING:
            continue
        tries = [a for a in await case.actions("RELEASE_FREEZE") if a["request"]["freeze_id"] == held["freeze_id"]]
        if any(a["status"] in OPEN_ACTIONS for a in tries):
            continue
        if tries and (tries[-1]["result"] or {}).get("status") == "ACCEPTED":
            waiting = True  # accepted, but the bank's records don't show it yet
            continue
        if len(tries) >= freezing.MAX_ATTEMPTS:
            case.doubt(f"The freeze {held['freeze_id']} on {held['account_id']} is still in place: the bank did not lift it")
            continue
        holding = trace.holdings.get(held["account_id"])
        evidence = [held["account_id"], *(holding.refs if holding else []), *([case.statement()] if case.statement() else [])]
        request = {"type": "RELEASE_FREEZE", "freeze_id": held["freeze_id"], "reason": why, "evidence": evidence}
        await case.act(request, f"Lift our freeze on {held['account_id']}", why)
        waiting = True
    return waiting


# Closing ------------------------------------------------------------------------------------------------

THIRD_PARTY_FACTS = [
    "We received the report and are looking into it.",
    "Because the account belongs to somebody else, we can't share any details about it.",
    "The account's owner should write to us from their own bank app, or call their bank, as soon as possible.",
]


async def _finish(case: CaseFile, trace: Trace, judged: dict[str, Assessment]) -> None:
    """Close a theft case. Every Taka is accounted for: returned, frozen, left alone because we were unsure, or taken out."""
    await case.refresh_freezes()
    held = [f for f in await case.freezes() if f["status"] in HOLDING]
    safe = [f for f in held if f["kind"] == "PERMANENT" and f["status"] == "ACTIVE"]
    for f in held:
        if f not in safe:
            case.doubt(f"The freeze on {f['account_id']} was never made permanent, so it will end by itself")
    total = trace.total
    returned = min(trace.returned, total)
    frozen = min(sum(f["amount"] for f in safe), total - returned)
    missing = total - returned - frozen
    saved = returned + frozen
    outcome = "RECOVERED" if missing < freezing.NOT_WORTH_FREEZING else "PARTIAL" if saved else "LOST"
    facts = [f"{taka(total)} left the account because of a theft or a fraud."]
    if returned:
        facts.append(f"{taka(returned)} of it has come back to the account.")
    if frozen:
        facts.append(f"{taka(frozen)} of it is now frozen, so nobody can take it out.")
        facts.append("The banks handle the return of frozen money. We can't promise when.")
    unsure = min(missing, _left_alone(case, trace, judged))
    if unsure:
        facts.append(f"We followed {taka(unsure)} of it further, but we weren't sure enough to freeze it. We are sorry about this.")
    if missing > unsure:
        facts.append(f"{taka(missing - unsure)} was taken out or could not be frozen in time. We are sorry about this.")
    facts.append("They should change their PIN and password, and never share a code with a caller.")
    if not police_or_later(case):
        facts.append("They should file a police report (GD) if they haven't yet.")
    fallback = " ".join(facts).replace("They should", "Please")
    where = "; ".join(f"{taka(f['amount'])} in {f['account_id']} ({f['freeze_id']}, basis {f['basis']})" for f in safe)
    reason = (
        f"{taka(total)} was traced through {len(trace.holdings)} account(s). "
        f"Frozen for good: {where or 'nothing'}. Returned to the victim: {taka(returned)}. "
        f"Taken out as cash: {taka(trace.cashed)}. Neither frozen nor returned in all: {taka(missing)}."
    )
    if unsure:
        reason += f" Of this, {taka(unsure)} was left alone because the signs were too weak for a freeze."
    evidence = [*(f.ref for f in trace.flows if f.to_account != CASH), *(f["account_id"] for f in safe)]
    await _close(case, outcome, facts, fallback, reason, evidence)


def _left_alone(case: CaseFile, trace: Trace, judged: dict[str, Assessment]) -> int:
    """Stolen money that is still in accounts which we chose not to freeze."""
    return sum(
        h.left for a, h in trace.holdings.items() if a in judged and (judged[a].role != "SUSPECT" or a in case.state.cleared)
    )


def police_or_later(case: CaseFile) -> bool:
    answer = case.answer("POLICE_REPORT")
    return bool(case.state.police_files) or bool(answer and answer.status != "NONE")


async def _reject(case: CaseFile, why: str, thefts: list[tuple[str, Payment]]) -> None:
    amount = sum(p.amount for _, p in thefts)
    await case.refresh_freezes()
    still_held = [f for f in await case.freezes() if f["status"] in HOLDING]
    for held in still_held:
        case.doubt(f"The freeze {held['freeze_id']} on {held['account_id']} was still in place at the end")
    facts = [
        f"We checked the payment of {taka(amount)}.",
        "Our records do not show a theft"
        + (", but a bank has not yet lifted a freeze that we had asked for." if still_held else ", so no money is frozen for it."),
        "If it is about goods or a service, they should contact the shop or person they paid.",
        "If they have new information, such as a message from a scammer, they can send it and we will look again.",
    ]
    fallback = " ".join(facts).replace("they", "you")
    await _close(case, "REJECTED", facts, fallback, why, [p.ref for _, p in thefts])


async def _close(case: CaseFile, outcome: str, facts: list[str], fallback: str, reason: str, evidence: list[str]) -> None:
    if case.closing:  # sent before, and the answer got lost: the same words must go again, and to nobody twice
        await case.close_again()
        return
    for info in promised(case):
        case.doubt(f"The caller promised this, and it had not come when the case closed: {info.replace('_', ' ').lower()}")
    first, caller, reply_to = case.state.reporters[0], case.caller, None
    neutral = " ".join(THIRD_PARTY_FACTS)
    if not caller.owner:
        facts, fallback = THIRD_PARTY_FACTS, neutral
    purpose = Purpose("write to caller", case.run.pk, caller.message_id, case.pk)
    message = await write_to_caller(purpose, caller.language, facts, fallback)
    if caller is not first:
        # A relative opened the case and the owner wrote later. Only the owner may hear how it ended.
        reply_to = [caller.message_id, message]
        message = await write_to_caller(purpose, first.language, THIRD_PARTY_FACTS, neutral)
    statement = case.statement()
    evidence = list(dict.fromkeys([*evidence, *([statement] if statement else []), *case.state.police_files]))
    unsure = f" Unsure: {'; '.join(case.unsure)}." if case.unsure else ""
    report = f"Outcome: {outcome}. {reason}{unsure}"
    await case.close(outcome, message, report, reason, evidence, reply_to)
