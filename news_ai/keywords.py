"""Keyword baseline: the simple rules the LLM has to beat in the validation report."""
import re

# Checked in order; the first rule that matches decides the event type.
RULES = [
    ("noise", r"\b(rankings?|ranks|start[ /-]sit|sleepers?|waiver wire|waiver (adds|pickups|targets)|"
              r"pickups?|mock draft|best bets|odds|picks?|predictions?|power rankings|top \d+|dfs|props?|"
              r"lineup|busts?|stash|trade (targets|value)|fantasy (football )?(advice|week \d+))\b"),
    ("injury_return", r"\b(returns?|returning|returned) (to|from|at)\b|\b(activated|cleared|reinstated|"
                      r"back at practice|full practice|full participant|off (the )?injury report|"
                      r"designated to return|expected to play|will play|set to return)\b"),
    ("suspension", r"\bsuspen(ds?|ded|sion)\b"),
    ("injury", r"\b(injur(y|ies|ed)|hamstring|ankle|knee|concussion|acl|mcl|achilles|groin|shoulder|"
               r"calf|quad|foot|hip|back spasms|ruled out|questionable|doubtful|limited|dnp|"
               r"did not practice|out (for|vs\.?|against|this week|indefinitely)|ir|"
               r"injured reserve|surgery|sidelined|carted off|hurt|miss(es|ing)?)\b"),
    ("transaction", r"\b(trade[sd]?|trading|sign(s|ed|ing)?|re-sign(s|ed)?|releas(e|es|ed)|waive[sd]?|"
                    r"claim(s|ed)?|practice squad|extension|cut[s]?|acquire[sd]?|free agent)\b"),
    ("role_change", r"\b(starter|starting|to start|will start|named (the )?starter|bench(ed|ing)?|"
                    r"depth chart|promoted|demoted|takes? over|lead back|rb1|wr1|qb1|snap(s| share)|"
                    r"workload|backup|replace[sd]?|first-team)\b"),
    ("coaching_scheme", r"\b(coach(es|ing)?|coordinator|play-?call(er|ing)|fired|hire[sd]?|scheme|"
                        r"\boc\b|\bdc\b)\b"),
    ("off_field", r"\b(arrest(ed)?|lawsuit|charged|police|court|holdout|personal reasons|foundation|"
                  r"off-field|domestic|dui)\b"),
    ("performance", r"\b(touchdowns?|tds?|yards|record|career-high|dominant|dominates|struggles?|"
                    r"struggling|breakout|breaks out|explodes|shines|stars|praise[sd]?|hype|"
                    r"big game|best game|fumbles?|interceptions?|ints?)\b"),
]
NEGATIVE = r"\b(bench(ed)?|demoted|backup|struggl\w*|fumbles?|interceptions?|ints?|lose[s]?|loses|" \
           r"released|waived|cut|fired|arrest(ed)?|charged)\b"
MAJOR = r"\b(season|acl|achilles|torn|tears|ir|injured reserve|surgery|multiple weeks|several weeks|" \
        r"traded|indefinitely)\b"
MODERATE = r"\b(ruled out|out (for|vs\.?|against|this week)|doubtful|miss(es|ing)?|week-to-week|" \
           r"named (the )?starter|starter|will start|bench(ed|es)?|suspen\w+)\b"
MINOR = r"\b(questionable|limited|day-to-day|dnp|did not practice|game-time)\b"

_COMPILED = [(event, re.compile(pattern, re.I)) for event, pattern in RULES]


def classify_title(title):
    """Returns (event_type, direction, severity) for one headline."""
    text = title or ""
    event = next((e for e, rx in _COMPILED if rx.search(text)), "noise")
    if event == "noise":
        return event, "neutral", "none"
    negative = re.search(NEGATIVE, text, re.I) is not None
    direction = {
        "injury": "negative", "suspension": "negative", "off_field": "negative",
        "injury_return": "positive", "transaction": "neutral", "coaching_scheme": "neutral",
        "role_change": "negative" if negative else "positive",
        "performance": "negative" if negative else "positive",
    }[event]
    if re.search(MAJOR, text, re.I):
        severity = "major"
    elif re.search(MODERATE, text, re.I):
        severity = "moderate"
    elif re.search(MINOR, text, re.I) or event in ("injury", "role_change", "injury_return"):
        severity = "minor"
    else:
        severity = "minor" if event != "performance" else "none"
    return event, direction, severity
