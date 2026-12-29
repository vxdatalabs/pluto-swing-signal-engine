"""Dataclasses for the Wyckoff Chart Labeler pipeline.

v2: a chart can contain more than one Wyckoff structure in sequence (a resolved prior
range followed by a new one still forming). `AnalysisResult.structures` is always a
non-empty list, ordered chronologically (oldest first); the LAST entry is the current /
most trade-relevant read and is exposed via the `.current` convenience property.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Optional

STRUCTURE_TYPES = {"accumulation", "re_accumulation", "distribution", "re_distribution", "undefined"}
CONFIDENCE_LEVELS = {"low", "medium", "high"}
PHASES = {"A", "B", "C", "D", "E", "unclear"}
STRUCTURE_STATUS = {"resolved", "forming"}

EVENT_TYPES = {
    "buying_climax", "selling_climax", "automatic_reaction", "automatic_rally",
    "secondary_test", "spring", "shakeout", "ut", "utad", "sos", "sow", "lps", "lpsy",
    "preliminary_support", "preliminary_supply",
}

# Short labels used on the annotated chart
EVENT_ABBREV = {
    "preliminary_support": "PS", "preliminary_supply": "PSY",
    "selling_climax": "SC", "buying_climax": "BC",
    "automatic_rally": "AR", "automatic_reaction": "AR",
    "secondary_test": "ST", "spring": "Spring", "shakeout": "Shakeout",
    "ut": "UT", "utad": "UTAD", "sos": "SOS", "sow": "SOW", "lps": "LPS", "lpsy": "LPSY",
}


@dataclass
class Event:
    event_type: str
    approx_price: float
    approx_position_description: str
    confidence: str
    reasoning: str
    # Optional extras the prompt asks for so overlay can place markers horizontally.
    approx_date: Optional[str] = None            # "YYYY-MM-DD" if the model can read it
    approx_x_fraction: Optional[float] = None    # 0.0 = left edge of plot, 1.0 = right edge
    # Filled in by validation / overlay
    flags: list[str] = field(default_factory=list)
    pixel_x: Optional[int] = None
    pixel_y: Optional[int] = None

    @property
    def label(self) -> str:
        return EVENT_ABBREV.get(self.event_type, self.event_type.upper())


@dataclass
class RangeBoundaries:
    resistance_price: Optional[float]
    support_price: Optional[float]


@dataclass
class Structure:
    """One Wyckoff trading-range read. Almost every chart has exactly one; a second
    (or third) entry only appears when a prior range genuinely resolved and a new,
    separate range has formed since."""
    structure_type: str
    structure_confidence: str
    current_phase: str
    range_boundaries: RangeBoundaries
    events: list[Event] = field(default_factory=list)
    status: str = "forming"                 # "resolved" | "forming" — only the last one is normally "forming"
    sequence_note: Optional[str] = None      # why this is separate from the next structure, if any


@dataclass
class AnalysisResult:
    structures: list[Structure]
    summary: str
    uncertainty_notes: str
    # Metadata
    symbol: Optional[str] = None
    visible_date_range: Optional[str] = None
    model: Optional[str] = None
    source_image: Optional[str] = None
    timestamp: Optional[str] = None
    validation_warnings: list[str] = field(default_factory=list)
    dropped_events: list[Event] = field(default_factory=list)

    @property
    def current(self) -> Structure:
        """The most recent / trade-relevant structure — always the last in sequence."""
        return self.structures[-1]

    @property
    def events(self) -> list[Event]:
        """All events across all structures, in chronological structure order. Convenience
        for code (logging, CLI) that doesn't need to distinguish which structure an event
        belongs to."""
        out: list[Event] = []
        for s in self.structures:
            out.extend(s.events)
        return out

    def to_dict(self) -> dict:
        return asdict(self)
