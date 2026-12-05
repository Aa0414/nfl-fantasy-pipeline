"""Regression checks for the ML page using local fixtures and Streamlit's test runner."""

import pandas as pd
import pytest

pytest.importorskip("streamlit")
from google.api_core.exceptions import Forbidden
from streamlit.testing.v1 import AppTest

from dashboard import data, preview


def ml_page():
    return AppTest.from_string("from dashboard.pages import machine_learning\nmachine_learning()")


def test_backtest_uses_active_run_and_displays_active_evaluation(monkeypatch):
    monkeypatch.setattr(data, "DEMO", False)
    queried_runs = []

    def read(name, **params):
        if name == "model_status":
            return preview.demo_read(name)
        assert name == "model_comparison"
        queried_runs.append(params["run_id"])
        return preview.demo_read(name)

    monkeypatch.setattr(data, "read", read)
    monkeypatch.setattr(data, "backtest", lambda run_id: preview.demo_backtest())

    app = ml_page().run()

    assert not app.exception
    assert queried_runs == [preview.RUN_ID]
    assert {metric.label: metric.value for metric in app.metric}["Active MAE (PPR)"] == "4.86"
    assert any(preview.RUN_ID in item.value for item in app.caption)


def test_saved_forecasts_work_without_model_status_and_show_actuals(monkeypatch):
    monkeypatch.setattr(data, "DEMO", False)
    called = []

    def read(name, **params):
        called.append(name)
        if name == "model_status":
            raise Forbidden("model registry unavailable")
        frame = preview.demo_read(name, **params)
        if name == "forecasts":
            frame["actual_ppr"] = 9.5
        return frame

    monkeypatch.setattr(data, "read", read)

    app = ml_page().run()
    assert any("active model status could not be loaded" in item.value for item in app.warning)
    called.clear()
    app.radio[0].set_value("Saved pregame forecasts").run()

    assert not app.exception
    assert called == ["forecast_summary", "forecasts"]
    forecasts = app.dataframe[-1].value
    assert set(forecasts.horizon) == {"7d", "24h", "1h"}
    assert forecasts.model_version.eq(preview.RUN_ID).all()
    assert forecasts.actual_ppr.eq(9.5).all()
    assert forecasts.preliminary.eq(forecasts.horizon.ne("1h")).all()


def test_missing_live_model_and_experiment_have_independent_empty_states(monkeypatch):
    monkeypatch.setattr(data, "DEMO", False)
    called = []

    def read(name, **params):
        called.append((name, params))
        return pd.DataFrame()

    monkeypatch.setattr(data, "read", read)
    app = ml_page().run()
    assert any("No active production model" in item.value for item in app.info)

    called.clear()
    app.radio[0].set_value("News Experiment").run()
    assert not app.exception
    assert called == [("news_effect", {"stage": "all evaluation weeks"})]
    assert any("No published experiment results" in item.value for item in app.info)


def test_preview_does_not_query_experiments(monkeypatch):
    monkeypatch.setattr(data, "DEMO", True)
    app = ml_page().run()

    def unexpected_read(*args, **kwargs):
        pytest.fail("The experiment panel must not perform warehouse reads in preview mode")

    monkeypatch.setattr(data, "read", unexpected_read)
    app.radio[0].set_value("News Experiment").run()

    assert not app.exception
    assert any("available in live mode" in item.value for item in app.info)



def test_live_news_view_shows_paired_metrics_for_the_selected_stage(monkeypatch):
    monkeypatch.setattr(data, "DEMO", False)
    runs = []

    def read(name, **params):
        if name == "model_status":
            return pd.DataFrame()
        assert name == "news_effect"
        stage = params["stage"]
        runs.append(stage)
        return pd.DataFrame([{
            "algorithm": "ridge", "stage": stage, "player_games": 30, "weeks": 1,
            "mae_stats": 5.0, "mae_news": 4.75, "mae_change": -0.25,
            "pct_change": -5.0, "ci95_low": -0.5, "ci95_high": -0.1,
        }])

    monkeypatch.setattr(data, "read", read)
    app = ml_page().run()
    app.radio[0].set_value("News Experiment").run()
    app.selectbox[0].set_value("holdout").run()

    assert not app.exception
    assert runs == ["all evaluation weeks", "holdout"]
    result = app.dataframe[0].value.iloc[0]
    assert (result.algorithm, result.stage, result.mae_stats, result.mae_news) == ("Ridge", "holdout", 5.0, 4.75)
    assert not app.metric
