"""Rule-based event classification and impact scoring."""
from __future__ import annotations

import re

CATEGORIES: list[tuple[str, list[str], float]] = [
    # (category, keyword patterns, base impact)
    ("earnings", [r"\bresults?\b", r"\bq[1-4]\b", r"\bquarter(ly)?\b", r"\bearnings\b", r"\bnet profit\b",
                  r"\bebitda\b", r"\brevenue\b", r"financial results"], 0.7),
    ("mergers_acquisitions", [r"\bacqui(re|res|sition)\b", r"\bmerger\b", r"\bamalgamation\b", r"\bstake\b",
                              r"\bdemerger\b", r"\btakeover\b", r"\bopen offer\b"], 0.75),
    ("regulatory", [r"\bsebi\b", r"\brbi\b", r"\bshow[- ]cause\b", r"\bregulator\b", r"\bcompliance\b",
                    r"\bpenalty\b", r"\bnclt\b", r"\bcci\b", r"\blicen[cs]e\b"], 0.7),
    ("litigation", [r"\blawsuit\b", r"\bcourt\b", r"\blitigation\b", r"\bfraud\b", r"\braid\b", r"\bprobe\b",
                    r"\barbitration\b", r"\binvestigation\b"], 0.75),
    ("management_change", [r"\bresign", r"\bappoint", r"\bceo\b", r"\bmd\b", r"\bcfo\b", r"\bdirector\b",
                           r"\bchairman\b", r"\bkey managerial\b"], 0.5),
    ("order_win", [r"\border(s)? (win|worth|from|received)\b", r"\bbags?\b", r"\bsecures?\b", r"\bcontract\b",
                   r"\bletter of award\b", r"\bloa\b"], 0.55),
    ("macroeconomic", [r"\binflation\b", r"\bcpi\b", r"\bgdp\b", r"\brepo rate\b", r"\bmonetary policy\b",
                       r"\bfed\b", r"\bbudget\b", r"\bfii\b", r"\bcrude\b", r"\brupee\b"], 0.6),
    ("sector", [r"\bsector\b", r"\bindustry\b", r"\bpeers\b", r"\bauto sales\b", r"\bbanking stocks\b"], 0.4),
    ("corporate_announcement", [r"\bboard meeting\b", r"\bdividend\b", r"\bbonus\b", r"\bsplit\b",
                                r"\bbuyback\b", r"\brecord date\b", r"\bagm\b", r"\bdisclosure\b",
                                r"\bintimation\b", r"\bregulation 30\b", r"\binvestor meet\b"], 0.35),
]
SEVERE = [r"\bfraud\b", r"\bdefault\b", r"\binsolvency\b", r"\bbankruptcy\b", r"\braid\b", r"\bsuspend",
          r"\bban\b", r"\bresigns?\b.*\b(ceo|md|cfo|auditor)\b", r"\bauditor\b.*\bresign"]
ROUTINE = [r"\btrading window\b", r"\bcertificate\b", r"\bnewspaper (publication|advertisement)\b",
           r"\bloss of share certificate", r"\bcompliance certificate\b", r"\binvestor meet\b",
           r"\banalysts?/institutional\b", r"\bcopy of newspaper\b"]


def classify(text: str) -> str:
    t = text.lower()
    best, best_hits = "other", 0
    for cat, pats, _ in CATEGORIES:
        hits = sum(1 for p in pats if re.search(p, t))
        if hits > best_hits:
            best, best_hits = cat, hits
    return best


def impact_score(text: str, category: str, sentiment: str, sentiment_conf: float) -> float:
    t = text.lower()
    base = next((b for c, _, b in CATEGORIES if c == category), 0.2)
    if any(re.search(p, t) for p in ROUTINE):
        base = min(base, 0.15)
    if any(re.search(p, t) for p in SEVERE):
        base = max(base, 0.9)
    adj = 0.1 * sentiment_conf if sentiment != "neutral" else -0.05
    return round(max(0.0, min(1.0, base + adj)), 3)
