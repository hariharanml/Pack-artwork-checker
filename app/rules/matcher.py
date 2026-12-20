"""Deterministic product-master matching without hardcoding artwork IDs."""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from app.extraction.models import ExtractionResult
from app.rules.models import ProductRecord


@dataclass(frozen=True)
class ProductMatchResult:
    product: ProductRecord | None
    status: str  # "matched" | "ambiguous" | "unmatched"
    score: float
    candidates: list[str]


def _score_product(product: ProductRecord, lower_text: str, text_tokens: list[str]) -> float:
    text_token_set = set(text_tokens)
    name_lower = " ".join(product.product_name.lower().split())
    if name_lower and name_lower in lower_text:
        return 2.0 + len(name_lower) / 100.0

    tokens = [t for t in re.findall(r"[a-z0-9%]+", name_lower) if len(t) > 1]
    if not tokens:
        return 0.0

    total = 0.0
    for tok in tokens:
        if tok in text_token_set:
            total += 1.0
        else:
            best_ratio = max(
                (SequenceMatcher(None, tok, cand).ratio() for cand in text_tokens if len(cand) >= 3),
                default=0.0,
            )
            if best_ratio >= 0.80:
                total += best_ratio
    ratio = total / len(tokens)
    variant_lower = " ".join((product.variant or "").lower().split())
    bonus = 0.15 if variant_lower and variant_lower in lower_text else 0.0
    return ratio + bonus if ratio >= 0.65 else 0.0


def match_product(extraction: ExtractionResult, products: list[ProductRecord]) -> ProductMatchResult:
    """Match an ExtractionResult to a ProductRecord.

    Returns status='ambiguous' if the top two candidates tie within epsilon,
    or 'unmatched' if nothing clears the minimum threshold. Never guesses.
    """
    if not products:
        return ProductMatchResult(product=None, status="unmatched", score=0.0, candidates=[])

    front_text = extraction.full_text("front")
    target_text = front_text if front_text.strip() else extraction.full_text()
    lower_text = " ".join(target_text.lower().split())
    text_tokens = re.findall(r"[a-z0-9%]+", lower_text)

    scored: list[tuple[float, ProductRecord]] = []
    for prod in products:
        s = _score_product(prod, lower_text, text_tokens)
        if s > 0.0:
            scored.append((s, prod))

    if not scored:
        return ProductMatchResult(product=None, status="unmatched", score=0.0, candidates=[])

    scored.sort(key=lambda item: item[0], reverse=True)
    top_score, top_prod = scored[0]

    if len(scored) >= 2 and abs(top_score - scored[1][0]) < 0.05:
        tied = [p.product_code for s, p in scored if abs(top_score - s) < 0.05]
        return ProductMatchResult(product=None, status="ambiguous", score=top_score, candidates=tied)

    return ProductMatchResult(product=top_prod, status="matched", score=top_score, candidates=[top_prod.product_code])
