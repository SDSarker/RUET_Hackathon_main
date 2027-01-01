import io
import logging
from types import SimpleNamespace

import pytest

from app.engine.casefile import CaseState, Reporter
from app.engine.intake import FrontDesk, same_person
from app.portal.views import mask_account, mask_text
from app.privacy import MaskingFormatter, mask_phones


def test_phone_numbers_never_reach_the_logs():
    for text in ("call 01712345678 now", "call +8801712345678 now", "call 01712-345678 now", "০১৭১২৩৪৫৬৭৮"):
        assert "345678" not in mask_phones(text) and "৩৪৫৬৭৮" not in mask_phones(text)
    for text in ("call 017-12345678", "call 0171-2345678", "call 01712-34-56-78", "call 01712.345678", "call 0171.234.5678",
                 "call +880 1712.345678", "call +880-1712-345678", "call (01712) 345678", "call 0 1712 345 678",
                 "call 01712\u2013345678", "call 017\u200b123\u200b45678", "call 01712 \u2014 345678",
                 "call \uff10\uff11\uff17\uff11\uff12345678"):  # fmt: skip
        assert mask_phones(text) == "call [phone hidden]"


@pytest.mark.parametrize("number", [
    "017.12.345.678", "0.1712.345.678", "0\u200b1\u200b7\u200b12345678", "01\u200d712\ufeff345678", "\u202a01712345678\u202c",
    "017\u206612345\u2069678",
    "০১৭১২\u2013৩৪৫৬৭৮", "\u0660\u0661\u0667\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668",
    "+8\u200b801712345678", "01712\u2009345\u2011678",
])  # fmt: skip
@pytest.mark.parametrize("label", ["phone-{}", "PHONE-{}", "from {}, now", "ফোন{}এ"])
def test_a_number_is_hidden_however_it_is_written_and_the_rest_stays(number, label):
    masked = mask_phones(label.format(number))
    assert "[phone hidden]" in masked and not any(c.isdecimal() for c in masked)
    assert masked[:3] == label.format(number)[:3] and (label != "from {}, now" or masked.endswith(", now"))


def test_the_log_itself_hides_numbers_in_arguments_and_exceptions():
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    handler.setFormatter(MaskingFormatter("%(levelname)s %(message)s"))
    log = logging.Logger("test")
    log.addHandler(handler)
    number = "-".join(("phone", "01712\u2013345")) + "678"  # in parts: a traceback shows the source line too
    try:
        raise ValueError(f"no account for {number}")
    except ValueError:
        log.exception("Event %s from %s failed", 7, "০১৭১২৩৪৫৬৭৮")
    text = out.getvalue()
    assert text.count("[phone hidden]") == 2 and "ValueError: no account for phone-" in text and "Event 7" in text
    assert "345678" not in text and "৩৪৫৬৭৮" not in text


@pytest.mark.parametrize("line", [
    "TX-7043816 moved 85000 Tk to NB-4471", "TX-01712345678 is an id", "2027-01-01 15:04:28,742 INFO Read 5 missed events",
    "1,01,71,234 Tk on 01-01-2027", "৳ ৮৫,০০০ \u2013 K-8 in R-79", "key 4f0171a2-1b2c-4d3e-8f90-0171234567ab", "0.0171 usd",
])  # fmt: skip
def test_ids_and_amounts_stay_readable_in_the_logs(line):
    assert mask_phones(line) == line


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
