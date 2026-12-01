from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from ml import api
from ml.config import FEATURE_VERSION
from ml.evaluate import evaluate, temporal_folds
from ml.features import NEWS, STATS, TARGET, inputs, model, training_frame
from ml.predict import load_artifact, score
from ml.train import promotion_decision, train


def season(covered=False, weeks=8):
    rows = []
    for week in range(1, weeks + 1):
        cutoff = pd.Timestamp("2026-09-01T16:00:00Z") + pd.Timedelta(weeks=week)
        for i in range(28):
            count = (i + 3 * week) % 7
            rows.append({
                **{feature: float(i % 10 + 1) for feature in STATS},
                "player_id": f"p{i}", "game_id": f"g{week}", "season": 2026, "week": week,
                "position": ["QB", "RB", "WR", "TE"][i % 4], "team": f"t{i % 2}",
                "opponent": f"t{1 - i % 2}", "is_home": i % 2,
                "prediction_cutoff": cutoff, "label_available_at": cutoff + pd.Timedelta(hours=9),
                "fantasy_points_ppr": float(i % 10 + count + 1),
                "news_coverage": "full" if covered else "partial",
                "headline_count": count if covered else None, "espn_tag_count": count if covered else None,
                "mean_match_confidence": 1.0 if count and covered else None,
            })
    return pd.DataFrame(rows)


def test_temporal_split_excludes_late_prior_labels():
    frame = season(weeks=3)
    frame.loc[0, "label_available_at"] = frame.prediction_cutoff.max() + pd.Timedelta(hours=1)
    week, past, future = list(temporal_folds(training_frame(frame)))[-1]
    assert week == 202603
    assert past.week.max() < future.week.min()
    assert past.label_available_at.max() <= future.prediction_cutoff.min()
    assert not ((past.game_id == "g1") & (past.player_id == "p0")).any()


def test_model_comparison_uses_paired_keys_and_distinct_holdout():
    evaluation = evaluate(training_frame(season(covered=True)))
    paired = evaluation.predictions.query("cohort == 'covered' and algorithm == 'ridge'")
    stats = paired.query("feature_group == 'stats'")
    news = paired.query("feature_group == 'news'")
    pd.testing.assert_frame_equal(
        stats[["player_id", "game_id", "stage"]].reset_index(drop=True),
        news[["player_id", "game_id", "stage"]].reset_index(drop=True),
    )
    assert paired.query("stage == 'selection'").week.max() == 7
    assert set(paired.query("stage == 'holdout'").week) == {8}


def test_sparse_news_training_and_serialization(tmp_path):
    frame = season()
    report = train(frame, tmp_path)
    assert report["news_excluded_rows"] == len(frame)
    assert not report["covered_comparison_available"]
    assert report["news_algorithm"] is None
    assert (tmp_path / "comparison.csv").exists()
    first = load_artifact(str(tmp_path / "model.joblib"))
    second = load_artifact(str(tmp_path / "model.joblib"))
    assert np.isfinite(score(first, frame)).all()
    pd.testing.assert_series_equal(score(first, frame), score(second, frame))


def test_duplicate_keys_and_missing_coverage_rejected():
    frame = season()
    with pytest.raises(ValueError, match="duplicate"):
        training_frame(pd.concat([frame, frame.iloc[:1]]))
    frame.loc[0, NEWS[0]] = 0
    with pytest.raises(ValueError, match="news coverage"):
        training_frame(frame)


@pytest.mark.parametrize("column", [
    "latest_history_available_at", "latest_headline_published_at", "latest_headline_ingested_at",
])
def test_rejects_provenance_after_cutoff(column):
    frame = season(covered=True, weeks=1)
    frame[column] = frame.prediction_cutoff
    training_frame(frame)
    frame.loc[0, column] += pd.Timedelta(seconds=1)
    with pytest.raises(ValueError, match="exceeds the prediction cutoff"):
        training_frame(frame)


def test_promotion_requires_both_gates_and_keeps_the_active_model():
    reference = {"mae": 5.0, "rmse": 7.0}
    assert promotion_decision({"mae": 4.9, "rmse": 6.8}, reference)[0] == "promoted"
    assert promotion_decision({"mae": 4.99, "rmse": 6.8}, reference)[0] == "retained"
    assert promotion_decision({"mae": 4.8, "rmse": 7.1}, reference)[0] == "retained"
    assert promotion_decision({"mae": 4.9, "rmse": 6.8}, reference,
                              {"mae": 4.0, "rmse": 6.8})[0] == "retained"


def test_api_validates_body_and_reports_absent_deployment(monkeypatch):
    http = TestClient(api.app)
    item = {"player_id": "00-003123", "game_id": "2026_09_NE_BUF"}
    assert http.post("/predict", json={"player_games": []}).status_code == 422
    assert http.post("/predict", json={"player_games": [item, item]}).status_code == 422
    assert http.post("/predict", json={"player_games": [{**item, "position": "QB"}]}).status_code == 422
    monkeypatch.setattr(api, "client", lambda: None)
    monkeypatch.setattr(api, "active_deployment", lambda _: None)
    assert http.get("/health").status_code == 503
    assert http.post("/predict", json={"player_games": [item]}).status_code == 503


def test_api_serves_schema_and_returns_404_for_unknown_game(monkeypatch):
    item = {"player_id": "00-003123", "game_id": "2026_09_NE_BUF"}
    now = pd.Timestamp.now(tz="UTC")
    frame = pd.DataFrame([{**item, "kickoff_ts_utc": now + pd.Timedelta(minutes=30)}])
    monkeypatch.setattr(api, "client", lambda: None)
    monkeypatch.setattr(api, "active_deployment", lambda _: SimpleNamespace(model_version="test-v1", artifact_uri="dummy"))
    monkeypatch.setattr(api, "artifact", lambda _: {"feature_version": FEATURE_VERSION})
    monkeypatch.setattr(api, "upcoming", lambda _, keys: frame if keys == [item] else frame.iloc[0:0])
    monkeypatch.setattr(api, "predictions", lambda *_: [{
        **item, "season": 2026, "week": 9, "position": "RB", "predicted_ppr": 10.5,
        "prediction_cutoff": now.isoformat(), "as_of_timestamp": now.isoformat(),
        "prediction_timestamp": now.isoformat(), "kickoff_ts_utc": (now + pd.Timedelta(minutes=30)).isoformat(),
        "prediction_horizon": "1h", "feature_group": "stats", "news_coverage": "partial",
        "model_version": "test-v1", "missing_features": [],
    }])
    http = TestClient(api.app)
    assert http.get("/health").json()["model_version"] == "test-v1"
    response = http.post("/predict", json={"player_games": [item]})
    assert response.status_code == 200
    assert response.json()[0]["predicted_ppr"] == 10.5
    assert http.post("/predict", json={"player_games": [{**item, "game_id": "unknown"}]}).status_code == 404


def test_saved_models_allow_missing_stats_and_new_categories(tmp_path):
    frame = season(weeks=5)
    frame.loc[::3, "targets_avg_3"] = np.nan
    import joblib

    pipeline = model("ridge", "stats").fit(inputs(frame, "stats"), frame[TARGET])
    path = tmp_path / "ridge.joblib"
    joblib.dump(pipeline, path)
    held_out = frame.iloc[:2].assign(team="NEW")
    assert np.isfinite(joblib.load(path).predict(inputs(held_out, "stats"))).all()
