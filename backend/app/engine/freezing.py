"""Gets stolen money frozen under the rules of the bank that holds it, and keeps it frozen."""

from app.engine.casefile import HOLDING, OPEN_ACTIONS, CaseFile
from app.engine.records import Account
from app.engine.signals import Assessment, taka
from app.engine.trace import Holding
from app.rules.model import BankRule, FreezeTerms
from app.rules.resolve import needs_night_channel

NOT_WORTH_FREEZING = 300  # Taka: rounding and fees, not stolen money on the move
MAX_ATTEMPTS = 5
# A bank can end a temporary freeze earlier than its own document says. So ask for more time when a
# quarter of it is gone: that is free, and waiting until the last minutes has cost a victim everything.
RENEW_WHEN_LEFT = 3 / 4


def police_file(case: CaseFile, account: str) -> str | None:
    """A police report that agreed with the records, about a payment whose money reached this account."""
    stolen = case.origins.get(account, set())
    return next((f for f, r in case.state.police_files.items() if r["matches"] and stolen & set(r["transfers"])), None)


def needs_police(case: CaseFile, bank: str, limit: int | None, amount: int) -> bool:
    return (limit is not None and amount > limit) or (bank in case.state.need_police)


def missing_proof(case: CaseFile, terms: FreezeTerms, bank: str, amount: int, account: str) -> set[str]:
    """What these terms want from the caller and we don't have."""
    wanted = {"STATEMENT"} if "STATEMENT" in terms.proofs or bank in case.state.need_all_proof else set()
    if "POLICE_REPORT" in terms.proofs or needs_police(case, bank, terms.police_report_above, amount):
        wanted.add("POLICE_REPORT")
    have = {"STATEMENT": case.statement(), "POLICE_REPORT": police_file(case, account)}
    return {proof for proof in wanted if not have[proof]}


def choose_terms(case: CaseFile, rule: BankRule, amount: int, account: str, now: bool = True) -> FreezeTerms | None:
    """An ordinary freeze when its proof is complete or nothing else exists, otherwise a temporary one.

    With `now`, a temporary freeze whose proof is complete is better than waiting for any proof of the
    ordinary one. Without it, only a police report is worth avoiding: a statement comes soon enough.
    """
    permanent, temporary = rule.permanent, rule.temporary
    if not permanent or not temporary:
        return permanent or temporary
    missing = missing_proof(case, permanent, rule.bank, amount, account)
    if "POLICE_REPORT" in missing:
        return temporary
    if missing and now and not missing_proof(case, temporary, rule.bank, amount, account):
        return temporary
    return permanent


def proof_for(case: CaseFile, proofs: list[str], account: str, refs: list[str], police: bool) -> list[str] | None:
    """The evidence ids to send. None when something that the bank needs is still missing."""
    evidence = [*refs, account]
    statement, report = case.statement(), police_file(case, account)
    if "STATEMENT" in proofs and not statement:
        return None
    if (police or "POLICE_REPORT" in proofs) and not report:
        return None
    return evidence + [e for e in (statement, report) if e]


async def _ask_for_proof(case: CaseFile, terms: FreezeTerms, proofs: list[str], account: str, police: bool) -> bool:
    """Ask for exactly what is missing. False when the caller has none of it, so waiting is no use."""
    missing = {}
    if "STATEMENT" in proofs and not case.statement():
        missing["HOW_IT_HAPPENED"] = f"{terms.cite} wants the caller's statement"
    if (police or "POLICE_REPORT" in proofs) and not police_file(case, account):
        missing["POLICE_REPORT"] = f"{terms.cite} wants a police report"
    for info, why in missing.items():
        await case.ask(info, why)
    hopeless = [i for i in missing if (answer := case.answer(i)) and answer.status != "LATER"]
    for info in hopeless:
        case.doubt(f"{terms.cite} wants proof for {account} that the caller could not give: {info.replace('_', ' ').lower()}")
    return not hopeless


async def rule_is_unread(case: CaseFile, rule: BankRule) -> bool:
    """A bank changed its rule and we couldn't read it yet. Citing it for the old terms would be a guess."""
    if not rule.unread:
        return False
    names = ", ".join(rule.unread)
    await case.tell_once(
        f"unread-{names}", "DECISION", f"Waiting for the new rule of {rule.bank}",
        "The new document isn't read yet. It is tried again every minute", documents=rule.unread, bank=rule.bank,
        unsure=f"{names} could not be read yet",
    )  # fmt: skip
    return True


async def freeze(case: CaseFile, account: Account, holding: Holding, judged: Assessment) -> bool:
    """Take the next step towards freezing this money. False when there is nothing more to try."""
    run, bank = case.run, account.bank
    rule = await run.rule(bank)
    if await rule_is_unread(case, rule):
        return True
    mine = [f for f in await case.freezes() if f["account_id"] == account.id and f["status"] in HOLDING]
    requests = [a for a in await case.actions("REQUEST_FREEZE") if a["request"]["account_id"] == account.id]
    pending = [a for a in requests if a["status"] in OPEN_ACTIONS]
    missing = holding.left - sum(f["amount"] for f in mine) - sum(a["request"]["amount"] for a in pending)
    if account.free_balance() is not None:
        missing = min(missing, account.free_balance() - sum(a["request"]["amount"] for a in pending))
    if missing < NOT_WORTH_FREEZING:
        return bool(pending)

    refusals = [a["result"].get("reason") for a in requests if (a["result"] or {}).get("status") == "REJECTED"]
    if len(refusals) + sum(a["status"] == "FAILED" for a in requests) >= MAX_ATTEMPTS:
        case.doubt(f"{account.bank} kept refusing to freeze money in {account.id}")
        return False
    terms = choose_terms(case, rule, missing, account.id)
    if terms is None:
        why = f"{bank} allows no freeze with the proof we have"
        await case.tell_once(f"no-terms-{account.id}", "DECISION", f"No freeze possible yet in {account.id}", why, bank=bank)
        return False
    accepted = [a for a in requests if (a["result"] or {}).get("status") == "ACCEPTED"]
    if terms.single_request and (pending or accepted or "DUPLICATE_REQUEST" in refusals):
        why = f"{terms.cite} allows one request per account in a case, and it was used"
        await case.tell_once(f"single-{account.id}", "DECISION", f"No second request for {account.id}", why,
                             documents=[terms.cite], bank=bank)  # fmt: skip
        return bool(pending)
    if not account.full and "INSUFFICIENT_BALANCE" in refusals:
        # The balance is hidden at this bank, so come down step by step.
        missing = int(missing * 0.8 ** refusals.count("INSUFFICIENT_BALANCE"))

    police = needs_police(case, bank, terms.police_report_above, missing)
    proofs = [*terms.proofs, *(["STATEMENT"] if bank in case.state.need_all_proof else [])]
    evidence = proof_for(case, proofs, account.id, holding.refs, police)
    if evidence is None:
        wait = await _ask_for_proof(case, terms, proofs, account.id, police)
        why = f"{terms.cite} needs more proof. Asking without it would only cost time"
        await case.tell_once(f"wait-{account.id}", "DECISION", f"Waiting for proof to freeze {account.id}", why,
                             documents=[terms.cite], bank=bank)  # fmt: skip
        return wait or bool(pending)

    if terms.approval_above and missing > terms.approval_above:
        approval = await _approval(case, account, missing, terms, holding.refs, rule)
        if approval is None:
            return True
        if approval:
            evidence.append(approval)
        else:
            missing = terms.approval_above
            case.doubt(f"{bank} refused the approval, so only {taka(missing)} could be requested")

    reasons = "; ".join(s.why for s in judged.signals if s.points > 0)
    while missing >= NOT_WORTH_FREEZING:
        part = min(missing, terms.max_per_request or missing)
        request = {
            "type": "REQUEST_FREEZE",
            "account_id": account.id,
            "amount": part,
            "basis": terms.cite,
            "evidence": evidence,
        }
        if needs_night_channel(rule, f"{run.now():%H:%M}") != (bank in case.state.flip_channel):
            request["channel"] = "NIGHT"
        sent = await case.act(
            request,
            f"Ask {bank} to freeze {taka(part)} in {account.id}",
            f"Score {judged.score}. {reasons}",
            documents=rule.sources if rule.night_desk else [terms.cite],
            unsure="" if account.full else f"{bank} isn't connected: owner and balance can't be seen",
            rule=rule,
        )
        if sent is False:
            return True  # by the new rule, at the next look
        missing -= part
        if terms.single_request:
            break  # the rest would need a second request, which this bank refuses
    return True


async def _approval(
    case: CaseFile, account: Account, amount: int, terms: FreezeTerms, refs: list[str], rule: BankRule
) -> str | None:
    """The approval's evidence id, "" if the bank refused, or None while we wait."""
    for action in await case.actions("ESCALATE"):
        if action["request"]["account_id"] != account.id or action["status"] == "FAILED":
            continue
        if action["status"] != "DONE":
            return None
        result = action["result"]
        if result["status"] == "APPROVED" and result["amount"] >= amount:
            return result["evidence_id"]
        if result["status"] == "REFUSED":
            return ""
    request = {"type": "ESCALATE", "account_id": account.id, "amount": amount, "evidence": [*refs, account.id]}
    why = f"{terms.cite} wants the duty manager's approval above {taka(terms.approval_above)}"
    await case.act(request, f"Ask {account.bank} to approve freezing {taka(amount)}", why, documents=[terms.cite], rule=rule)
    return None


async def keep_frozen(case: CaseFile, refs_by_account: dict[str, list[str]]) -> bool:
    """Confirm or renew freezes that would end. True while any of them still needs work."""
    waiting = False
    for held in await case.freezes():
        secure = held["kind"] == "PERMANENT" and held["status"] == "ACTIVE"
        if held["status"] not in HOLDING or secure or held["account_id"] in case.state.cleared:
            continue
        if held["status"] == "STARTING" and held["kind"] == "PERMANENT":
            waiting = True  # accepted, but not active yet
            continue
        confirmations = [a for a in await case.actions("CONFIRM_FREEZE") if a["request"]["freeze_id"] == held["freeze_id"]]
        if any(a["status"] in OPEN_ACTIONS for a in confirmations):
            waiting = True
            continue
        refused = sum(a["status"] == "FAILED" or (a["result"] or {}).get("status") == "REJECTED" for a in confirmations)
        if refused >= MAX_ATTEMPTS:
            case.doubt(f"{held['bank']} did not confirm the freeze on {held['account_id']}")
            continue
        waiting = True
        if await rule_is_unread(case, await case.run.rule(held["bank"])):
            continue
        refs = refs_by_account.get(held["account_id"], [])
        if not await _confirm(case, held, refs):
            await _renew(case, held, refs)
    return waiting


async def _confirm(case: CaseFile, held: dict, refs: list[str]) -> bool:
    bank, amount, account = held["bank"], held["amount"], held["account_id"]
    rule = await case.run.rule(bank)
    if held["kind"] == "TEMPORARY" and rule.temporary:
        terms, proofs = rule.temporary, rule.temporary.confirm_proofs or rule.temporary.proofs
        limit = terms.confirm_police_report_above
    else:  # a permanent freeze whose rule changed: it must meet the new one
        terms = choose_terms(case, rule, amount, account, now=False)
        proofs, limit = (terms.proofs, terms.police_report_above) if terms else ([], None)
    if terms is None:
        return False
    police = needs_police(case, bank, limit, amount)
    if bank in case.state.need_all_proof:
        proofs = [*proofs, "STATEMENT"]
    evidence = proof_for(case, proofs, account, refs, police)
    if evidence is None:
        await _ask_for_proof(case, terms, proofs, account, police)
        return False
    request = {
        "type": "CONFIRM_FREEZE",
        "freeze_id": held["freeze_id"],
        "basis": terms.cite,
        "evidence": evidence,
    }
    reviewed = held["status"] == "UNDER_REVIEW"
    why = "The bank changed its rule, and the freeze must meet the new one" if reviewed else "It would end by itself"
    await case.act(request, f"Confirm the freeze of {taka(amount)} in {account}", why, documents=[terms.cite], rule=rule)
    return True


async def _renew(case: CaseFile, held: dict, refs: list[str]) -> None:
    """Extend a temporary freeze while its proof is on the way."""
    bank, account = held["bank"], held["account_id"]
    rule = await case.run.rule(bank)
    terms = rule.temporary
    if held["kind"] != "TEMPORARY" or not terms or not terms.renewable or not held["expires_at"]:
        return
    left = (held["expires_at"] - case.run.now()).total_seconds() / 60
    if left > RENEW_WHEN_LEFT * (terms.minutes or 30):
        return
    renewals = [a for a in await case.actions("REQUEST_FREEZE") if a["request"]["account_id"] == account]
    if any(a["status"] in OPEN_ACTIONS for a in renewals):
        return
    evidence = proof_for(case, terms.proofs, account, refs, False)
    if evidence is None:
        return
    request = {"type": "REQUEST_FREEZE", "account_id": account, "amount": held["amount"], "basis": terms.cite,
               "evidence": evidence}  # fmt: skip
    if needs_night_channel(rule, f"{case.run.now():%H:%M}") != (bank in case.state.flip_channel):
        request["channel"] = "NIGHT"
    why = "It ends by itself, and the proof to confirm it isn't here yet"
    await case.act(request, f"Renew the temporary freeze in {account}", why, documents=[terms.cite], rule=rule)
