import pytest

from app.privacy import mask_phones


@pytest.mark.parametrize("phone", [
    "01712345678", "+8801712345678", "+880 1712-345678", "01712-345678", "01712 345 678", "01XXX-130417", "০১৭১২৩৪৫৬৭৮",
    "0088 01712345678",
    "017-12345678",
    "0171-2345678",
    "01712-34-56-78",
])  # fmt: skip
def test_every_usual_way_to_write_a_phone_number_is_hidden(phone):
    assert "[phone hidden]" in mask_phones(f"call {phone} now")
