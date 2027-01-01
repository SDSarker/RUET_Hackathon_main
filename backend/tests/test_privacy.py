from types import SimpleNamespace

from app.engine.casefile import CaseState, Reporter
from app.engine.intake import FrontDesk, same_person
from app.portal.views import mask_account, mask_text
from app.privacy import mask_phones


def test_phone_numbers_never_reach_the_logs():
    for text in ("call 01712345678 now", "call +8801712345678 now", "call 01712-345678 now", "০১৭১২৩৪৫৬৭৮"):
        assert "345678" not in mask_phones(text) and "৩৪৫৬৭৮" not in mask_phones(text)
    for text in ("call 017-12345678", "call 0171-2345678", "call 01712-34-56-78", "call 01712.345678", "call 0171.234.5678",
                 "call +880 1712.345678", "call +880-1712-345678", "call (01712) 345678", "call 0 1712 345 678",
                 "call 01712\u2013345678", "call 017\u200b123\u200b45678", "call 01712 \u2014 345678",
                 "call \uff10\uff11\uff17\uff11\uff12345678"):  # fmt: skip
        assert mask_phones(text) == "call [phone hidden]"


def test_ids_and_amounts_stay_readable_in_the_logs():
    assert mask_phones("TX-7043816 moved 85000 Tk to NB-4471") == "TX-7043816 moved 85000 Tk to NB-4471"


def test_a_bank_sees_only_its_own_account_numbers():
    assert mask_account("NB-4471", "NEON") == "NB-4471"
    assert mask_account("DW-0090", "NEON") == "DW-••90"
    assert mask_text("NB-4471 paid DW-0090", "NEON") == "NB-4471 paid DW-••90"
    assert mask_text("NB-4471 paid DW-0090", None) == "NB-4471 paid DW-0090"


def test_names_match_when_a_part_is_missing():
    assert same_person("Rahima Khatun", "rahima khatun begum")
    assert not same_person("Rahima Khatun", "Rahima Begum")
    assert same_person("Md. Rahim Uddin", "Rahim Uddin")
    assert not same_person("Md Rahim Uddin", "Md Karim Uddin")
    assert not same_person(None, "Rahima Khatun")


async def test_a_name_joins_reports_only_with_a_fitting_amount_or_as_the_full_name(monkeypatch):
    async def none(*_):
        return set()

    monkeypatch.setattr(FrontDesk, "_payments_in", none)

    def reporter(customer, owner):
        return Reporter(message_id="M", customer_id=customer, name=customer, bank="BCB", accounts=[], owner=owner,
                        language="English", summary="")  # fmt: skip

    state = CaseState(reporters=[reporter("Rahima Khatun", True)], owner_name="Rahima Khatun", claimed_amount=5_000)
    case = SimpleNamespace(kind="THEFT", outcome=None, state=state)
    desk = FrontDesk(None, {1: case})

    async def same(name, amount):
        reading = SimpleNamespace(transfer_ids=[], amount=amount, owner_name=name)
        return await desk._same_theft(reporter("Her Son", False), reading, {}) is case

    assert await same("Rahima Khatun Begum", 5_000) and await same("rahima khatun", None)
    assert not await same("Rahima Khatun Begum", None) and not await same("Rahima Khatun", 90_000)
    other = SimpleNamespace(transfer_ids=[], amount=5_000, owner_name=None)
    namesake = reporter("C-2", True).model_copy(update={"name": "Rahima Khatun"})
    assert await desk._same_theft(namesake, other, {}) is None
