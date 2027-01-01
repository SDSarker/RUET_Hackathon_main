"""Decides whether frozen money should be released. Owning the account is never reason enough."""

from datetime import timedelta

from app import db
from app.engine.casefile import HOLDING, OPEN_ACTIONS, CaseFile
from app.engine.records import Account, Payment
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
    found = await _find_freeze(case)
    if not found:
        await _refuse(case, "No active freeze was found on an account of this customer", None, found_freeze=False)
        return
    account, freeze = found
    case.banks.add(account.bank)
    await case.tell_once(
        "freeze-found", "LOOKUP", f"Found the freeze: {taka(freeze['amount'])} in {account.id}",
        f"{freeze['freeze_id']}, basis {freeze['basis']}", evidence=[account.id], bank=account.bank,
    )  # fmt: skip

    await case.ask("SOURCE_OF_MONEY", "The bank needs the customer's statement of where the money came from")
    await case.ask("TRANSACTION_ID", "To be sure which payment was frozen")
    try:
        verified = await _identity(case, account)
    except LlmUnavailable:
        case.doubt("The caller's answers could not be checked by the language model")
        if not ending:
            raise
        verified = False
    waiting = [a for a in await case.actions("ASK_CALLER", "SEND_CODE") if a["status"] in OPEN_ACTIONS]
    if waiting and not ending:
        return
    if not verified:
        await _refuse(case, "The caller did not prove that the account is theirs", None)
        return
    source = case.answer("SOURCE_OF_MONEY")
    if source and source.status == "LATER" and not ending:
        return
    payment = _frozen_payment(case, account, freeze)
    if payment is None:
        await _refuse(case, "No incoming payment matches the frozen amount", freeze)
        return
    try:
        allowed, why = await _weigh(case, account, payment, source.text if source else "")
    except LlmUnavailable:
        case.doubt("The statement could not be compared with the records by the language model")
        if not ending:
            raise  # the next look tries again; money stays frozen until the statement was checked
        allowed, why = False, "The statement could not be checked before the end of the night"
    if not allowed:
        await _refuse(case, why, freeze, payment)
        return
    rule = await case.run.rule(account.bank)
    proof = {"ACCOUNT_CHECK": account.id, "TRACE": payment.ref, "STATEMENT": source.evidence_id if source else None}
    missing = [p for p in rule.release_proofs or proof if not proof.get(p)]
    if missing:
        words = " and ".join(p.replace("_", " ").lower() for p in missing)
        await _refuse(case, f"{rule.release_cite or account.bank} wants more proof for a release: {words}", freeze, payment)
        return
    evidence = [p for p in proof.values() if p]
    documents = [d for d in (rule.release_cite,) if d]
    request = {"type": "RELEASE_FREEZE", "freeze_id": freeze["freeze_id"], "reason": why, "evidence": evidence}
    await case.act(request, f"Ask {account.bank} to release {taka(freeze['amount'])}", why, documents=documents)


async def _find_freeze(case: CaseFile) -> tuple[Account, dict] | None:
    reporter = case.state.reporters[0]
    candidates = []
    for account_id in dict.fromkeys([*case.state.claimed_accounts, *reporter.accounts]):
        account = await case.run.account(account_id, max_age=2)
        if account:
            candidates += [(account, f) for f in account.freezes if f["status"] in HOLDING]
    if not candidates:
        return None
    wanted = case.state.claimed_amount or 0
    return min(candidates, key=lambda c: abs(c[1]["amount"] - wanted))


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
    if not await case.actions("SEND_CODE"):
        why = "The caller isn't logged in as the owner of this account"
        request = {"type": "SEND_CODE", "account_id": account.id}
        await case.act(request, "Send a one-time code to the registered phone", why, documents=["CN-02"])
    await case.ask("ONE_TIME_CODE", "Only the owner's phone received it")
    await case.ask("RECENT_ACTIVITY", "A code alone isn't a full check")
    code, activity = case.answer("ONE_TIME_CODE"), case.answer("RECENT_ACTIVITY")
    if not code or not activity:
        return False
    right_code = bool(case.state.code) and (code.reading or {}).get("code") == case.state.code
    check = await _compare(case, account, activity.text, "Recent activity as the caller describes it")
    return right_code and check.story_fits == "YES"


def _frozen_payment(case: CaseFile, account: Account, freeze: dict) -> Payment | None:
    """The one payment that the freeze holds. A statement about any other payment proves nothing."""
    claimed = set(case.state.claimed_refs)
    incoming = [p for p in account.payments if p.incoming]
    exact = [p for p in incoming if p.amount == freeze["amount"]]
    larger = [p for p in incoming if p.amount > freeze["amount"]]  # only a part of it was frozen
    for fitting in (exact, larger):
        named = [p for p in fitting if p.ref in claimed]
        if named:
            return named[-1]  # the newest
        recent = [p for p in fitting if p.at >= case.run.now() - RECENT] or fitting
        if len({p.other for p in recent}) == 1:
            return recent[-1]
        if recent:
            case.doubt("Several payments from different senders fit the frozen amount, and the customer named none of them")
            return None
    return None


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
    return await check_statement(purpose, f"{about}: {statement}", content)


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
    await case.tell_once(
        "payment-checked", "LOOKUP", f"The frozen payment came from {name}",
        f"{taka(payment.amount)} at {payment.at:%d %b %H:%M}. Earlier payments from the same sender: {len(earlier)}, "
        f"of a similar size: {len(alike)}", evidence=[payment.ref], bank=account.bank,
    )  # fmt: skip
    about = f"The frozen payment of {payment.amount} Tk came from {name} on {payment.at:%Y-%m-%d}. Customer's statement"
    check = await _compare(case, account, statement, about)
    if "NO" in (check.payer_matches, check.story_fits):
        return False, f"The statement and the records disagree. {check.why}"
    supported = len(alike) >= 2 or shop
    if supported and "YES" in (check.payer_matches, check.story_fits):
        habit = f"{name} has paid this account {len(alike)} times before in similar amounts"
        return True, f"{habit if len(alike) >= 2 else 'The payment fits the normal trade of this business'}. {check.why}"
    return False, f"The records don't support the statement: no earlier payments like this from {name}"


async def _after_release(case: CaseFile, ending: bool) -> bool:
    """Close when the bank has answered our release request. True if nothing else is to be done now."""
    requests = await case.actions("RELEASE_FREEZE")
    if not requests:
        return False
    last = requests[-1]
    if last["status"] in OPEN_ACTIONS and not ending:
        return True
    if (last["result"] or {}).get("status") != "ACCEPTED":
        reason = (last["result"] or {}).get("reason", "no answer")
        await _refuse(case, f"The bank did not accept the release: {reason}", None)
        return True
    await _clear_in_theft_case(last["request"]["freeze_id"], case)
    facts = ["The freeze on their money was lifted, and they can use it again.", "We are sorry for the trouble."]
    await _close(case, "RELEASED", facts, last["request"]["reason"], last["request"]["evidence"])
    return True


async def _clear_in_theft_case(freeze_id: str, case: CaseFile) -> None:
    """If this service made the freeze, the theft case must not freeze the account again."""
    await db.run("""UPDATE freezes SET status = 'RELEASED' WHERE run_pk = %s AND freeze_id = %s""", case.run.pk, freeze_id)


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


async def _close(case: CaseFile, outcome: str, facts: list[str], reason: str, evidence: list[str]) -> None:
    caller = case.state.reporters[0]
    purpose = Purpose("write to caller", case.run.pk, caller.message_id, case.pk)
    fallback = " ".join(facts).replace("their", "your").replace("they", "you").replace("They", "You")
    message = await write_to_caller(purpose, caller.language, facts, fallback)
    statement = case.statement()
    evidence = list(dict.fromkeys([*evidence, *([statement] if statement else [])]))
    unsure = f" Unsure: {'; '.join(case.unsure)}." if case.unsure else ""
    await case.close(outcome, message, f"Outcome: {outcome}. {reason}{unsure}", reason, evidence)
