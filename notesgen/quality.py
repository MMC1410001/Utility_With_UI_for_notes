"""Choose the model for each lecture, and refuse light-model notes that fall short.

A smaller model may write a lecture's notes only when the lecture is short
enough (`light_max_words`) and the result passes `check()`. Anything that fails
is written again by the main model, so a lighter model can save time and cost
but never lowers the bar.

The thresholds below were measured on 176 lectures written by Opus (the
"Complete Agentic AI Bootcamp" run). Each floor is the 10th percentile of what
Opus produced for a transcript of that length, so a light result that clears it
is at least as complete as nine in ten Opus results.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

HEADINGS = ("Summary", "Cheat-sheet", "Recall", "Code walkthrough")

# Opus wrote between 5 and 10 recall pairs as asked, and never fewer than 6.
MIN_RECALL = 6

# (transcript words below, minimum note words per transcript word).
# Notes get relatively shorter as lectures get longer.
LENGTH_FLOORS = (
    (800, 0.54),
    (1500, 0.50),
    (2500, 0.33),
    (4000, 0.27),
    (10**9, 0.21),
)

# Code words per 1,000 transcript words. Opus never answered "no code" above
# 6.9, so a light model that does so above this is missing the code.
CODE_DENSITY = 7.0
_CODE = re.compile(
    r"\b(import|def|print|pip install|class|return|function|variable|parameter)\b",
    re.I,
)
_FENCE = re.compile(r"^```.*?^```", re.M | re.S)
_NO_CODE = "_No code in this lecture._"


@dataclass(frozen=True)
class Routing:
    """Which model writes a lecture. light_max_words 0 means always `model`."""

    model: str | None
    light_model: str | None = None
    light_max_words: int = 0

    def pick(self, words: int) -> str | None:
        if self.light_model and self.light_max_words and words <= self.light_max_words:
            return self.light_model
        return self.model

    def is_light(self, chosen: str | None) -> bool:
        return bool(self.light_model) and chosen == self.light_model != self.model


def check(notes: str, transcript_words: int, transcript: str) -> list[str]:
    """Reasons these notes fall short. An empty list means they pass."""
    problems: list[str] = []
    prose = _FENCE.sub("", notes)

    found = tuple(h.strip() for h in re.findall(r"^### (.+)$", prose, re.M))
    if found != HEADINGS:
        problems.append(f"headings {list(found)} instead of {list(HEADINGS)}")
    if re.search(r"^#{1,2} ", prose, re.M):
        problems.append("extra top-level heading")

    recall = len(re.findall(r"^\*\*Q:\*\*", notes, re.M))
    if recall < MIN_RECALL:
        problems.append(f"{recall} recall questions, need {MIN_RECALL}")

    floor = next(r for limit, r in LENGTH_FLOORS if transcript_words < limit)
    words = len(notes.split())
    if transcript_words and words < floor * transcript_words:
        problems.append(
            f"{words} words for a {transcript_words} word transcript, "
            f"need {int(floor * transcript_words)}"
        )

    walkthrough = notes.split("### Code walkthrough", 1)[-1]
    density = len(_CODE.findall(transcript)) * 1000 / max(1, transcript_words)
    if _NO_CODE in walkthrough and density > CODE_DENSITY:
        problems.append(f"says no code, but the transcript is code heavy ({density:.1f}/1000)")

    return problems
