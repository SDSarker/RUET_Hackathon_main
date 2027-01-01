"""Keeps victims' phone numbers out of logs."""

import logging
import re
import unicodedata

# Byte City numbers look like 01XXX-130417. Real Bangladeshi formats are covered too,
# because callers type whatever they like.
_BETWEEN = r"[\s.\-/()]{0,3}"  # how people group the digits
_X = r"[\dXx]"
# Not inside a word or a number, and not in an id such as TX-0171... A longer label, such as phone-, is no id.
_START = r"(?:(?<![A-Za-z0-9_])(?<![A-Z]-)|(?<=[A-Za-z]{3}[a-z]-)|(?<=[A-Z]{5}-))"
_PHONE = re.compile(
    rf"{_START}(?:(?:\+?88)?0?1{_X}{{3}}[\s-]?{_X}{{3}}[\s-]?{_X}{{3}}"
    rf"|\(?(?:(?:\+|00)?8{_BETWEEN}8{_BETWEEN}0?|0){_BETWEEN}1(?:{_BETWEEN}{_X}){{9}})(?![A-Za-z0-9_])"
)
_SIGNS = {"Pd": "-", "Zs": " "}  # Unicode's groups of dashes and of spaces


def _plain(text: str) -> tuple[str, list[int]]:
    """The text as the pattern expects it, and where each of its characters stands in the original.

    Digits of every script become 0-9, dashes become "-", and characters that can't be seen are left out.
    """
    signs, places = [], []
    for place, sign in enumerate(text):
        group = unicodedata.category(sign)
        if group in ("Cf", "Mn", "Me") or sign == "\u00ad":
            continue
        signs.append(
            str(int(sign)) if group == "Nd" else "-" if sign == "\u2212" else "." if sign in "·•．。" else _SIGNS.get(group, sign)
        )
        places.append(place)
    return "".join(signs), places


def mask_phones(text: str) -> str:
    """Replace every phone number in `text`, in whatever way it is written. Nothing else changes."""
    plain, places = (text, range(len(text))) if text.isascii() else _plain(text)
    pieces, last = [], 0
    for match in _PHONE.finditer(plain):
        pieces += [text[last : places[match.start()]], "[phone hidden]"]
        last = places[match.end() - 1] + 1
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
