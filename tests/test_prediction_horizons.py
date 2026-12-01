from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from ml import api, batch
from ml.config import FEATURE_VERSION
from ml.features import NEWS, STATS

AS_OF = datetime(2026, 10, 15, tzinfo=timezone.utc)
KEY = {"player_id": "p1", "game_id": "game1"}
DEPLOYMENT = SimpleNamespace(model_version="model1", artifact_uri="fixture")
HORIZONS = [("7d", timedelta(days=6)), ("24h", timedelta(hours=20)), ("1h", timedelta(minutes=58))]


def features(as_of=AS_OF, horizon="7d", remaining=timedelta(days=6)):
    return pd.DataFrame([{
        **{col: 1.0 for col in STATS},
        **{col: None for col in NEWS},
        **KEY, "season": 2026, "week": 6, "position": "RB", "team": "A", "opponent": "B",
        "as_of_timestamp": as_of, "kickoff_ts_utc": as_of + remaining,
        "latest_history_available_at": as_of - timedelta(hours=1),
        "latest_headline_published_at": as_of - timedelta(days=1),
        "latest_headline_ingested_at": as_of,
        "prediction_horizon": horizon, "news_coverage": "partial",
    }])


class ConstantModel:
    def __init__(self, value):
        self.value = value

    def predict(self, frame):
        return np.full(len(frame), self.value)


@pytest.fixture
def model(monkeypatch):
    bundle = {"feature_version": FEATURE_VERSION, "stats": ConstantModel(5), "news": ConstantModel(7)}
    monkeypatch.setattr(batch, "artifact", lambda uri: bundle)


@pytest.mark.parametrize(("horizon", "remaining"), HORIZONS)
def test_api_uses_live_as_of_and_labels_preliminary(monkeypatch, model, horizon, remaining):
    now = datetime.now(timezone.utc)
    frame = features(now, horizon, remaining)
    monkeypatch.setattr(api, "client", lambda: None)
    monkeypatch.setattr(api, "active_deployment", lambda _: DEPLOYMENT)
    monkeypatch.setattr(api, "upcoming", lambda _, keys: frame)
    http = TestClient(api.app)
    response = http.post("/predict", json={"player_games": [KEY]})
    assert response.status_code == 200
    [forecast] = response.json()
    assert forecast["prediction_horizon"] == horizon
    assert forecast["preliminary"] == (horizon != "1h")
    assert forecast["source"] == "live"
    assert forecast["as_of_timestamp"] == forecast["prediction_timestamp"]
    assert forecast["predicted_ppr"] == 5 and forecast["feature_group"] == "stats"


@pytest.mark.parametrize("field", batch.PROVENANCE)
def test_scoring_rejects_future_feature_provenance(model, field):
    frame = features()
    frame[field] = AS_OF + timedelta(microseconds=1)
    with pytest.raises(RuntimeError, match=field):
        batch.predictions(frame, DEPLOYMENT)


def test_fully_covered_features_can_use_news_model(model):
    frame = features()
    frame["news_coverage"] = "full"
    frame["headline_count"] = 1
    frame["espn_tag_count"] = 1
    frame["mean_match_confidence"] = 1.0
    [forecast] = batch.predictions(frame, DEPLOYMENT)
    assert (forecast["predicted_ppr"], forecast["feature_group"]) == (7, "news")


def test_live_scoring_rejects_duplicate_rows_and_kickoff(model):
    frame = features()
    with pytest.raises(RuntimeError, match="Duplicate"):
        batch.predictions(pd.concat([frame, frame]), DEPLOYMENT)
    frame["as_of_timestamp"] = frame.kickoff_ts_utc
    with pytest.raises(RuntimeError, match="kickoff"):
        batch.predictions(frame, DEPLOYMENT)


def test_live_request_cannot_supply_as_of_or_finish_after_kickoff(monkeypatch, model):
    frame = features(datetime.now(timezone.utc) - timedelta(hours=1), "1h", timedelta(minutes=30))
    monkeypatch.setattr(api, "client", lambda: None)
    monkeypatch.setattr(api, "active_deployment", lambda _: DEPLOYMENT)
    monkeypatch.setattr(api, "upcoming", lambda *_: frame)
    http = TestClient(api.app)
    assert http.post("/predict", json={"player_games": [KEY], "as_of_timestamp": AS_OF.isoformat()}).status_code == 422
    assert http.post("/predict", json={"player_games": [KEY]}).status_code == 409


def test_history_and_demo_replay_saved_scores_without_active_model(monkeypatch, model):
    original = batch.predictions(features(), DEPLOYMENT)[0]
    monkeypatch.setattr(api, "client", lambda: None)
    monkeypatch.setattr(api, "active_deployment", lambda *_: pytest.fail("Historical reads need no active model"))
    monkeypatch.setattr(api, "predictions", lambda *_: pytest.fail("Historical reads must not score again"))

    def stored(_, sql, **params):
        assert "prediction_history" in sql
        if params:
            assert params == KEY
        else:
            assert "kickoff_ts_utc <= current_timestamp()" in sql
        return [original]

    monkeypatch.setattr(api, "query", stored)
    http = TestClient(api.app)
    for endpoint, source in [("/predictions/game1/p1", "stored_snapshot"), ("/demo", "historical_replay")]:
        response = http.get(endpoint)
        assert response.status_code == 200
        [replay] = response.json()
        assert replay["source"] == source
        assert replay["model_version"] == original["model_version"]
        assert replay["prediction_timestamp"] == "2026-10-15T00:00:00Z"
        assert replay["predicted_ppr"] == original["predicted_ppr"]


def test_batch_records_empty_attempt_and_skips_when_nothing_is_due(monkeypatch, model):
    frame = features().assign(window_game_id="game1", window_horizon="7d",
                              window_as_of=AS_OF, window_kickoff=AS_OF + timedelta(days=6))
    empty = frame.assign(player_id=None)
    monkeypatch.setattr(batch, "active_deployment", lambda _: DEPLOYMENT)
    batches = iter([empty, frame.iloc[0:0]])
    monkeypatch.setattr(batch, "due_features", lambda _: next(batches))
    submissions = []

    def write(_, windows, output):
        submissions.append((windows, output))
        return SimpleNamespace(inserted=0, attempted_windows=1)
    monkeypatch.setattr(batch, "write_batch", write)
    batch.batch(None)
    batch.batch(None)
    assert len(submissions) == 1
    assert submissions[0][0][0]["horizon"] == "7d"
    assert submissions[0][1] == []


def test_demo_uses_stored_upcoming_snapshot_until_past_history_exists(monkeypatch, model):
    original = batch.predictions(features(), DEPLOYMENT)[0]
    attempts = iter([[], [original]])
    monkeypatch.setattr(api, "saved_predictions", lambda **_: next(attempts))
    response = TestClient(api.app).get("/demo")
    assert response.status_code == 200
    assert response.json()[0]["source"] == "stored_snapshot"


def test_scoring_rejects_features_outside_seven_days(model):
    frame = features(remaining=timedelta(days=7, microseconds=1))
    with pytest.raises(RuntimeError, match="seven-day window"):
        batch.predictions(frame, DEPLOYMENT)
