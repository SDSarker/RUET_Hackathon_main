"""Keeps victims' phone numbers out of logs."""

import logging
import re

# Byte City numbers look like 01XXX-130417. Real Bangladeshi formats are covered too,
# because callers type whatever they like.
# How people group the digits. Dashes of every kind count, and characters that can't be seen.
_BETWEEN = r"[\s.\-/()\u00ad\u00b7\u2010-\u2015\u2212\u200b-\u200f\u2022\u2060\ufe58\ufe63\uff0d\uff0e\ufeff]{0,4}"
_PHONE = re.compile(
    r"(?<![\w-])(?:\+?88)?0?1[\dXx]{3}[\s-]?[\dXx]{3}[\s-]?[\dXx]{3}(?![\w])"
    rf"|(?<![\w-])\(?(?:(?:\+|00)?88{_BETWEEN}0?|0){_BETWEEN}1[\dXx](?:{_BETWEEN}[\dXx]){{8}}(?![\w])"
)


def mask_phones(text: str) -> str:
    """Replace every phone number in `text`. Bangla digits are recognised as well, and those of other scripts."""
    plain = text if text.isascii() else "".join(str(int(c)) if c.isdecimal() else c for c in text)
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
