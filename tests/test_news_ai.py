from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from ml.evaluate import evaluate
from ml.features import AI_NEWS, inputs, model, training_frame
from news_ai import classify as classify_mod
from news_ai.features import build_ai_features
from news_ai.keywords import classify_title
from news_ai.labels import HeadlineLabel, LabelBatch, PlayerMention, norm_name
from tests.test_ml import season


@pytest.mark.parametrize("title,expected", [
    ("Chiefs' Rashee Rice ruled out with knee injury", ("injury", "negative", "moderate")),
    ("Week 14 fantasy football rankings: top 50 sleepers", ("noise", "neutral", "none")),
    ("Bijan Robinson returns to practice", ("injury_return", "positive", "minor")),
    ("Jets bench Zach Wilson, name Tim Boyle starter", ("role_change", "negative", "moderate")),
    ("Christian McCaffrey placed on injured reserve, out for season", ("injury", "negative", "major")),
    ("NFL suspends DeAndre Hopkins six games", ("suspension", "negative", "moderate")),
])
def test_keyword_baseline(title, expected):
    assert classify_title(title) == expected


def test_norm_name_matches_dbt_macro():
    assert norm_name("Marvin Harrison Jr.") == "marvin harrison"
    assert norm_name("Ja'Marr  Chase") == "jamarr chase"
    assert norm_name("D.J. Moore") == "dj moore"
    assert norm_name(None) is None


class FakeModels:
    def __init__(self, batch, fail_first=False):
        self.batch, self.calls, self.fail_first = batch, [], fail_first

    def generate_content(self, model, contents, config):
        self.calls.append(contents)
        if self.fail_first and len(self.calls) == 1:
            raise RuntimeError("429 quota")
        return SimpleNamespace(parsed=self.batch, text=self.batch.model_dump_json())


def label(idx, event="injury", direction="negative", severity="moderate", players=()):
    return HeadlineLabel(idx=idx, event_type=event, direction=direction, severity=severity,
                         players=[PlayerMention(name=n, event_type=event, direction=direction,
                                                severity=severity) for n in players])


def test_classify_batch_aligns_by_idx_and_retries(monkeypatch):
    monkeypatch.setattr(classify_mod.time, "sleep", lambda s: None)
    batch = LabelBatch(labels=[label(2, "noise", "positive", "major"), label(0, players=["A B"]),
                               label(0, "performance"), label(7)])
    client = SimpleNamespace(models=FakeModels(batch, fail_first=True))
    out = classify_mod.classify_batch(["t0", "t1", "t2"], client=client)
    assert [o and o.event_type for o in out] == ["injury", None, "noise"]  # first idx wins, 7 ignored
    assert "[0] t0\n[1] t1\n[2] t2" in client.models.calls[-1]
    row = classify_mod.to_row("h2", "fact_headline", "t2", out[2])
    assert (row["direction"], row["severity"]) == ("neutral", "none")    # noise is always neutral/none
    assert classify_mod.to_row("h0", "fact_headline", "t0", out[0])["players"][0]["name"] == "A B"


def test_classify_skips_missing_labels():
    batch = LabelBatch(labels=[label(0)])
    client = SimpleNamespace(models=FakeModels(batch))
    heads = [{"headline_id": f"h{i}", "source_table": "fact_headline", "title": f"t{i}"} for i in range(3)]
    rows = [r for chunk in classify_mod.classify(heads, client=client, batch_size=2, workers=1) for r in chunk]
    assert [r["headline_id"] for r in rows] == ["h0", "h2"]


def frame_for_features():
    cutoff = pd.Timestamp("2026-11-20T17:00:00Z")
    return pd.DataFrame({
        "player_id": ["p1", "p2", "p3", "p4"], "game_id": ["g1"] * 4,
        "player_name_norm": ["marquise brown", "josh allen", "josh allen", "bijan robinson"],
        "prediction_cutoff": [cutoff] * 4, "news_coverage": ["full", "full", "full", "none"],
    })


def test_ai_features_window_nicknames_and_coverage():
    cutoff = pd.Timestamp("2026-11-20T17:00:00Z")
    labels = pd.DataFrame([
        # LLM resolved the nickname, so it matches even though the title says "Hollywood".
        {"published_at": cutoff - pd.Timedelta(days=1), "event_type": "injury",
         "players": [{"name": "Marquise Brown", "event_type": "injury", "direction": "negative",
                      "severity": "major"}]},
        {"published_at": cutoff - pd.Timedelta(days=2), "event_type": "noise",
         "players": [{"name": "Marquise Brown", "event_type": "noise", "direction": "neutral",
                      "severity": "none"}]},
        {"published_at": cutoff - pd.Timedelta(days=3), "event_type": "role_change",
         "players": [{"name": "Marquise Brown", "event_type": "role_change", "direction": "positive",
                      "severity": "minor"}]},
        # Outside the 7-day window and after the cutoff: ignored.
        {"published_at": cutoff - pd.Timedelta(days=8), "event_type": "injury",
         "players": [{"name": "Marquise Brown", "event_type": "injury", "direction": "negative",
                      "severity": "minor"}]},
        {"published_at": cutoff + pd.Timedelta(minutes=1), "event_type": "injury",
         "players": [{"name": "Marquise Brown", "event_type": "injury", "direction": "negative",
                      "severity": "minor"}]},
        # Ambiguous name (two players) and a not-covered game: no features.
        {"published_at": cutoff - pd.Timedelta(days=1), "event_type": "injury",
         "players": [{"name": "Josh Allen", "event_type": "injury", "direction": "negative",
                      "severity": "minor"},
                     {"name": "Bijan Robinson", "event_type": "injury_return", "direction": "positive",
                      "severity": "minor"}]},
    ])
    out, _ = build_ai_features(frame_for_features(), labels)
    brown = out.set_index("player_id").loc["p1"]
    assert brown.ai_headline_count == 3
    assert brown.ai_injury_negative == 1 and brown.ai_injury_severity_max == 3
    assert brown.ai_role_up == 1 and brown.ai_role_down == 0
    assert brown.ai_net_direction == 0          # +1 role, -1 injury, noise ignored
    assert brown.ai_noise_share == pytest.approx(1 / 3)
    allen = out.set_index("player_id").loc["p2"]
    assert allen.ai_headline_count == 0 and allen.ai_noise_share == 0
    assert out.set_index("player_id").loc["p4", AI_NEWS].isna().all()


def test_evaluate_compares_three_feature_sets():
    frame = season(covered=True, weeks=8)
    for i, column in enumerate(AI_NEWS):
        frame[column] = (frame.headline_count + i) % 3
    frame = training_frame(frame)
    default = evaluate(frame)
    assert set(default.predictions.feature_group) == {"stats", "news"}
    result = evaluate(frame, news_groups=("news", "ai_news"))
    groups = result.predictions.groupby("feature_group").algorithm.unique()
    assert set(groups.index) == {"stats", "news", "ai_news"}
    assert "rolling_mean" not in groups["ai_news"]
    assert ("covered", "ai_news") in result.selected
    pipeline = model("ridge", "ai_news").fit(inputs(frame, "ai_news"), frame.fantasy_points_ppr)
    assert np.isfinite(pipeline.predict(inputs(frame, "ai_news"))).all()
