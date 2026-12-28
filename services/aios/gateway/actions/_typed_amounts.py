"""Detect amounts typed directly into free text (docs/specs/gateway.md, financial_statements.generate
and disclosure_package.prepare). Not an action: shared by the actions that scan narrative text.

The rule is biased toward false positives: anything that might be an amount is reported, so the agent
must use a ``{{ref:...}}`` reference or a human approves. Never let a typed amount through.
"""

from __future__ import annotations

import re
import unicodedata

__all__ = ["find_typed_amounts"]

_CN_NUM = "零〇一二三四五六七八九廿卅兩两壹貳贰參叁肆伍陸陆柒捌玖"
_CN_MUL = "十百千拾佰仟"
_CN_DIGITS = _CN_NUM + _CN_MUL
_CN_BIG = "萬万億亿"
_CN_ALL = _CN_DIGITS + _CN_BIG

# Text that is explicitly not an amount: replaced by a space before scanning.
_MONTH = r"(?:0?[1-9]|1[0-2])"
_DAY = r"(?:0?[1-9]|[12]\d|3[01])"
_NOT_AMOUNT = re.compile(
    "|".join(
        [
            # 2026-10-31, 2026/10/31, 2026-10, 2026/10
            rf"(?<![\d,.])\d{{4}}[-/]{_MONTH}(?:[-/]{_DAY})?(?![\d,.]|[萬万億亿])",
            # 2026年10月31日, 2026年10月, 2026年
            r"(?<![\d,.])\d{4}年(?:\d{1,2}月(?:\d{1,2}日)?)?",
            # clause numbers: 第5條, 第 12 項, 第三章
            rf"第\s*[\d{_CN_DIGITS}]+\s*[條条項项款章節节號号]",
            # standards: IAS 1, IFRS 15, ASC 606, IAS 1.2
            r"\b(?:IAS|IFRS|IFRIC|SIC|ASC|ISA|SAS)\s*\d+(?:\.\d+)?",
            # document ids and system-issued codes with letters: JE-2026-10-0001, R2R-..., S-3003.
            # Not masked when a big-unit follows ("S-3003萬"): that stays an amount.
            r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+(?![A-Za-z0-9\-萬万億亿])(?!\s*[元圓圆塊块%])",
        ]
    ),
)

_NUM = r"\d+(?:,\d{3})*(?:\.\d+)?"
_CURRENCY = r"(?:NT\$|US\$|HK\$|NTD|TWD|USD|RMB|CNY|JPY|EUR|HKD|GBP|NT|[$¥€£￥])"
_UNIT_SUFFIX = (
    r"(?:元|圓|圆|塊|块|萬|万|億|亿|%|‰|百分點|NT\$|NTD|NT|TWD|USD|RMB|CNY|JPY|EUR|dollars?|yuan"
    r"|[千百仟佰拾]|(?:[kKmMbB]|million|billion|thousand)(?![A-Za-z]))"
)

_AMOUNT = re.compile(
    "|".join(
        [
            # currency symbol or code followed by a number
            rf"(?<![A-Za-z]){_CURRENCY}\s*{_NUM}",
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
            # two or more Chinese numeral characters followed by 元 圓 % 萬 億
            rf"[{_CN_ALL}](?:\s*[{_CN_ALL}])+\s*(?:元|圓|圆|塊|块|%|萬|万|億|亿)",
            # a single Chinese numeral followed by 萬 or 億 ("三億", "一萬")
            rf"[{_CN_DIGITS}]\s*[萬万億亿]",
            # a numeral followed by a multiplier, with or without a unit: 三百, 伍仟, 肆拾, 五千
            rf"[{_CN_NUM}]\s*[{_CN_MUL}]",
            # a single numeral followed by a currency word: 廿元, 一塊
            rf"[{_CN_NUM}]\s*(?:元|圓|圆|塊|块)",
        ]
    ),
)


def find_typed_amounts(text: str) -> list[str]:
    """Return the fragments of ``text`` that look like directly typed amounts (empty: none found)."""
    # NFKC folds full-width digits, letters, signs and the full-width percent to half-width.
    folded = unicodedata.normalize("NFKC", text)
    cleaned = _NOT_AMOUNT.sub(" ", folded)
    return [m.group(0).strip() for m in _AMOUNT.finditer(cleaned)]
