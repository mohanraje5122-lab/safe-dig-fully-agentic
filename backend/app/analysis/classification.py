"""Rule-based document classification: keyword scores from the file name and the text.

Pure functions, used by the ``score_document_type`` MCP tool (analysis server) and the tests.
The Classifier agent's LLM reads this suggestion and makes the final decision.
"""
from __future__ import annotations

import re
from pathlib import Path

TYPES = ("LSBUD", "GAS", "ELECTRIC", "WATER")
OTHER = "OTHER"


def _hits(terms: list[str], text: str) -> int:
    count = 0
    for term in terms:
        pattern = rf"(?<![a-z]){re.escape(term)}(?![a-z])" if len(term) <= 3 else re.escape(term)
        count += bool(re.search(pattern, text))
    return count


def score_by_name(name: str, rules: dict) -> dict[str, int]:
    """Spaces replace separators, and CamelCase is split, so 'CadentGas' still reads as gas."""
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", Path(name).stem)
    clean = re.sub(r"[^a-z0-9]+", " ", spaced.lower())
    return {t: _hits(rules["filename"][t], clean) for t in TYPES}


def score_by_content(text: str, rules: dict) -> dict[str, int]:
    lowered = re.sub(r"\s+", " ", text.lower())
    return {t: _hits(rules["content"][t], lowered) for t in TYPES}


def definitive_type(text: str, rules: dict) -> tuple[str, float, str] | None:
    lowered = re.sub(r"\s+", " ", text.lower())
    for doc_type, phrases in rules.get("definitive", {}).items():
        if phrases and all(phrase in lowered for phrase in phrases):
            return doc_type, 0.99, "RULES_DEFINITIVE"
    return None


def decide(name_scores: dict[str, int], content_scores: dict[str, int]) -> tuple[str | None, float, str]:
    """Combine the two evidence sources. Returns (type, confidence, method)."""
    by_name = max(name_scores, key=name_scores.get) if any(name_scores.values()) else None
    by_content = max(content_scores, key=content_scores.get) if any(content_scores.values()) else None
    if by_name and by_content == by_name:
        return by_name, 0.97, "RULES_NAME_AND_CONTENT"
    if by_name and not by_content:
        return by_name, 0.75, "RULES_NAME"
    if by_name and by_content:
        # Content wins only with strong evidence. A generic word is not enough.
        if content_scores[by_content] >= 2:
            return by_content, 0.55, "RULES_CONFLICT_CONTENT"
        return by_name, 0.55, "RULES_CONFLICT_NAME"
    if by_content and content_scores[by_content] >= 2:
        return by_content, 0.8, "RULES_CONTENT"
    if by_content:
        return by_content, 0.5, "RULES_CONTENT_WEAK"
    return None, 0.0, "NONE"
