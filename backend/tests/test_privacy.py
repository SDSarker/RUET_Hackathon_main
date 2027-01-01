from app.engine.intake import same_person
from app.portal.views import mask_account, mask_text
from app.privacy import mask_phones


def test_phone_numbers_never_reach_the_logs():
    for text in ("call 01712345678 now", "call +8801712345678 now", "call 01712-345678 now", "০১৭১২৩৪৫৬৭৮"):
        assert "345678" not in mask_phones(text) and "৩৪৫৬৭৮" not in mask_phones(text)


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
    assert not same_person(None, "Rahima Khatun")
