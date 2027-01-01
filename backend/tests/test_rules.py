from datetime import date

from app.rules.resolve import bank_rule, in_force, needs_night_channel

TODAY = date(2027, 1, 1)


def document(doc_id, effective=date(2026, 1, 1), issuer="NEON", replaces=None, title="Manual", rule=None, withdrawn=False):
    return {"id": doc_id, "issuer": issuer, "effective": effective, "replaces": replaces, "title": title,
            "rule": rule, "withdrawn": withdrawn}  # fmt: skip


def freeze_rule(cite, **terms):
    return {"sets_freeze_rules": True, "permanent": {"cite": cite, "proofs": ["TRACE"], **terms}}


def ids(documents):
    return [d["id"] for d in documents]


def test_replaced_future_and_withdrawn_documents_do_not_count():
    documents = [
        document("OLD"),
        document("NEW", replaces="OLD"),
        document("LATER", effective=date(2027, 1, 2), replaces="NEW"),
        document("GONE", withdrawn=True),
    ]
    assert ids(in_force(documents, TODAY)) == ["NEW"]


def test_an_unknown_office_has_no_authority():
    fake = document("FAKE", issuer="FRAUD CENTRE", replaces="REAL")
    assert ids(in_force([document("REAL"), fake], TODAY)) == ["REAL"]


def test_a_circular_wins_over_a_newer_manual():
    circular = document("CIRCULAR", title="Circular 4", rule=freeze_rule("CIRCULAR"))
    manual = document("MANUAL", effective=date(2026, 6, 1), rule=freeze_rule("MANUAL"))
    assert bank_rule("NEON", [circular, manual], TODAY).permanent.cite == "CIRCULAR"


def test_a_bank_only_follows_its_own_rules():
    other = document("OTHER", issuer="DOEL", rule=freeze_rule("OTHER"))
    assert bank_rule("NEON", [other], TODAY).permanent is None


def test_the_night_desk_passes_midnight():
    rule = bank_rule("NEON", [], TODAY)
    assert not needs_night_channel(rule, "23:45")
    night = document("NIGHT", rule={"sets_freeze_rules": True, "night_desk": {"starts": "23:30", "ends": "06:00"}})
    rule = bank_rule("NEON", [night], TODAY)
    assert [needs_night_channel(rule, t) for t in ("23:29", "23:30", "05:59", "06:00")] == [False, True, True, False]
