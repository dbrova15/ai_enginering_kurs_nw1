"""Вибір підтверджених редакцій за датою чинності виданих уривків."""

from collections import defaultdict
from datetime import date

from hardware_agent.tools.contracts import Evidence


def revision_hints(evidence: list[Evidence], as_of: date) -> list[dict]:
    """Групує видані уривки й знаходить чинну та попередню редакції."""
    groups = defaultdict(dict)
    for hit in evidence:
        card = hit.source
        if card.document_family:
            groups[card.document_family].setdefault(card.source_id, hit)
    return [_resolve(family, list(hits.values()), as_of) for family, hits in groups.items()
            if any(hit.source.effective_from for hit in hits.values())]


def _resolve(family: str, hits: list[Evidence], as_of: date) -> dict:
    """Повертає узгоджені ID або ознаку невизначеності на задану дату."""
    dated = [hit for hit in hits if hit.source.effective_from]
    base = {"family": family, "chunk_ids": [hit.chunk_id for hit in hits]}
    if len(dated) != len(hits):
        return {**base, "status": "unknown_effective_date"}
    eligible = sorted((hit for hit in dated if hit.source.effective_from <= as_of.isoformat()),
                      key=lambda hit: hit.source.effective_from, reverse=True)
    if not eligible or (len(eligible) > 1 and
                        eligible[0].source.effective_from == eligible[1].source.effective_from):
        return {**base, "status": "ambiguous_or_not_effective"}
    return {**base, "status": "effective", "current_chunk_id": eligible[0].chunk_id,
            "previous_chunk_id": eligible[1].chunk_id if len(eligible) > 1 else None}
