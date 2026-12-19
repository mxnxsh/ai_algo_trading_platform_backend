"""Company-name / symbol extraction from news text."""
from __future__ import annotations

import re
from dataclasses import dataclass

_SUFFIX = re.compile(r"\b(limited|ltd\.?|ltd|inc\.?|corporation|corp\.?)\b", re.I)


@dataclass
class StockAlias:
    symbol: str
    name: str
    aliases: list[str]


def _norm(s: str) -> str:
    s = _SUFFIX.sub("", s.lower())
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9&\s]", " ", s)).strip()


class SymbolMapper:
    def __init__(self, stocks: list[StockAlias]):
        self.patterns: list[tuple[str, re.Pattern]] = []
        for st in stocks:
            terms = {_norm(st.name)} | {_norm(a) for a in (st.aliases or [])}
            terms = {t for t in terms if len(t) >= 3}
            alts = "|".join(sorted((re.escape(t) for t in terms), key=len, reverse=True))
            if alts:
                self.patterns.append((st.symbol, re.compile(rf"(?<![a-z0-9])({alts})(?![a-z0-9])")))
            # exact ticker in upper case in the raw text (e.g. "RELIANCE", "NSE: INFY")
            self.patterns.append((st.symbol, re.compile(rf"(?<![A-Z0-9])(?:NSE:\s*)?{re.escape(st.symbol)}(?![A-Z0-9])")))

    def extract(self, text: str, hinted: list[str] | None = None) -> list[str]:
        found: list[str] = []
        norm = _norm(text)
        for sym, pat in self.patterns:
            target = text if pat.pattern.startswith("(?<![A-Z0-9])") else norm
            if sym not in found and pat.search(target):
                found.append(sym)
        for h in hinted or []:
            h = h.upper().replace(".NS", "")
            if h not in found and any(h == s for s, _ in self.patterns):
                found.append(h)
        return found
