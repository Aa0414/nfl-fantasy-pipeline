"""Optional BigQuery integration checks. All fixture tables are session-temporary."""
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT = os.environ.get("NFL_TEST_BQ_PROJECT")
pytestmark = pytest.mark.skipif(not PROJECT, reason="Set NFL_TEST_BQ_PROJECT for temporary BigQuery fixtures")


def client():
    from google.cloud import bigquery

    return bigquery.Client(project=PROJECT, location=os.environ.get("NFL_BQ_LOCATION", "us-central1"))


def test_game_window_boundaries_in_bigquery():
    from jinja2 import Environment

    from ml.warehouse import dumps, query

    root = Path(__file__).resolve().parents[1] / "airflow/dags/dbt/fantasy_dbt"
    windows = root / "models/ml/ml_game_prediction_windows.sql"
    games = [
        (604801, False, "outside"), (604800, False, "initial"),
        (86401, False, "before_update"), (86400, False, "updated"),
        (3601, False, "before_final"), (3600, False, "final"),
        (0, False, "kickoff"), (60, True, "played"),
    ]
    clock = "timestamp('2026-10-15 00:00:00+00')"
    schedule = f"""(
        select json_value(g, '$[2]') as game_id, 2026 as season, 6 as week,
            'A' as home_team, 'B' as away_team,
            timestamp_add({clock}, interval cast(json_value(g, '$[0]') as int64) second) as kickoff_ts_utc,
            cast(json_value(g, '$[1]') as bool) as is_played, 'REG' as game_type
        from unnest(json_query_array(@games)) g
    )"""
    sql = Environment().from_string(windows.read_text()).render(
        ref=lambda _: schedule, ml_inference_clock=lambda: clock
    )
    result = {row.game_id: row.prediction_horizon for row in query(client(), sql, games=dumps(games))}
    assert result == {"initial": "7d", "before_update": "7d", "updated": "24h",
                      "before_final": "24h", "final": "1h"}


def test_atomic_snapshot_retry_and_later_horizons_in_bigquery(monkeypatch):
    from ml import batch
    from ml.warehouse import due_prediction_sql, mart, ops, query

    captured = []

    def collect(_, sql, **parameters):
        captured.append((sql, parameters))
        return [SimpleNamespace()]

    monkeypatch.setattr(batch, "query", collect)
    kickoff = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=40)
    setup = """
        create temp table fixture_schedule (
            game_id string, prediction_horizon string, kickoff_ts_utc timestamp
        );
        insert into fixture_schedule values ('g1', '7d', timestamp(@kickoff));
        create temp table fixture_active as select 'weekly-ppr' as model_name, 'test' as model_version;
        create temp table fixture_versions as select 'test' as model_version;
        create temp table fixture_runs (
            game_id string, prediction_horizon string, as_of_timestamp timestamp,
            completed_at timestamp, prediction_count int64, attempt_count int64
        );
        create temp table fixture_predictions (
            player_id string, game_id string, season int64, week int64, position string,
            prediction_timestamp timestamp, prediction_cutoff timestamp, predicted_ppr float64,
            model_version string, news_coverage string, feature_group string,
            missing_features array<string>, prediction_horizon string, as_of_timestamp timestamp,
            kickoff_ts_utc timestamp
        );
    """
    schedule = """(
        select s.*, current_timestamp() as as_of_timestamp from _SESSION.fixture_schedule s
        where current_timestamp() < s.kickoff_ts_utc
    )"""
    due = "(" + (due_prediction_sql()
        .replace(mart("ml_game_prediction_windows"), schedule)
        .replace(ops("prediction_batch_runs"), "_SESSION.fixture_runs")
        .replace(ops("active_deployments"), "_SESSION.fixture_active")
        .replace(ops("model_versions"), "_SESSION.fixture_versions")) + ")"
    statements, params = [setup], {"kickoff": kickoff.isoformat()}
    attempts = [("7d", 168, None), ("7d", 168, 99), ("7d", 168, 98), ("7d", 168, 5),
                ("7d", 168, 97), ("24h", 24, 6), ("1h", 1, 7), ("1h", 1, 99)]
    for i, (horizon, hours, points) in enumerate(attempts):
        as_of = (kickoff - timedelta(hours=hours)).isoformat()
        payload = [{
            "game_id": "g1", "player_id": "p1", "prediction_horizon": horizon, "as_of_timestamp": as_of,
            "kickoff_ts_utc": kickoff.isoformat(), "season": 2026, "week": 6, "position": "WR",
            "predicted_ppr": points, "model_version": "test", "news_coverage": "none",
            "feature_group": "stats", "missing_features": [],
        }] if points is not None else []
        batch.write_batch(None, [{
            "game_id": "g1", "horizon": horizon, "kickoff": kickoff.isoformat(), "as_of": as_of,
        }], payload)
        if i in (2, 3):
            # Simulate the retry becoming due. The first stale snapshot still predates retry_not_before.
            params[f"attempt_{i}"] = as_of
            elapsed = 59 if i == 2 else 61
            statements.append(f"""
                update _SESSION.fixture_runs
                set completed_at = timestamp_sub(timestamp(@attempt_{i}), interval {elapsed} minute)
                where true;
            """)
        sql, values = captured[-1]
        sql = (sql.replace(ops("due_prediction_horizons"), due)
               .replace(ops("prediction_batch_runs"), "_SESSION.fixture_runs")
               .replace(ops("player_week_predictions"), "_SESSION.fixture_predictions")
               .replace("commit_windows", f"commit_windows_{i}")
               .replace("commit_predictions", f"commit_predictions_{i}")
               .replace("@windows", f"@windows_{i}").replace("@rows", f"@rows_{i}"))
        assert "`" not in sql, "Integration fixture must use only temporary tables"
        statements.extend([
            f"update _SESSION.fixture_schedule set prediction_horizon = '{horizon}' where true;",
            f"begin {sql} end;",
        ])
        params.update({f"{name}_{i}": value for name, value in values.items()})
    statements.append("""
        select p.prediction_horizon, p.predicted_ppr, r.prediction_count, r.attempt_count
        from _SESSION.fixture_predictions p join _SESSION.fixture_runs r using (game_id, prediction_horizon)
    """)
    result = [(row.prediction_horizon, row.predicted_ppr, row.prediction_count, row.attempt_count)
              for row in query(client(), "\n".join(statements), **params)]
    assert sorted(result) == sorted([("7d", 5.0, 1, 2), ("24h", 6.0, 1, 1), ("1h", 7.0, 1, 1)])


def test_live_features_admit_stats_and_news_only_after_availability_in_bigquery():
    from jinja2 import Environment

    from ml.warehouse import query

    root = Path(__file__).resolve().parents[1] / "airflow/dags/dbt/fantasy_dbt"
    macros = "\n".join((root / "macros" / f"{name}.sql").read_text() for name in (
        "norm_name", "ml_candidate_features", "ml_news_features", "ml_inference_clock",
    ))
    models = root / "models/ml"
    env = Environment()
    relations = {
        "dim_game": "schedule_fixture", "ml_observed_player_games": "stats_fixture",
        "fact_headline": "headlines_fixture",
    }

    def live_sql(at):
        def ref(name):
            if name in relations:
                return relations[name]
            return "(" + render(name) + ")"

        def render(name):
            template = env.from_string(macros + (models / f"{name}.sql").read_text())
            compiled = template.make_module({
                "ref": ref, "source": lambda _, name: name,
            })
            # Substitute the warehouse clock only in the rendered test fixture.
            return str(compiled).replace("current_timestamp()", f"timestamp('{at}')")

        return render("ml_player_week_inference")

    initial = live_sql("2026-10-09 12:00:00+00")
    update = live_sql("2026-10-15 12:00:00+00")
    final = live_sql("2026-10-16 11:00:00+00")
    sql = f"""
        with schedule_fixture as (
            select 'g' as game_id, 2026 as season, 6 as week, 'A' as home_team, 'B' as away_team,
                timestamp('2026-10-16 12:00:00+00') as kickoff_ts_utc, 'REG' as game_type, false as is_played
        ), stats_fixture as (
            select 'p1' as player_id, concat('g', cast(n as string)) as game_id, 2026 as season, n as week,
                'A' as team, 'WR' as position, 'sam player' as name_norm,
                if(n = 4, timestamp('2026-10-04'), timestamp('2026-10-11')) as kickoff_ts_utc,
                if(n = 4, timestamp('2026-10-06'), timestamp('2026-10-15 14:00:00+00')) as label_available_at,
                n * 2 as fantasy_points_ppr, 1 as targets, 1 as receptions, 0 as rushing_yards,
                0 as passing_yards
            from unnest([4, 5]) n
        ), headlines_fixture as (
            select 'story' as headline_key, 'story' as link, 'Sam Player is ready' as title,
                'google' as source, timestamp('2026-10-14 10:00:00+00') as published_at_utc,
                timestamp('2026-10-15 14:00:00+00') as ingested_at_utc
        ), espn_news_raw as (
            select cast(day as string) as link, timestamp(day) as ingested_at,
                array<struct<type string, label string>>[] as tags
            from unnest(generate_date_array(date '2026-10-02', date '2026-10-15')) day
        ), google_news_raw as (select * from espn_news_raw),
        yahoo_news_raw as (select * from espn_news_raw)
        select prediction_horizon, ppr_lag_1, headline_count, news_coverage from ({initial})
        union all
        select prediction_horizon, ppr_lag_1, headline_count, news_coverage from ({update})
        union all
        select prediction_horizon, ppr_lag_1, headline_count, news_coverage from ({final})
    """
    observed = {row.prediction_horizon: (row.ppr_lag_1, row.headline_count, row.news_coverage)
                for row in query(client(), sql)}
    assert observed == {"7d": (8, 0, "full"), "24h": (8, 0, "full"), "1h": (10, 1, "full")}


def test_legacy_prediction_schema_upgrade_preserves_snapshots_in_bigquery(monkeypatch):
    from ml import warehouse

    capture = []
    monkeypatch.setattr(warehouse, "query", lambda _, sql: capture.append(sql))
    warehouse.bootstrap(None)
    ddl = capture[1]
    predictions = warehouse.ops("player_week_predictions")
    history = warehouse.ops("prediction_history")
    ledger = warehouse.ops("prediction_batch_runs")
    alterations = [
        statement.replace(predictions, "_SESSION.fixture_predictions").replace(ledger, "_SESSION.fixture_runs")
        for statement in ddl.split(";") if statement.lstrip().startswith("alter table ")
    ]
    assert len(alterations) == 2 and all("`" not in statement for statement in alterations)
    history_sql = (
        ddl.split(f"create or replace view {history} as", 1)[1]
        .split(";", 1)[0].replace(predictions, "_SESSION.fixture_predictions")
    )
    assert "`" not in history_sql
    sql = """
        create temp table fixture_predictions (
            game_id string, prediction_timestamp timestamp, prediction_cutoff timestamp, predicted_ppr float64
        );
        insert into fixture_predictions values ('legacy', timestamp('2026-11-01 19:05:00+00'),
            timestamp('2026-11-01 19:00:00+00'), 8.25);
        create temp table fixture_runs (
            game_id string, prediction_horizon string, as_of_timestamp timestamp, completed_at timestamp,
            prediction_count int64
        );
        insert into fixture_runs values ('legacy', '1h', timestamp('2026-11-01 19:00:00+00'),
            timestamp('2026-11-01 19:05:00+00'), 1);
    """ + ";\n".join(alterations * 2) + f""";
        select p.*, r.attempt_count, r.prediction_count
        from ({history_sql}) p join _SESSION.fixture_runs r using (game_id);
    """
    [row] = list(client().query(sql).result())
    assert row.predicted_ppr == 8.25
    assert row.prediction_timestamp.minute == 5 and row.as_of_timestamp.minute == 0
    assert row.prediction_horizon == "1h" and row.kickoff_ts_utc.hour == 20
    assert row.prediction_count == 1 and row.attempt_count is None
