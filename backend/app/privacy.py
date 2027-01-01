"""Keeps victims' phone numbers out of logs."""

import logging
import re

# Byte City numbers look like 01XXX-130417. Real Bangladeshi formats are covered too,
# because callers type whatever they like.
_BETWEEN = r"[\s.\-/()]{0,3}"  # how people group the digits
_PHONE = re.compile(
    r"(?<![\w-])(?:\+?88)?0?1[\dXx]{3}[\s-]?[\dXx]{3}[\s-]?[\dXx]{3}(?![\w])"
    rf"|(?<![\w-])\(?(?:(?:\+|00)?88{_BETWEEN}0?|0){_BETWEEN}1[\dXx](?:{_BETWEEN}[\dXx]){{8}}(?![\w])"
)
_BANGLA_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


def mask_phones(text: str) -> str:
    """Replace every phone number in `text`. Bangla digits are recognised as well."""
    plain = text.translate(_BANGLA_DIGITS)
    pieces, last = [], 0
    for match in _PHONE.finditer(plain):
        pieces += [text[last : match.start()], "[phone hidden]"]
        last = match.end()
    return "".join([*pieces, text[last:]])


class MaskingFormatter(logging.Formatter):
    """Masks the finished line, so tracebacks and arguments are covered too."""

    def format(self, record: logging.LogRecord) -> str:
        return mask_phones(super().format(record))


def setup_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(MaskingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers, logger.propagate = [], True
    # The HTTP libraries log every URL at INFO, which is noise here.
    for name in ("httpx", "httpx2", "google_genai"):
        logging.getLogger(name).setLevel(logging.WARNING)
