"""Decides which rules are in force, following City Notice 1."""

from datetime import date

from app.rules.model import BankRule, DocumentRule

BANKS = ("BCB", "DOEL", "NEON", "OHB", "SKY")
CITY_OFFICE = "CITY"


def has_authority(issuer: str) -> bool:
    """CN-01 section 1: a document from any other office has no force."""
    return issuer in BANKS or issuer == CITY_OFFICE


def in_force(documents: list[dict], today: date) -> list[dict]:
    """Documents that count today. Replaced, withdrawn and future ones are left out."""
    current = [d for d in documents if has_authority(d["issuer"]) and d["effective"] <= today and not d.get("withdrawn")]
    replaced = {d["replaces"] for d in current if d["replaces"]}
    return [d for d in current if d["id"] not in replaced]


def _rank(document: dict) -> tuple[bool, date]:
    """CN-01 section 3: a circular wins over a manual, and then the later date wins."""
    return ("circular" in document["title"].lower() or "সার্কুলার" in document["title"], document["effective"])


def bank_rule(bank: str, documents: list[dict], today: date) -> BankRule:
    """Lay the bank's documents over each other, the strongest last."""
    current = in_force(documents, today)
    result = BankRule(bank=bank, unread=[d["id"] for d in current if d["issuer"] == bank and d.get("unread")])
    own = [d for d in current if d["issuer"] == bank and d.get("rule")]
    for document in sorted(own, key=_rank):
        rule = DocumentRule.model_validate(document["rule"])
        if not rule.sets_freeze_rules:
            continue
        result.sources.append(document["id"])
        result.permanent = rule.permanent or result.permanent
        result.temporary = rule.temporary or result.temporary
        result.night_desk = rule.night_desk or result.night_desk
        if rule.release_proofs:
            result.release_proofs, result.release_cite = rule.release_proofs, document["id"]
        result.usual |= {usual.account_type.upper(): usual for usual in rule.usual}
    return result


def needs_night_channel(rule: BankRule, clock: str) -> bool:
    """`clock` is the city time as HH:MM. The night desk's hours pass midnight."""
    if not rule.night_desk:
        return False
    starts, ends = rule.night_desk.starts.zfill(5), rule.night_desk.ends.zfill(5)
    return starts <= clock < ends if starts < ends else clock >= starts or clock < ends
