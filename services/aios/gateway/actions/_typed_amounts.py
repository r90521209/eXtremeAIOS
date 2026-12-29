"""Detect amounts typed directly into free text (docs/specs/gateway.md, financial_statements.generate
and disclosure_package.prepare). Not an action: shared by the actions that scan narrative text.

The rule fails closed (XAIOS-238): every number is an amount unless it is one of three exact, closed
allowed shapes. Nothing is deleted from the text before detection; the text is normalised, split into
number tokens in one linear pass, and each token is judged on its own and on its neighbours.

Accepted over-blocking, kept as explicit ``block`` rows in tests/data/typed_amounts.yaml so nobody
"fixes" them: 十月, 萬一, 2026.10, 2026 100, IAS 1.2.3, words that end in a currency code before a number.
"""

from __future__ import annotations

import re
import unicodedata

__all__ = ["MAX_SCAN_CHARS", "TOO_LONG", "find_typed_amounts"]

# Longer text is not scanned (availability); it is reported as containing an amount, never as clean.
MAX_SCAN_CHARS = 20000
TOO_LONG = "<text too long>"

_MAX_RUN = 16  # longest letter run looked at next to a number
# At most three of these (spaces, dash, punctuation, brackets, colon, equals, comma) may sit between a
# number and its currency or unit: "USD: 500", "Amount (USD) 500", "500 (USD)", "500, USD".
_GAP = " -:=()[]{},;"
# Qualifier words that may sit between a number and a currency word: "500 US dollars", "500 Taiwan dollars".
_QUALIFIERS = re.compile(
    r"(?:(?:u\.s\.?|us|taiwan|new taiwan|hong kong|hk|canadian|australian|singapore|nt)[ -]{1,3})+"
)
# Multi-character CJK currency names (a single 元 圓 塊 幣 is already a currency character).
_CJK_CURRENCY_WORDS = (
    "新台幣", "新臺幣", "台幣", "臺幣", "人民幣", "日幣", "港幣", "美金", "美元", "歐元", "日圓", "韓元",
)  # fmt: skip
# Arabic separators folded to the ASCII ones so "12٬345٬678" is one separated number.
_SEPARATORS = {"٬": ",", "٫": ".", "،": ","}

# Chinese numerals. A run of them blocks when it holds a multiplier or a formal (daxie) numeral.
_CN_NUM = "零〇一二三四五六七八九廿卅兩两壹貳贰參叁肆伍陸陆柒捌玖"
_CN_MUL = "十百千拾佰仟萬万億亿兆"
# Formal numerals; 參 (參照) and 陸 (陸續) are everyday words, so alone they are not an amount signal.
_CN_FORMAL = "壹貳贰叁肆伍柒捌玖"
_CN_RUN_CHARS = _CN_NUM + _CN_MUL + "點"
_CN_BLOCK = frozenset(_CN_MUL + _CN_FORMAL)

def _words(text: str) -> list[str]:
    return text.split()


_CJK_CURRENCY = frozenset("元圓圆塊块円幣币鎊")
_CJK_MAGNITUDE = frozenset("萬万億亿兆千百仟佰拾")

# ISO 4217 codes (lowercase) plus the informal NTD and RMB.
_CODES = _words(
    "aed afn all amd ang aoa ars aud awg azn bam bbd bdt bgn bhd bif bmd bnd bob brl bsd btn bwp byn bzd "
    "cad cdf chf clp cny cop crc cup cve czk djf dkk dop dzd egp ern etb eur fjd fkp gbp gel ghs gip gmd "
    "gnf gtq gyd hkd hnl htg huf idr ils inr iqd irr isk jmd jod jpy kes kgs khr kmf kpw krw kwd kyd kzt "
    "lak lbp lkr lrd lsl lyd mad mdl mga mkd mmk mnt mop mru mur mvr mwk mxn myr mzn nad ngn nio nok npr "
    "nzd omr pab pen pgk php pkr pln pyg qar ron rsd rub rwf sar sbd scr sdg sek sgd shp sle sll sos srd "
    "ssp stn svc syp szl thb tjs tmt tnd top try ttd twd tzs uah ugx usd uyu uzs ves vnd vuv wst xaf xag "
    "xau xcd xof xpf yer zar zmw zwl ntd rmb"
)
_CURRENCY_WORDS = (
    "dollar", "buck", "euro", "yen", "yuan", "pound", "franc", "won", "rupee", "grand", "peso",
)  # fmt: skip
# Magnitude and unit words that, as a whole letter run next to a number, make it an amount.
_UNIT_WORDS = frozenset(
    _words(
        "k m mm mn b bn mio mln tn thousand thousands million millions billion billions trillion trillions "
        "hundred hundreds lakh lakhs crore crores percent pct bp bps mil mrd cent cents"
    )
)
_LEFT_ENDS = (*sorted(_CODES), *_CURRENCY_WORDS, *(w + "s" for w in _CURRENCY_WORDS))
_RIGHT_STARTS = (*sorted(_CODES), *_CURRENCY_WORDS)

_NUM_WORDS = _words(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred thousand "
    "million billion trillion grand"
)
_MAGNITUDE_WORDS = frozenset(_words("hundred thousand million billion trillion grand"))
# Small numerals are whole words; magnitude words also match when something is glued to them
# ("millionk", "milliondollars").
_SMALL = "|".join(sorted((w for w in _NUM_WORDS if w not in _MAGNITUDE_WORDS), key=len, reverse=True))
_NUMW = rf"(?:(?:{_SMALL})(?![a-z])|hundred|thousand|million|billion|trillion|grand)"

# One linear pass over the normalised, casefolded text.
_TOKEN = re.compile(
    r"(?P<d>\d+(?:[.,]\d+|[ '’_]\d{3}(?!\d))*(?:e[+-]?\d+)?)"
    rf"|(?P<c>[{_CN_RUN_CHARS}]+)"
    r"|(?P<w>(?:an?[ -]{1,3}(?=(?:hundred|thousand|million|billion|trillion|grand)(?![a-z])))?"
    rf"{_NUMW}(?:[ -]{{1,3}}{_NUMW})*)"
)

# The only exemptions. Each is bounded by the independently computed token characters and is refused
# when a number, a separator and a number, or a unit follows (see _shape_is_clean).
_TOKEN_CHARS = r"A-Za-z0-9./,'’_-"
_SHAPES = re.compile(
    "|".join(
        [
            # (a) system-issued id: a prefix and a ULID of exactly 26 characters (with letters)
            (
                rf"(?<![{_TOKEN_CHARS}])[A-Z0-9]{{1,5}}-(?=(?:[0-9]*[A-Z]){{6}})[0-9A-HJKMNP-TV-Z]{{26}}"
                rf"(?![{_TOKEN_CHARS}])"
            ),
            # (b) standard reference: IAS 1, IFRS 15, ASC 606, IAS 1.2
            (
                rf"(?<![{_TOKEN_CHARS}])(?:IAS|IFRS|IFRIC|SIC|ASC|ISA|SAS) \d{{1,3}}(?:\.\d)?"
                rf"(?![{_TOKEN_CHARS}])"
            ),
            # (c) Chinese clause with Chinese numerals: 第三章, 第十二條
            r"第[一二三四五六七八九十百]{1,4}[條条項项款章節节]",
        ]
    )
)
_FOLLOWED_BY_NUMBER = re.compile(r"\s{0,3}[.,'’_/-]?\s{0,3}\d")


def _normalise(text: str) -> tuple[str, str]:
    """Return (text, casefolded copy of the same length) with format, spacing, dash and digit variants folded."""
    out: list[str] = []
    low: list[str] = []
    for ch in unicodedata.normalize("NFKC", _strip(text)):
        cat = unicodedata.category(ch)
        if cat in ("Cf", "Mn", "Me") or (cat == "Cc" and not ch.isspace()):
            continue
        if ch in _SEPARATORS:
            ch = _SEPARATORS[ch]
        elif ch.isspace():
            ch = " "
        elif cat == "Pd" or ch == "−":
            ch = "-"
        elif cat == "Nd":
            ch = str(unicodedata.decimal(ch))
        out.append(ch)
        folded = ch.casefold()
        low.append(folded if len(folded) == 1 else ch.lower() if len(ch.lower()) == 1 else ch)
    return "".join(out), "".join(low)


def _strip(text: str) -> str:
    return "".join(
        ch
        for ch in text
        if unicodedata.category(ch) not in ("Cf", "Mn", "Me")
        and not (unicodedata.category(ch) == "Cc" and not ch.isspace())
    )


def _left_context(s: str, lo: str, i: int) -> bool:
    """A currency symbol, code or word just before position ``i`` (bounded gap)."""
    j, gap = i, 0
    while j > 0 and gap < 3 and s[j - 1] in _GAP:
        j -= 1
        gap += 1
    if j == 0:
        return False
    ch = s[j - 1]
    if unicodedata.category(ch) == "Sc":
        return True
    if not ch.isalpha():
        return False
    ascii_run = ch.isascii()
    k = j - 1
    while k > 0 and j - k < _MAX_RUN and s[k - 1].isalpha() and s[k - 1].isascii() == ascii_run:
        k -= 1
    word = lo[k:j]
    if ascii_run:
        return word.endswith(_LEFT_ENDS) or word == "nt"
    return word[-1] in _CJK_CURRENCY or word.endswith(_CJK_CURRENCY_WORDS)


def _right_context(s: str, lo: str, j: int) -> bool:
    """A currency, magnitude, percent or unit just after position ``j`` (bounded gap)."""
    k, gap, n = j, 0, len(s)
    while k < n and gap < 3 and s[k] in _GAP:
        k += 1
        gap += 1
    if k >= n:
        return False
    qualifier = _QUALIFIERS.match(lo, k)
    if qualifier:
        k = qualifier.end()
        if k >= n:
            return False
    ch = s[k]
    if ch in "%‰" or unicodedata.category(ch) == "Sc":
        return True
    if not ch.isalpha():
        return False
    if not ch.isascii():
        return ch in _CJK_CURRENCY or ch in _CJK_MAGNITUDE or s.startswith(_CJK_CURRENCY_WORDS, k)
    e = k + 1
    while e < n and e - k < _MAX_RUN and s[e].isalpha() and s[e].isascii():
        e += 1
    word = lo[k:e]
    return word in _UNIT_WORDS or word == "nt" or word.startswith(_RIGHT_STARTS)


def _shape_is_clean(s: str, lo: str, start: int, end: int) -> bool:
    return not (
        _left_context(s, lo, start)
        or _right_context(s, lo, end)
        or _FOLLOWED_BY_NUMBER.match(s, end)
    )


def _scan(text: str) -> list[str]:
    s, lo = _normalise(text)
    if len(s) > MAX_SCAN_CHARS:
        return [TOO_LONG]
    exempt = bytearray(len(s))
    for shape in _SHAPES.finditer(s):
        if _shape_is_clean(s, lo, shape.start(), shape.end()):
            exempt[shape.start() : shape.end()] = b"\x01" * (shape.end() - shape.start())
    found: list[str] = []
    for m in _TOKEN.finditer(lo):
        i, j = m.span()
        if exempt[i]:
            continue
        kind = m.lastgroup
        tok = m.group()
        if kind == "d":
            blocked = (
                not tok.isdigit()  # decimal or grouped (R1)
                or len(tok) >= 5  # R2
                or _left_context(s, lo, i)  # R3
                or _right_context(s, lo, j)  # R3, R4
            )
        elif kind == "c":
            blocked = (
                len(tok) >= 5
                or any(c in _CN_BLOCK for c in tok)
                or _left_context(s, lo, i)
                or _right_context(s, lo, j)
            )
        else:
            words = tok.replace("-", " ").split()
            blocked = (
                (len(words) > 1 and any(w in _MAGNITUDE_WORDS for w in words))
                or _left_context(s, lo, i)
                or _right_context(s, lo, j)
            )
        if blocked:
            found.append(s[i:j])
    return found


def find_typed_amounts(text: str) -> list[str]:
    """Return the fragments of ``text`` that look like directly typed amounts (empty: none found)."""
    try:
        if len(text) > MAX_SCAN_CHARS:
            return [TOO_LONG]
        return _scan(text)
    except Exception:  # noqa: BLE001 - fail closed: a scanner fault must never read as "no amount"
        return [TOO_LONG]
