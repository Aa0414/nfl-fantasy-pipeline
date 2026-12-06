"""Player-game features from AI headline labels (pandas version, used by the experiment;
the dbt model int_player_news_signals will compute the same columns in production).

For each player-game: headlines published in the 7 days before the prediction cutoff whose
LLM label names the player. Players are matched by the LLM's canonical name, normalized
the same way as dim_player.name_norm, so nicknames ("Hollywood Brown") still match.
"""
import numpy as np
import pandas as pd

from ml.features import AI_NEWS, KEYS
from news_ai.labels import SEVERITY_SCORE, norm_name

LOOKBACK = pd.Timedelta(days=7)


def player_mentions(labels):
    """One row per (headline, player) from label rows with a `players` list.
    labels: DataFrame with published_at, event_type and players (list of dicts)."""
    rows = []
    for published_at, headline_event, players in labels[["published_at", "event_type", "players"]].itertuples(index=False):
        for p in players if players is not None else []:
            name = norm_name(p.get("name"))
            if name:
                rows.append({"name_norm": name, "published_at": published_at,
                             "headline_event": headline_event,
                             "event_type": p.get("event_type") or headline_event,
                             "direction": p.get("direction") or "neutral",
                             "severity": p.get("severity") or "none"})
    columns = ["name_norm", "published_at", "headline_event", "event_type", "direction", "severity"]
    out = pd.DataFrame(rows, columns=columns)
    out["published_at"] = pd.to_datetime(out.published_at, utc=True)
    # The same story can be listed twice for one player; count it once.
    return out.drop_duplicates()


def signals(mentions):
    """Per-mention indicator columns that are summed into features."""
    m = mentions
    neg, pos = m.direction.eq("negative"), m.direction.eq("positive")
    noise = m.event_type.eq("noise") | m.headline_event.eq("noise")
    severity = m.severity.map(SEVERITY_SCORE).fillna(0)
    return pd.DataFrame({
        "ai_headline_count": 1.0,
        "ai_injury_negative": (m.event_type.eq("injury") & neg).astype(float),
        "ai_injury_severity_max": np.where(m.event_type.isin(["injury", "suspension"]) & neg, severity, 0.0),
        "ai_return_count": m.event_type.eq("injury_return").astype(float),
        "ai_role_up": (m.event_type.isin(["role_change", "transaction"]) & pos).astype(float),
        "ai_role_down": ((m.event_type.isin(["role_change", "transaction"]) & neg)
                         | m.event_type.eq("suspension")).astype(float),
        "ai_net_direction": np.where(noise, 0.0, pos.astype(float) - neg.astype(float)),
        "ai_noise_count": noise.astype(float),
    }, index=m.index)


def build_ai_features(frame, labels):
    """Adds AI_NEWS columns to `frame` (needs KEYS, player_name_norm, prediction_cutoff,
    news_coverage). Features are null unless news_coverage == 'full', like the count features."""
    frame = frame.copy()
    mentions = player_mentions(labels)
    owners = frame.groupby("player_name_norm").player_id.nunique()
    unique_names = set(owners.index[owners.eq(1)])
    mentions = mentions.loc[mentions.name_norm.isin(unique_names)]

    keys = frame[KEYS + ["player_name_norm", "prediction_cutoff"]]
    joined = keys.merge(mentions, left_on="player_name_norm", right_on="name_norm", how="inner")
    cutoff = pd.to_datetime(joined.prediction_cutoff, utc=True)
    joined = joined.loc[(joined.published_at < cutoff) & (joined.published_at >= cutoff - LOOKBACK)]
    joined = pd.concat([joined[KEYS], signals(joined)], axis=1)

    agg = {c: "sum" for c in joined.columns if c not in KEYS}
    agg["ai_injury_severity_max"] = "max"
    per_game = joined.groupby(KEYS).agg(agg)
    per_game["ai_noise_share"] = per_game.ai_noise_count / per_game.ai_headline_count
    per_game = per_game.drop(columns="ai_noise_count")

    frame = frame.drop(columns=[c for c in AI_NEWS if c in frame]).merge(per_game, on=KEYS, how="left")
    covered = frame.news_coverage.eq("full")
    for column in AI_NEWS:
        frame[column] = np.where(covered, frame[column].fillna(0.0), np.nan)
    return frame, mentions
