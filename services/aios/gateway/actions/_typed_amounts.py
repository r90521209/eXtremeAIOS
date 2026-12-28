"""Detect amounts typed directly into free text (docs/specs/gateway.md, financial_statements.generate
and disclosure_package.prepare). Not an action: shared by the actions that scan narrative text.

The rule is biased toward false positives: anything that might be an amount is reported, so the agent
must use a ``{{ref:...}}`` reference or a human approves. Never let a typed amount through.
"""

from __future__ import annotations

import re
import unicodedata

__all__ = ["MAX_SCAN_CHARS", "TOO_LONG", "find_typed_amounts"]

# Longer text is not scanned (availability); it is reported as containing an amount, never as clean.
MAX_SCAN_CHARS = 20000
TOO_LONG = "<text too long>"

_CN_NUM = "零〇一二三四五六七八九廿卅兩两壹貳贰參叁肆伍陸陆柒捌玖"
_CN_MUL = "十百千拾佰仟"
_CN_DIGITS = _CN_NUM + _CN_MUL
_CN_BIG = "萬万億亿"
_CN_ALL = _CN_DIGITS + _CN_BIG

# Text that is explicitly not an amount: replaced by a space before scanning.
_MONTH = r"(?:0?[1-9]|1[0-2])"
_DAY = r"(?:0?[1-9]|[12]\d|3[01])"
# Currency codes, longest first (prefix and suffix positions and the "unit ahead" check).
_CODES = r"(?:NT\$|US\$|HK\$|NTD|TWD|USD|RMB|CNY|JPY|EUR|HKD|GBP|SGD|NT)"
# An amount unit right after a masked shape means it was an amount after all: never mask then.
_UNIT_AHEAD = (
    r"(?!\s*(?:[元圓圆塊块萬万億亿%‰千百仟佰拾]|[kKmMbB](?![A-Za-z])"
    rf"|million|billion|thousand|dollars?|yuan|{_CODES}))"
)
# Prefixes of the ids the system issues (mock ERP, tracker cases, accounts such as S-3003).
_ID_PREFIX = (
    r"(?:JE|JV|JB|R2R|CASE|SO|RS|SH|INV|AR|PA|RC|RR|OB|PR|PRC|BC|SE|RFQ|PO|GR|SI|AP|PP|BP|CR|DC|VR|SL|REV|S)"
)
# A part after the prefix: a ULID (20+ uppercase Crockford characters, at least one letter) or a
# short number (at most 4 digits, as in S-3003 and JE-2026-10-0001). Anything else, such as
# "AR-12000", "S-5k" or "PO-500USD", is an amount.
_ID_PART = r"(?:-(?:(?=[0-9A-Z]*[A-Z])[0-9A-HJKMNP-TV-Z]{20,}|\d{1,4}))"
_NOT_AMOUNT = re.compile(
    "|".join(
        [
            # 2026-10-31, 2026/10/31, 2026-10, 2026/10
            rf"(?<![\d,.])\d{{4}}[-/]{_MONTH}(?:[-/]{_DAY})?(?![\d,.]|[萬万億亿]){_UNIT_AHEAD}",
            # 2026年10月31日, 2026年10月, 2026年
            r"(?<![\d,.])\d{4}年(?:\d{1,2}月(?:\d{1,2}日)?)?",
            # clause numbers: 第5條, 第 12 項, 第三章
            rf"第\s*[\d{_CN_DIGITS}]+\s*[條条項项款章節节號号]",
            # standards: IAS 1, IFRS 15, ASC 606, IAS 1.2 (at most 3 digits, nothing numeric after)
            rf"\b(?:IAS|IFRS|IFRIC|SIC|ASC|ISA|SAS)\s*\d{{1,3}}(?:\.\d)?(?!\d|[.,]\d|[ '’]\d){_UNIT_AHEAD}",
            # system-issued ids: JE-2026-10-0001, R2R-2026-10-001, S-3003, JE-<ulid>
            rf"(?<![A-Za-z0-9-]){_ID_PREFIX}{_ID_PART}+(?![A-Za-z0-9-]){_UNIT_AHEAD}",
        ]
    ),
)

_NUM = r"\d+(?:,\d{3})*(?:\.\d+)?"
_CURRENCY = rf"(?:{_CODES}|[$¥€£￥])"
_UNIT_SUFFIX = (
    rf"(?:元|圓|圆|塊|块|萬|万|億|亿|%|‰|百分點|{_CODES}|dollars?|yuan"
    r"|[千百仟佰拾]|(?:[kKmMbB]|million|billion|thousand)(?![A-Za-z]))"
)

_AMOUNT = re.compile(
    "|".join(
        [
            # currency symbol or code followed by a number
            rf"(?<![A-Za-z]){_CURRENCY}\s*(?:-\s*)?{_NUM}",
            # number followed by a currency word, percent sign, or 萬/億
            rf"{_NUM}\s*{_UNIT_SUFFIX}",
            # thousands separators
            r"\d{1,3}(?:,\d{3})+(?:\.\d+)?",
            # other grouping separators: "1 200 000", "1’200’000", "1.234.567"
            r"(?<![\d.,])\d{1,3}(?:[ '’.]\d{3}){2,}(?![\d])",
            # decimals that look like money
            r"\d+\.\d{2}(?!\d)",
            # five or more digits
            r"\d{5,}",
            # 百分之五, 百分之 12.5
            rf"百分之\s*[\d{_CN_ALL}.]+",
            # any Chinese numeral or multiplier followed by a currency word or percent: 十元, 萬元, 五%,
            # 三萬五千元 (a run is caught at its last character)
            rf"[{_CN_ALL}]\s*(?:元|圓|圆|塊|块|%|‰)",
            # a Chinese numeral followed by 萬 or 億 ("三億", "一萬")
            rf"[{_CN_DIGITS}]\s*[萬万億亿]",
            # a numeral followed by a multiplier, with or without a unit: 三百, 伍仟, 肆拾, 五千
            rf"[{_CN_NUM}]\s*[{_CN_MUL}]",
        ]
    ),
)


def find_typed_amounts(text: str) -> list[str]:
    """Return the fragments of ``text`` that look like directly typed amounts (empty: none found)."""
    if len(text) > MAX_SCAN_CHARS:
        return [TOO_LONG]
    # NFKC folds full-width digits, letters, signs and the full-width percent to half-width.
    folded = unicodedata.normalize("NFKC", text)
    if len(folded) > MAX_SCAN_CHARS:
        return [TOO_LONG]
    cleaned = _NOT_AMOUNT.sub(" ", folded)
    return [m.group(0).strip() for m in _AMOUNT.finditer(cleaned)]
