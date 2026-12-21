"""Financial sentiment. FinBERT (ProsusAI/finbert) when transformers+torch are installed, otherwise a
small hand-written financial lexicon. The model name is stored with every score so the two are
never confused in analysis."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

log = logging.getLogger(__name__)

POSITIVE = {
    "beat", "beats", "surge", "surges", "jump", "jumps", "soar", "record", "profit", "growth", "upgrade",
    "upgraded", "wins", "win", "won", "bags", "secures", "order", "orders", "approval", "approved", "expansion",
    "raises", "rally", "outperform", "strong", "higher", "rise", "rises", "gain", "gains", "dividend", "buyback",
    "bonus", "acquires", "partnership", "launch", "launches", "robust", "positive", "boost", "boosts",
}
NEGATIVE = {
    "miss", "misses", "fall", "falls", "plunge", "plunges", "drop", "drops", "loss", "losses", "decline",
    "declines", "downgrade", "downgraded", "penalty", "fine", "fined", "probe", "raid", "raids", "fraud",
    "default", "defaults", "resigns", "resignation", "lawsuit", "litigation", "ban", "banned", "weak", "lower",
    "slump", "cut", "cuts", "warning", "show-cause", "notice", "suspension", "suspended", "pledge", "insolvency",
    "bankruptcy", "investigation", "delay", "delayed", "recall", "strike", "shutdown", "negative", "concern",
}
NEGATORS = {"not", "no", "never", "without"}
_TOKEN = re.compile(r"[a-z][a-z\-]+")


@dataclass
class SentimentResult:
    label: str          # positive | negative | neutral
    confidence: float   # 0..1
    model: str


def lexicon_sentiment(text: str) -> SentimentResult:
    toks = _TOKEN.findall(text.lower())
    score = 0
    hits = 0
    for i, t in enumerate(toks):
        s = 1 if t in POSITIVE else -1 if t in NEGATIVE else 0
        if s and i > 0 and toks[i - 1] in NEGATORS:
            s = -s
        if s:
            hits += 1
            score += s
    if hits == 0 or score == 0:
        return SentimentResult("neutral", 0.5 if hits == 0 else 0.4, "lexicon-v1")
    conf = min(0.85, 0.5 + 0.1 * abs(score) + 0.05 * hits)  # capped: lexicons are crude
    return SentimentResult("positive" if score > 0 else "negative", round(conf, 3), "lexicon-v1")


class SentimentAnalyzer:
    def __init__(self, use_finbert: bool = True, model_id: str = "ProsusAI/finbert"):
        self._pipe = None
        self.model_name = "lexicon-v1"
        self.finbert_error: str | None = None
        if use_finbert:
            try:
                from transformers import pipeline  # type: ignore

                self._pipe = pipeline("text-classification", model=model_id, truncation=True)
                self.model_name = model_id
            except Exception as e:  # not installed or no model download
                self.finbert_error = type(e).__name__
                log.info("FinBERT unavailable (%s); using lexicon fallback", self.finbert_error)

    def analyze(self, text: str) -> SentimentResult:
        if self._pipe is not None:
            try:
                r = self._pipe(text[:2000])[0]
                return SentimentResult(r["label"].lower(), float(r["score"]), self.model_name)
            except Exception as e:  # pragma: no cover - model runtime errors
                log.warning("FinBERT inference failed: %s", e)
        return lexicon_sentiment(text)
