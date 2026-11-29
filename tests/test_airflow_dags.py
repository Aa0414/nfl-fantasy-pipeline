from pathlib import Path

import pytest

pytest.importorskip("airflow.sdk", exc_type=ImportError)


def test_dags_parse_and_only_stats_events_publish(monkeypatch):
    from airflow.sdk.exceptions import AirflowSkipException
    from airflow.dag_processing.dagbag import DagBag

    dag_folder = Path(__file__).resolve().parents[1] / "airflow" / "dags"
    monkeypatch.syspath_prepend(str(dag_folder))
    bag = DagBag(dag_folder=str(dag_folder), safe_mode=True)
    assert not bag.import_errors
    training = bag.dags["nfl_ml_training"]
    batch = bag.dags["nfl_ml_batch"]
    dbt = bag.dags["nfl_dbt_build"]

    assert training.max_active_runs == batch.max_active_runs == 1
    assert batch.get_task("predict_games").upstream_task_ids == {"game_window_open"}
    ready = dbt.get_task("publish_ml_stats_ready")
    assert any("ml_player_week_features" in task.task_id for task in dbt.tasks)
    assert ready.upstream_task_ids
    assert {task.task_id for task in dbt.leaves} == {"publish_ml_stats_ready"}
    assert "ml_stats_ready" in ready.outlets[0].uri
    from dbt_config import RAW_NEWS, RAW_STATS

    monkeypatch.setitem(ready.python_callable.__globals__, "get_current_context", lambda: {})
    with pytest.raises(AirflowSkipException):
        ready.python_callable()
    monkeypatch.setitem(ready.python_callable.__globals__, "get_current_context",
                        lambda: {"triggering_asset_events": {RAW_NEWS.uri: [object()]}})
    with pytest.raises(AirflowSkipException):
        ready.python_callable()
    monkeypatch.setitem(ready.python_callable.__globals__, "get_current_context",
                        lambda: {"triggering_asset_events": {RAW_STATS.uri: [object()]}})
    ready.python_callable()
