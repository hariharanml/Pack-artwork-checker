"""Deterministic packaging compliance rule engine (R1.1–R1.12, R2.1–R2.2, R3.1–R3.3)."""

from app.rules.engine import evaluate_artwork
from app.rules.models import ProductRecord, RuleFinding, ValidationOutput

__all__ = ["ProductRecord", "RuleFinding", "ValidationOutput", "evaluate_artwork"]
