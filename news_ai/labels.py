"""Label vocabulary for AI headline classification, shared by the LLM, the keyword
baseline, the validation script and the feature builders."""
import re
from typing import Literal

from pydantic import BaseModel, Field

PROMPT_VERSION = "v1"

EVENT_TYPES = (
    "injury",            # new or worsening injury, injury designation, missed practice
    "injury_return",     # cleared, activated, back at practice, off the injury report
    "role_change",       # depth chart, starter named, benched, snap/target share up or down
    "transaction",       # trade, signing, release, waiver claim, practice squad move
    "suspension",
    "coaching_scheme",   # coach/coordinator hire or fire, play-calling, scheme change
    "performance",       # praise, hype, criticism, stat lines, records
    "off_field",         # legal, personal, contract disputes, community
    "noise",             # rankings, start/sit lists, sleepers, picks, odds, generic team news
)
DIRECTIONS = ("positive", "negative", "neutral")
SEVERITIES = ("none", "minor", "moderate", "major")
SEVERITY_SCORE = {s: i for i, s in enumerate(SEVERITIES)}

EventType = Literal[EVENT_TYPES]
Direction = Literal[DIRECTIONS]
Severity = Literal[SEVERITIES]


class PlayerMention(BaseModel):
    name: str = Field(description="Player's full common name as listed on NFL rosters, "
                                  "e.g. 'Marquise Brown' for 'Hollywood Brown'.")
    team: str | None = Field(default=None, description="Team abbreviation if known, e.g. 'KC'.")
    event_type: EventType = Field(description="What this headline says about THIS player.")
    direction: Direction = Field(description="Effect on this player's fantasy points in the "
                                             "next game.")
    severity: Severity


class HeadlineLabel(BaseModel):
    idx: int = Field(description="The [n] number of the headline being labelled.")
    event_type: EventType = Field(description="Main type of news in the headline.")
    direction: Direction = Field(description="Effect on the main player's fantasy outlook.")
    severity: Severity
    players: list[PlayerMention] = Field(default_factory=list,
                                         description="NFL players the headline is about.")


class LabelBatch(BaseModel):
    labels: list[HeadlineLabel]


def norm_name(name):
    """Python twin of the dbt macro norm_name: lowercase, drop . and ', drop Jr/Sr/II/III/IV."""
    if not isinstance(name, str):
        return None
    name = re.sub(r"[.'’]", "", name.lower()).strip()
    name = re.sub(r"\s+", " ", name)
    return re.sub(r"\s+(jr|sr|ii|iii|iv)$", "", name) or None
