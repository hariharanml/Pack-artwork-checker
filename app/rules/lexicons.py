"""Rule lexicons for claims (R3.2, R3.3) and section headings (R1.12, R2.2)."""

from __future__ import annotations

# R3.2: Medical / therapeutic words (never allowed unless verbatim in approved_claims).
BANNED_MEDICAL_TERMS: tuple[str, ...] = (
    "clinically proven",
    "treatment",
    "medicine",
    "disease",
    "prevent",
    "prevents",
    "cures",
    "cure",
    "treat",
    "treats",
    "heal",
    "heals",
)

# R3.3: Absolute / guarantee words (never allowed unless verbatim in approved_claims).
BANNED_ABSOLUTE_TERMS: tuple[str, ...] = (
    "instant results",
    "100%",
    "guaranteed",
    "guarantee",
    "permanent",
    "miracle",
)

# Canonical section headings checked for spelling (R2.2) and presence (R1.11, R1.12).
CANONICAL_HEADINGS: dict[str, str] = {
    "DIRECTIONS": "DIRECTIONS",
    "DIRECTIONS FOR USE": "DIRECTIONS FOR USE",
    "HOW TO USE": "HOW TO USE",
    "INGREDIENTS": "INGREDIENTS",
    "FULL INGREDIENTS": "FULL INGREDIENTS",
    "CAUTION": "CAUTION",
    "CAUTIONS": "CAUTIONS",
    "WARNING": "WARNING",
    "WARNINGS": "WARNINGS",
}

# Known panel header / brand tokens to exclude when identifying claim lines on front panel.
PANEL_TAG_WORDS: tuple[str, ...] = ("- front", "- back", "front", "back")
