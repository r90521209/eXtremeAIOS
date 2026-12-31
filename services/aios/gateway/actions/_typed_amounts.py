"""Detect amounts typed directly into free text (docs/specs/gateway.md, financial_statements.generate
and disclosure_package.prepare). Not an action: shared by the actions that scan narrative text.

The rule fails closed (XAIOS-238): every number is an amount unless it is one of three exact, closed
allowed shapes. Nothing is deleted from the text before detection; the text is normalised, split into
number tokens in one linear pass, and each token is judged on its own and on its neighbours.

Accepted over-blocking, kept as explicit ``block`` rows in tests/data/typed_amounts.yaml so nobody
"fixes" them: 十月, 萬一, 2026.10, 2026 100, IAS 1.2.3, words that end in a currency code before a number,
and any number a few CJK characters after a currency name (歐元區共 3 項).

Known limitation (D75): currency markers are a closed list. Spellings outside it (Rs. 500, RM500, kr 500,
500 zł, 500 BTC, 500 in Hong Kong dollars, USD around 500) may pass; the accountant controller reads the
full text at approval. No further spellings are added. The ``known_limitation`` rows record them.
"""

from __future__ import annotations

import re
import unicodedata

__all__ = ["MAX_SCAN_CHARS", "TOO_LONG", "find_typed_amounts"]

# Longer text is not scanned (availability); it is reported as containing an amount, never as clean.
MAX_SCAN_CHARS = 20000
TOO_LONG = "<text too long>"

_MAX_RUN = 16  # longest letter run looked at next to a number
# At most five of these (spaces, dash, punctuation, brackets, colon, equals, comma, approx signs, slash,
# full stop, quotes) may sit between a number and its currency or unit: "USD: 500", "Amount (USD) : 500",
# "USD ≈ 500", "USD/500", "USD. 500", "500 (USD)", "500, USD", "新台幣「500」".
_GAP = " -:=()[]{},;≈~/.「」『』“”‘’\"'"
_GAP_MAX = 5
# Modifier words that may also sit between a currency and the number (left side only, at most two):
# "新台幣約500", "美金共500", "人民幣計500", "USD approx. 500", "USD about 500", "USD ca. 500".
_MODIFIERS = ("approximately", "approx", "about", "合計", "約", "共", "計", "為", "逾", "達", "ca")
# English amount nouns that may sit there too, whole words only, at most two: "USD amount: 500".
_AMOUNT_NOUNS = ("amounts", "amount", "totals", "total", "balances", "balance", "values", "value", "sums",
                 "sum", "prices", "price")
_MAX_QUALIFIERS = 3  # words in front of a currency name: "South African rand", "New Taiwan dollars"
_MAX_QUALIFIER_LEN = 12
# Dotted qualifiers that a plain letter run cannot match: "500 U.S. dollars".
_QUALIFIERS = re.compile(r"(?:u\.s\.?[ -]{1,3})+")
# Multi-character CJK currency names (closed list, D75). Never add single characters such as 元/角/塊.
_CJK_NAMES = (
    "新台幣", "新臺幣", "新台币", "台幣", "臺幣", "台币", "人民幣", "人民币", "美元", "美金", "港幣", "港币",
    "港元", "日圓", "日円", "日幣", "日币", "日元", "歐元", "欧元", "英鎊", "英镑", "澳幣", "澳币", "澳元",
    "加幣", "加币", "加元", "新幣", "新币", "紐幣", "纽币", "韓元", "韩元", "泰銖", "泰铢", "越南盾",
    "法郎", "瑞郎", "盧比", "卢比", "盧布", "卢布", "披索", "比索", "里拉", "克朗", "令吉", "林吉特",
    "茲羅提", "兹罗提", "福林", "第納爾", "第纳尔", "迪拉姆", "里亞爾", "里亚尔", "雷亞爾", "雷亚尔",
    "蘭特", "兰特", "謝克爾", "谢克尔",
)
# A name may be followed by a few more CJK characters before the number: "新台幣總額 500".
_MAX_CJK_TAIL = 4
# CJK currency words matched even without a final currency character (法郎, 盧比, ...). 分 is only a
# currency when it follows a currency name.
_CJK_CURRENCY_WORDS = ("美分", "歐分", "港分", "日分", "台分", "臺分", *_CJK_NAMES)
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


_CJK_CURRENCY = frozenset("元圓圆塊块円幣币鎊銖角")
_MAX_CJK_RUN = 4  # a CJK run of this many characters after a number may end in a currency character
_CJK_MAGNITUDE = frozenset("萬万億亿兆千百仟佰拾")

# ISO 4217 codes (lowercase) plus the informal NTD, RMB and CNH.
_CODES = _words(
    "aed afn all amd ang aoa ars aud awg azn bam bbd bdt bgn bhd bif bmd bnd bob brl bsd btn bwp byn bzd "
    "cad cdf chf clp cny cop crc cup cve czk djf dkk dop dzd egp ern etb eur fjd fkp gbp gel ghs gip gmd "
    "gnf gtq gyd hkd hnl htg huf idr ils inr iqd irr isk jmd jod jpy kes kgs khr kmf kpw krw kwd kyd kzt "
    "lak lbp lkr lrd lsl lyd mad mdl mga mkd mmk mnt mop mru mur mvr mwk mxn myr mzn nad ngn nio nok npr "
    "nzd omr pab pen pgk php pkr pln pyg qar ron rsd rub rwf sar sbd scr sdg sek sgd shp sle sll sos srd "
    "ssp stn svc syp szl thb tjs tmt tnd top try ttd twd tzs uah ugx usd uyu uzs ves vnd vuv wst xaf xag "
    "xau xcd xof xpf yer zar zmw zwl ntd rmb cnh"
)
# Currency unit words from the ISO 4217 English currency names (the unit word of each name), plus
# sub-units and slang. Closed list; plurals are derived below, irregular ones are listed.
_CURRENCY_NAME_BASES = _words(
    "afghani ariary baht balboa birr bitcoin boliviano bolivar buck bucks centavo centavos centime "
    "centimes cedi colon cordoba dalasi denar dinar dirham dobra dollar dong dram drachma ecu escudo "
    "euro fils florin forint franc gourde grand guarani guilder hryvnia kina kip koruna krona krone "
    "kuna kwacha kwanza kyat lari lek lempira leone leu lev lilangeni lira loti manat mark markka "
    "metical naira nakfa ngultrum ouguiya pa'anga paanga pataca paisa peseta peso pound pula punt "
    "quetzal quid rand real renminbi riel ringgit rial riyal rubles ruble rouble rufiyaa rupee rupiah "
    "schilling shekel sheqel shilling sol som somoni sterling taka tala tenge tugrik vatu won yen yuan "
    "zloty cent fen jiao mao sen satang agora halala kopek kopeck piastre penny"
)
_CURRENCY_NAME_IRREGULAR = _words(
    "reais kronor kronur kroner kronen lei leva lire soles zlote zlotys pence pennies pa'anga lats "
    "litas markkaa"
)
_CURRENCY_NAMES = frozenset(
    (
        *_CURRENCY_NAME_BASES,
        *(w + "s" for w in _CURRENCY_NAME_BASES),
        *(w + "es" for w in _CURRENCY_NAME_BASES),
        *_CURRENCY_NAME_IRREGULAR,
    )
)
# Names also matched when glued to other letters ("Eurozone" is not a name, "TotalDollars" ends in one):
# the long names, plus the short names the earlier rounds already matched this way.
_OLD_WORDS = ("dollar", "buck", "euro", "yen", "yuan", "pound", "franc", "won", "rupee", "grand", "peso")
_GLUED_NAMES = frozenset(
    (*_OLD_WORDS, *(w + "s" for w in _OLD_WORDS), *(n for n in _CURRENCY_NAMES if len(n) >= 5))
)
# Magnitude and unit words that, as a whole letter run next to a number, make it an amount.
_UNIT_WORDS = frozenset(
    _words(
        "k m mm mn b bn mio mln tn thousand thousands million millions billion billions trillion trillions "
        "hundred hundreds lakh lakhs crore crores percent pct bp bps mil mrd cent cents"
    )
)
_CODE_SET = frozenset(_CODES)
# A letter run ends (left side) or starts (right side) with one of these: lookups by length, not a scan.
_AFFIXES = _CODE_SET | _GLUED_NAMES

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
    j, gap, mods, nouns = i, 0, 0, 0
    while j > 0:
        if gap < _GAP_MAX and s[j - 1] in _GAP:
            j -= 1
            gap += 1
        elif mods < 2 and (m := _word_before(lo, j, _MODIFIERS)):
            j -= m
            mods += 1
        elif nouns < 2 and (m := _word_before(lo, j, _AMOUNT_NOUNS)):
            j -= m
            nouns += 1
        else:
            break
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
        return word == "nt" or word in _CURRENCY_NAMES or _has_affix(word, suffix=True)
    return word[-1] in _CJK_CURRENCY or word.endswith(_CJK_CURRENCY_WORDS) or _cjk_name_before(s, j)


def _cjk_name_before(s: str, j: int) -> bool:
    """A CJK currency name ends at most ``_MAX_CJK_TAIL`` CJK characters before ``j``, in the same run."""
    for e in range(j, max(j - _MAX_CJK_TAIL - 1, 0), -1):
        if s.endswith(_CJK_NAMES, 0, e):
            return True
        if not s[e - 1].isalpha() or s[e - 1].isascii():
            return False
    return False


def _word_before(lo: str, j: int, words: tuple[str, ...]) -> int:
    """Length of one of ``words`` that ends at ``j`` (0 if none); Latin ones must start a word."""
    for m in words:
        if lo.endswith(m, 0, j):
            start = j - len(m)
            if not m.isascii() or start == 0 or not (lo[start - 1].isalpha() and lo[start - 1].isascii()):
                return len(m)
    return 0


def _has_affix(word: str, *, suffix: bool) -> bool:
    """``word`` ends (suffix) or starts with a currency code or long currency name: set lookups, no scan."""
    return any(
        (word[-n:] if suffix else word[:n]) in _AFFIXES for n in range(3, min(len(word), _MAX_RUN) + 1)
    )


def _is_currency_word(word: str) -> bool:
    return word in _CURRENCY_NAMES or word in _CODE_SET or _has_affix(word, suffix=False)


def _right_context(s: str, lo: str, j: int) -> bool:
    """A currency, magnitude, percent or unit just after position ``j`` (bounded gap)."""
    k, gap, n = j, 0, len(s)
    while k < n and gap < _GAP_MAX and s[k] in _GAP:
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
        return _cjk_run_is_currency(s, k)
    for first in (True, *(False,) * (_MAX_QUALIFIERS - 1)):
        e = k + 1
        while e < n and e - k < _MAX_RUN and s[e].isalpha() and s[e].isascii():
            e += 1
        word = lo[k:e]
        if first and (word in _UNIT_WORDS or word == "nt" or _has_affix(word, suffix=False)):
            return True
        if not first and _is_currency_word(word):
            return True
        if first and word in _CURRENCY_NAMES:
            return True
        # A short letter run glued to a currency symbol: "500 US$", "500 HK$".
        if len(word) <= 4 and e < n and unicodedata.category(s[e]) == "Sc":
            return True
        # Any single word (a qualifier such as Swiss, Japanese, Korean) may precede the currency name.
        if len(word) > _MAX_QUALIFIER_LEN or e + 1 >= n or s[e] not in " -":
            return False
        k = e + 1
        if not (s[k].isalpha() and s[k].isascii()):
            return False
    return False


def _cjk_run_is_currency(s: str, k: int) -> bool:
    """A magnitude character, or a CJK run of up to four characters ending in a currency character."""
    if s[k] in _CJK_MAGNITUDE:
        return True
    n, e = len(s), k
    while e < n and e - k < _MAX_CJK_RUN and s[e].isalpha() and not s[e].isascii():
        if s[e] in _CJK_CURRENCY or s.endswith(_CJK_CURRENCY_WORDS, k, e + 1):
            return True
        e += 1
    return False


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
