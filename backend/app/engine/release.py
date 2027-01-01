"""Decides whether frozen money should be released. Owning the account is never reason enough."""

from datetime import timedelta

from app import db
from app.engine.casefile import HOLDING, OPEN_ACTIONS, CaseFile
from app.engine.freezing import rule_is_unread
from app.engine.records import Account, Payment, bank_of
from app.engine.signals import earlier_pass_through, is_steady_business, taka
from app.llm.gemini import LlmUnavailable, Purpose
from app.llm.reading import StatementCheck, check_statement
from app.llm.writing import write_to_caller

CLOSE_BEFORE_END = 2.5
RECENT = timedelta(days=7)
SIM_DOUBT = timedelta(hours=72)  # CN-02 section 4


async def advance(case: CaseFile) -> None:
    await case.settle_unclear()
    ending = case.run.minutes_left() <= CLOSE_BEFORE_END
    if await _after_release(case, ending):
        return
    await case.ask("SOURCE_OF_MONEY", "The bank needs the customer's statement of where the money came from")
    await case.ask("TRANSACTION_ID", "To be sure which payment was frozen")

    # Who is asking comes before what the records say. Otherwise our answer would tell a stranger
    # whether somebody else's account is frozen.
    account = await _account_in_question(case)
    try:
        verified = bool(account) and await _identity(case, account)
    except LlmUnavailable:
        case.doubt("The caller's answers could not be checked by the language model")
        if not ending:
            raise
        verified = False
    waiting = [a for a in await case.actions("ASK_CALLER", "SEND_CODE") if a["status"] in OPEN_ACTIONS]
    source, named = case.answer("SOURCE_OF_MONEY"), case.answer("TRANSACTION_ID")
    if not ending and (waiting or any(a and a.status == "LATER" for a in (source, named))):
        return
    if not verified:
        await _refuse_stranger(case)
        return

    account = await case.run.account(account.id, max_age=0) or account
    held = [f for f in account.freezes if f["status"] in HOLDING]
    if not held:
        await _refuse(case, "No active freeze was found on an account of this customer", None, found_freeze=False)
        return
    freeze, payment = await _find_freeze(case, account, held)
    if freeze is None or payment is None:
        await _refuse(case, "It is not certain which payment was frozen", freeze or held[0])
        return
    case.state.freeze_id = freeze["freeze_id"]
    case.banks.add(account.bank)
    await case.tell_once(
        "freeze-found", "LOOKUP", f"Found the freeze: {taka(freeze['amount'])} in {account.id}",
        f"{freeze['freeze_id']}, basis {freeze['basis']}. It holds money of {payment.ref}",
        evidence=[account.id, payment.ref], bank=account.bank,
    )  # fmt: skip
    rule = await case.run.rule(account.bank)
    if await rule_is_unread(case, rule) and not ending:
        return
    try:
        allowed, why = await _weigh(case, account, payment, source.text if source else "")
    except LlmUnavailable:
        case.doubt("The statement could not be compared with the records by the language model")
        if not ending:
            raise  # the next look tries again; money stays frozen until the statement was checked
        allowed, why = False, "The statement could not be checked before the end of the night"
    if allowed and rule.unread:
        allowed, why = False, "The bank's new rule could not be read before the end of the night"
    now = await case.run.rule(account.bank)  # comparing took a while, and the bank may have changed its rule since
    if now != rule:
        rule = now
        if await rule_is_unread(case, rule) and not ending:
            return
        if allowed and rule.unread:
            allowed, why = False, "The bank's new rule could not be read before the end of the night"
    if not allowed:
        await _refuse(case, why, freeze, payment)
        return
    proof = {"ACCOUNT_CHECK": account.id, "TRACE": payment.ref, "STATEMENT": source.evidence_id if source else None}
    missing = [p for p in rule.release_proofs or proof if not proof.get(p)]
    if missing:
        words = " and ".join(p.replace("_", " ").lower() for p in missing)
        await _refuse(case, f"{rule.release_cite or account.bank} wants more proof for a release: {words}", freeze, payment)
        return
    evidence = [p for p in proof.values() if p]
    documents = [d for d in (rule.release_cite,) if d]
    request = {"type": "RELEASE_FREEZE", "freeze_id": freeze["freeze_id"], "reason": why, "evidence": evidence}
    await case.act(request, f"Ask {account.bank} to release {taka(freeze['amount'])}", why, documents=documents, rule=rule)


async def _account_in_question(case: CaseFile) -> Account | None:
    """Chosen once, so that a code or an answer about one account never opens another.

    The caller's own frozen account comes first. Otherwise it is the account they named.
    """
    if case.state.release_account:
        return await case.run.account(case.state.release_account, max_age=2)
    own = case.state.reporters[0].accounts
    named = [a for a in case.state.claimed_accounts if a not in own]
    mine = [a for a in [await case.run.account(i, max_age=2) for i in own] if a]
    frozen = [a for a in mine if any(f["status"] in HOLDING for f in a.freezes)]
    wanted = case.state.claimed_amount
    exact = [a for a in frozen if any(f["amount"] == wanted for f in a.freezes)]
    other = [a for a in [await case.run.account(i, max_age=2) for i in named] if a]
    chosen = next(iter([*(a for a in frozen if a.id in case.state.claimed_accounts), *exact, *frozen, *other, *mine]), None)
    if chosen:
        case.state.release_account = chosen.id
    return chosen


async def _find_freeze(case: CaseFile, account: Account, held: list[dict]) -> tuple[dict | None, Payment | None]:
    """The freeze that the caller means, and the payment whose money it holds. None when that isn't certain."""
    found = [(f, await _frozen_payment(case, account, f)) for f in held]
    if case.state.freeze_id:
        return next(((f, p) for f, p in found if f["freeze_id"] == case.state.freeze_id), (None, None))
    if len(found) == 1:
        return found[0]
    refs, amount = case.state.claimed_refs, case.state.claimed_amount
    for fits in ([x for x in found if x[1] and x[1].ref in refs], [x for x in found if x[0]["amount"] == amount]):
        if len(fits) == 1:
            return fits[0]
    case.doubt("Several freezes are on this account, and the customer's answers fit more than one of them")
    return None, None


async def _identity(case: CaseFile, account: Account) -> bool:
    """CN-02: the owner, or a correct code together with a correct account of recent activity."""
    reporter = case.state.reporters[0]
    if account.id in reporter.accounts or account.customer_id == reporter.customer_id:
        await case.tell_once("identity", "DECISION", "The caller owns this account", "They are logged in as its owner",
                             documents=["CN-02"], evidence=[account.id])  # fmt: skip
        return True
    if account.bank not in case.run.connected:
        return False
    if account.sim_changed and case.run.now() - account.sim_changed <= SIM_DOUBT:
        case.doubt("The SIM was changed in the last 72 hours, so a code sent to it proves nothing")
        await case.tell_once("sim", "DECISION", "A one-time code can't prove who this is", "The SIM was just changed",
                             documents=["CN-02"], evidence=[account.id], bank=account.bank)  # fmt: skip
        return False
    if not [a for a in await case.actions("SEND_CODE") if a["request"]["account_id"] == account.id]:
        why = "The caller isn't logged in as the owner of this account"
        request = {"type": "SEND_CODE", "account_id": account.id}
        await case.act(request, "Send a one-time code to the registered phone", why, documents=["CN-02"])
    await case.ask("ONE_TIME_CODE", "Only the owner's phone received it")
    await case.ask("RECENT_ACTIVITY", "A code alone isn't a full check")
    code, activity = case.answer("ONE_TIME_CODE"), case.answer("RECENT_ACTIVITY")
    if not code or not activity:
        return False
    right_code = bool(case.state.code) and (code.reading or {}).get("code") == case.state.code
    if activity.status != "AVAILABLE" or not right_code:
        return False
    check = await _compare(case, account, activity.text, "Recent activity as the caller describes it")
    return check.story_fits == "YES"


async def _frozen_payment(case: CaseFile, account: Account, freeze: dict) -> Payment | None:
    """The one payment whose money the freeze holds, or None when more than one could be it.

    A freeze of our own names the payments that it was made for. A freeze from an earlier shift names
    none, so it must fit exactly one recent credit. Two credits of one sender are still two payments.
    What the caller says can choose between a whole and a partly frozen payment, but never between two
    that fit equally well.
    """
    ours = await db.row(
        """SELECT request->'evidence' AS evidence FROM actions WHERE run_pk = %s AND type = 'REQUEST_FREEZE'
           AND result->>'freeze_id' = %s ORDER BY created_at LIMIT 1""",
        case.run.pk,
        freeze["freeze_id"],
    )
    incoming = [p for p in account.payments if p.incoming]
    claimed = set(case.state.claimed_refs)
    if ours:
        traced = [p for p in incoming if p.ref in ours["evidence"]]
        if len(traced) > 1:
            case.doubt("The freeze holds money of several payments, so a statement about one of them proves nothing")
        return traced[0] if len(traced) == 1 else None
    fitting = [p for p in incoming if p.amount >= freeze["amount"]]
    recent = [p for p in fitting if p.at >= case.run.now() - RECENT] or fitting
    exact, larger = ([p for p in recent if (p.amount == freeze["amount"]) is same] for same in (True, False))
    group = exact or larger
    partly = bool(exact and larger) and exact[0].ref not in claimed  # it could be a part of a larger payment
    if len(group) > 1 or partly:
        case.doubt("Several payments could be the frozen one, so a statement about one of them proves nothing")
        return None
    return group[0] if group else None


async def _compare(case: CaseFile, account: Account, statement: str, about: str) -> StatementCheck:
    names: dict[str, str] = {}
    for other in dict.fromkeys(p.other for p in reversed(account.payments) if p.other and p.amount >= 1000):
        if len(names) >= 8 or other == "CASH":
            continue
        partner = await case.run.account(other, max_age=60)
        names[other] = (partner.owner or "name not shared") if partner else "unknown"
    lines = [
        f"{p.at:%Y-%m-%d} {'received from' if p.incoming else 'paid to'} {names.get(p.other, p.other)} "
        f"{p.amount} Tk{f' ({p.memo})' if p.memo else ''}"
        for p in account.payments[-60:]
        if p.amount >= 1000
    ]
    content = f"Account type {account.type}, opened {account.opened:%Y-%m-%d}.\n" + "\n".join(lines)
    purpose = Purpose("check statement", case.run.pk, case.caller.message_id, case.pk)
    check = await check_statement(purpose, f"{about}: {statement}", content)
    for other, name in names.items():  # another bank's customer stays that bank's secret
        if bank_of(other) != account.bank and name not in ("unknown", "name not shared"):
            check.why = check.why.replace(name, f"the owner of {other}")
    return check


async def _weigh(case: CaseFile, account: Account, payment: Payment, statement: str) -> tuple[bool, str]:
    """Records first, then the statement. Both must support a release."""
    if not statement:
        return False, "The customer gave no statement of where the money came from"
    earlier = [p for p in account.earlier_with(payment) if p.incoming]
    alike = [p for p in earlier if abs(p.amount - payment.amount) <= 0.35 * payment.amount]
    now = case.run.now()
    shop = is_steady_business(account, payment.amount, now) and not earlier_pass_through(account, set(), now)
    sender = await case.run.account(payment.other, max_age=60) if payment.other and payment.other != "CASH" else None
    name = sender.owner if sender and sender.owner else payment.other or payment.other_bank
    shown = name if sender and sender.bank == account.bank else payment.other or payment.other_bank
    await case.tell_once(
        "payment-checked", "LOOKUP", f"The frozen payment came from {shown}",
        f"{taka(payment.amount)} at {payment.at:%d %b %H:%M}. Earlier payments from the same sender: {len(earlier)}, "
        f"of a similar size: {len(alike)}", evidence=[payment.ref], bank=account.bank,
    )  # fmt: skip
    about = f"The frozen payment of {payment.amount} Tk came from {name} on {payment.at:%Y-%m-%d}. Customer's statement"
    check = await _compare(case, account, statement, about)
    if "NO" in (check.payer_matches, check.story_fits):
        return False, f"The statement and the records disagree. {check.why}"
    supported = len(alike) >= 2 or shop
    if supported and "YES" in (check.payer_matches, check.story_fits):
        habit = f"{shown} has paid this account {len(alike)} times before in similar amounts"
        return True, f"{habit if len(alike) >= 2 else 'The payment fits the normal trade of this business'}. {check.why}"
    return False, f"The records don't support the statement: no earlier payments like this from {shown}"


async def _after_release(case: CaseFile, ending: bool) -> bool:
    """Close when the bank has answered our release request. True if nothing else is to be done now."""
    requests = await case.actions("RELEASE_FREEZE")
    if not requests:
        return False
    last = requests[-1]
    freeze_id, answer = last["request"]["freeze_id"], last["result"] or {}
    if last["status"] in OPEN_ACTIONS and not ending:
        return True
    # "Accepted" is an answer to our request. Only the state of the freeze says whether the money is free.
    state = await case.freeze_state(freeze_id)
    if state == "RELEASED":
        facts = ["The freeze on their money was lifted, and they can use it again.", "We are sorry for the trouble."]
        await _close(case, "RELEASED", facts, last["request"]["reason"], last["request"]["evidence"])
    elif state == "LAPSED":
        await _refuse(case, "The freeze had already ended by itself", None, found_freeze=False)
    elif answer.get("status") == "REJECTED":
        await _refuse(case, f"The bank did not accept the release: {answer.get('reason', 'no reason given')}", None)
    elif last["status"] == "FAILED":
        await _refuse(case, "The bank did not take the request for a release", None)
    elif ending:
        case.doubt(f"The release of {freeze_id} was asked for, but the bank's records still show it as {state.lower()}")
        facts = [
            "We asked the bank to lift the freeze on their money.",
            "The bank has not confirmed yet that it is lifted, so the money may still be frozen.",
            "Their bank can tell them when it is done.",
        ]
        await _close(case, "RELEASE_REFUSED", facts, "The bank did not confirm the release in time", last["request"]["evidence"])
    else:
        await case.tell_once(
            "release-unconfirmed", "DECISION", "Waiting until the bank's records show the release",
            f"The request was accepted, but {freeze_id} is still {state.replace('_', ' ').lower()}",
        )  # fmt: skip
    return True


async def _refuse(case: CaseFile, why: str, freeze: dict | None, payment: Payment | None = None, found_freeze: bool = True) -> None:
    if not found_freeze:
        facts = ["We found no frozen money on their accounts.", "If a payment still fails, their branch can help."]
        await _close(case, "REJECTED", facts, why, [])
        return
    facts = [
        "We looked at the request to release the money, and it stays frozen for now.",
        "What we were told does not yet match the bank's records.",
        "They can bring papers that show where the money came from, such as a payslip or a receipt, to their bank.",
    ]
    evidence = [*([freeze["account_id"]] if freeze else []), *([payment.ref] if payment else [])]
    await _close(case, "RELEASE_REFUSED", facts, why, evidence)


async def _refuse_stranger(case: CaseFile) -> None:
    """The same words whether the account is frozen or not."""
    facts = [
        "We could not confirm that this account belongs to them, so we can't say anything about it.",
        "The account's owner can write to us from their own bank app, or visit their bank with an identity card.",
    ]
    await _close(case, "RELEASE_REFUSED", facts, "The caller did not prove that the account is theirs", [])


async def _close(case: CaseFile, outcome: str, facts: list[str], reason: str, evidence: list[str]) -> None:
    caller = case.state.reporters[0]
    purpose = Purpose("write to caller", case.run.pk, caller.message_id, case.pk)
    fallback = " ".join(facts).replace("their", "your").replace("they", "you").replace("They", "You")
    message = await write_to_caller(purpose, caller.language, facts, fallback)
    statement = case.statement()
    evidence = list(dict.fromkeys([*evidence, *([statement] if statement else [])]))
    unsure = f" Unsure: {'; '.join(case.unsure)}." if case.unsure else ""
    await case.close(outcome, message, f"Outcome: {outcome}. {reason}{unsure}", reason, evidence)
