"""Policy seam for auditory items entering the mind's experience.

AuditoryMindPolicy decides, for each batch of new auditory items, what is
held in the moment (shown on this experience) and what is kept for recall
(stored on the cortex auditory recall ring buffer).

The default, PassThroughAuditoryPolicy ("pass_through"), holds every new
item in the moment and sends every new item to recall. Nothing is filtered,
delayed, or summarized by the policy. Recall keeps only the newest
AUDITORY_RECALL_MAX_ITEMS items (a placeholder for Bob to set); hops and
gaps are stored and evicted alike.

Select another registered policy with
perception.live_auditory.mind_policy in the ReflexKernel config.
This module does not choose a carry or recall policy for the memory study.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Protocol


@dataclass
class AuditoryDecision:
    held: List[Dict[str, Any]] = field(default_factory=list)
    kept: List[Dict[str, Any]] = field(default_factory=list)


class AuditoryMindPolicy(Protocol):
    name: str

    def decide(self, items: List[Dict[str, Any]]) -> AuditoryDecision:
        """Split new auditory items into held-in-the-moment and kept-for-recall."""
        ...


class PassThroughAuditoryPolicy:
    name = "pass_through"

    def decide(self, items: List[Dict[str, Any]]) -> AuditoryDecision:
        batch = [dict(item) for item in items]
        return AuditoryDecision(held=list(batch), kept=list(batch))


_POLICIES: Dict[str, AuditoryMindPolicy] = {
    PassThroughAuditoryPolicy.name: PassThroughAuditoryPolicy(),
}


def register_auditory_mind_policy(policy: AuditoryMindPolicy) -> None:
    _POLICIES[policy.name] = policy


def auditory_mind_policy(name: str) -> AuditoryMindPolicy:
    try:
        return _POLICIES[name]
    except KeyError as exc:
        known = ", ".join(sorted(_POLICIES))
        raise KeyError(f"unknown auditory mind policy {name!r}; known: {known}") from exc
