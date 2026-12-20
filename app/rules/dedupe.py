"""Root-cause + span deduplication and rule_ids merging."""

from __future__ import annotations

from app.rules.models import RuleFinding, _rule_sort_key, format_detail

_STATUS_PRIORITY = {"FAIL": 2, "REVIEW_REQUIRED": 1, "PASS": 0}


def deduplicate_findings(findings: list[RuleFinding]) -> list[RuleFinding]:
    """Deduplicate findings by (panel, span_key, root_cause) while preserving distinct locations.

    - Same span + same root cause -> merge into one finding with unioned rule_ids and
      regenerated detail string citing every rule ID.
    - Same word in two distinct spans (e.g. front product name vs back ingredient list)
      -> kept as separate findings because panel/span_key differ.
    - Claim phrase violating R3.1 + R3.2/R3.3 -> already emitted merged in r3_claims.py;
      this pass also safely merges any duplicates produced across rule families.
    """
    merged: dict[str, RuleFinding] = {}
    order: list[str] = []

    for finding in findings:
        key = finding.compute_dedupe_key()
        finding.dedupe_key = key

        if key not in merged:
            merged[key] = finding
            order.append(key)
            continue

        existing = merged[key]
        # Union rule_ids deterministically.
        combined_rules = sorted(set(existing.rule_ids) | set(finding.rule_ids), key=_rule_sort_key)
        existing.rule_ids = combined_rules

        # Escalate review_status if new finding is higher severity.
        if _STATUS_PRIORITY.get(finding.review_status, 0) > _STATUS_PRIORITY.get(existing.review_status, 0):
            existing.review_status = finding.review_status
            existing.error_type = finding.error_type

        # Combine evidence messages if distinct.
        if finding.message and finding.message not in existing.message:
            existing.message = f"{existing.message}; {finding.message}"

        existing.detail = format_detail(existing.rule_ids, existing.message)
        existing.dedupe_key = existing.compute_dedupe_key()

    return [merged[k] for k in order]
