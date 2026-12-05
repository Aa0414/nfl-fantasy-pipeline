"""Read-only data access for the dashboard."""

import io
import os
import re

import pandas as pd
import streamlit as st
from google.cloud import bigquery, storage

PROJECT = os.getenv("NFL_PROJECT", "ba882-team03-kalshi")
BQ_LOCATION = os.getenv("NFL_BQ_LOCATION", "us-central1")
BUCKET = os.getenv("NFL_ARTIFACT_BUCKET", "ba882-nfl-kalshi-raw")
LABELS = os.getenv("NFL_LABELS_TABLE", f"{PROJECT}.ai.headline_labels")
DEMO = os.getenv("NFL_DASHBOARD_DEMO") == "1"
ASSISTANT_DEMO = DEMO and os.getenv("NFL_ASSISTANT_LIVE") != "1"
ASSISTANT_FORECASTS = os.getenv("NFL_ASSISTANT_USE_FORECASTS", "1") == "1"
CLASSIFICATION_DEMO = DEMO and os.getenv("NFL_CLASSIFICATION_LIVE") != "1"

if not re.fullmatch(r"[a-z][a-z0-9-]+", PROJECT):
    raise ValueError("Invalid NFL_PROJECT")
if not re.fullmatch(r"[a-z][a-z0-9-]+\.[A-Za-z0-9_]+\.[A-Za-z0-9_]+", LABELS):
    raise ValueError("NFL_LABELS_TABLE must be a fully qualified BigQuery table")

MART = f"`{PROJECT}.mart"
OPS = f"`{PROJECT}.mlops"

NEWS_WINDOW = """
    DATE(h.ingested_at_utc) BETWEEN @start_date AND @end_date
    AND (@source = 'All sources' OR h.source = @source)
"""

LABEL_WINDOW = f"""
    WITH labels AS (
        SELECT headline_id, event_type, direction, severity, labeled_at
        FROM `{LABELS}`
        QUALIFY ROW_NUMBER() OVER (PARTITION BY headline_id ORDER BY labeled_at DESC) = 1
    ), headlines AS (
        SELECT h.headline_key, h.title, h.link, h.source, h.published_at_utc,
            l.event_type, l.direction, l.severity, l.labeled_at,
            l.headline_id IS NOT NULL AS classified
        FROM {MART}.fact_headline` h
        LEFT JOIN labels l ON l.headline_id = h.headline_key
        WHERE {NEWS_WINDOW}
    )
"""

QUERIES = {
    "news_freshness": f"""
        SELECT source, MIN(DATE(ingested_at_utc)) AS first_date,
            MAX(ingested_at_utc) AS latest_ingestion
        FROM {MART}.fact_headline` WHERE ingested_at_utc IS NOT NULL GROUP BY source
    """,
    "news_counts": f"""
        WITH matched AS (SELECT DISTINCT headline_key FROM {MART}.bridge_headline_player`)
        SELECT DATE(h.ingested_at_utc) AS day, h.source, COUNT(*) AS headlines,
            COUNTIF(b.headline_key IS NOT NULL) AS matched
        FROM {MART}.fact_headline` h LEFT JOIN matched b USING (headline_key)
        WHERE {NEWS_WINDOW} GROUP BY 1, 2 ORDER BY 1, 2
    """,
    "news_players": f"""
        SELECT p.full_name AS player, p.team, p.position, COUNT(DISTINCT h.headline_key) AS headlines
        FROM {MART}.fact_headline` h
        JOIN {MART}.bridge_headline_player` b USING (headline_key)
        JOIN {MART}.dim_player` p USING (player_id)
        WHERE {NEWS_WINDOW}
        GROUP BY p.player_id, player, p.team, p.position
        ORDER BY headlines DESC, player LIMIT 12
    """,
    "stats_weeks": f"""
        SELECT DISTINCT season, week FROM {MART}.fact_player_week`
        WHERE fantasy_points_ppr IS NOT NULL ORDER BY season DESC, week DESC
    """,
    "weekly_ppr": f"""
        SELECT p.full_name AS player, w.team, p.position, w.fantasy_points_ppr AS actual_ppr,
            w.baseline_ppr_3g AS baseline_ppr, w.points_vs_baseline
        FROM {MART}.fact_player_week` w JOIN {MART}.dim_player` p USING (player_id)
        WHERE w.season = @season AND w.week = @week AND w.fantasy_points_ppr IS NOT NULL
          AND (@position = 'All positions' OR p.position = @position)
        ORDER BY actual_ppr DESC, player LIMIT 15
    """,
    "model_status": f"""
        WITH registered AS (
            SELECT a.model_name, a.model_version, v.created_at AS trained_at,
                r.run_id, r.latest_week, r.decision, r.reason,
                JSON_VALUE(r.report, '$.artifact_stats_algorithm') AS stats_algorithm,
                JSON_VALUE(r.report, '$.artifact_news_algorithm') AS news_algorithm,
                SAFE_CAST(JSON_VALUE(r.report, '$.rolling_baseline.mae') AS FLOAT64) AS baseline_mae,
                IF(STARTS_WITH(r.reason, 'Initialized the rolling baseline.'),
                   JSON_QUERY(r.report, '$.rolling_baseline'),
                   JSON_QUERY(r.report, '$.candidate')) AS metrics
            FROM {OPS}.active_deployments` a
            JOIN {OPS}.model_versions` v USING (model_name, model_version)
            LEFT JOIN {OPS}.training_runs` r
                ON r.run_id = v.model_version AND r.dataset_version = v.dataset_version
                AND r.status = 'succeeded' AND r.decision = 'promoted'
            WHERE a.model_name = 'weekly-ppr'
        ), scored AS (
            SELECT * EXCEPT (metrics),
                SAFE_CAST(JSON_VALUE(metrics, '$.mae') AS FLOAT64) AS mae,
                SAFE_CAST(JSON_VALUE(metrics, '$.rmse') AS FLOAT64) AS rmse,
                SAFE_CAST(JSON_VALUE(metrics, '$.r2') AS FLOAT64) AS r2
            FROM registered
        )
        SELECT scored.*, 100 * SAFE_DIVIDE(baseline_mae - mae, baseline_mae) AS improvement_pct,
            f.labeled_player_games, f.full_coverage_rows
        FROM scored CROSS JOIN {OPS}.training_data_freshness` f
    """,
    "model_comparison": f"""
        SELECT cohort, feature_group, algorithm, stage, observations, weeks, mae, rmse, r2
        FROM {OPS}.model_comparison` WHERE run_id = @run_id AND position IS NULL
        ORDER BY stage, cohort, feature_group, mae
    """,
    "forecast_summary": f"""
        SELECT season, week, prediction_horizon AS horizon, model_version, COUNT(*) AS snapshots,
            COUNT(actual_ppr) AS scored, MAX(prediction_timestamp) AS latest_prediction,
            AVG(ABS(prediction_error)) AS mae
        FROM {OPS}.prediction_outcomes` GROUP BY 1, 2, 3, 4 ORDER BY 1 DESC, 2 DESC, 3, 4
    """,
    "forecasts": f"""
        SELECT COALESCE(d.full_name, o.player_id) AS player, o.position, g.home_team, g.away_team,
            o.prediction_horizon AS horizon, o.prediction_timestamp, o.kickoff_ts_utc,
            o.predicted_ppr, o.actual_ppr, o.model_version, o.feature_group,
            o.prediction_horizon IN ('7d', '24h') AS preliminary
        FROM {OPS}.prediction_outcomes` o
        LEFT JOIN {MART}.dim_player` d USING (player_id)
        LEFT JOIN {MART}.dim_game` g USING (game_id)
        WHERE o.season = @season AND o.week = @week
          AND (@horizon = 'All horizons' OR o.prediction_horizon = @horizon)
          AND (@position = 'All positions' OR o.position = @position)
        ORDER BY o.kickoff_ts_utc, o.predicted_ppr DESC, o.prediction_timestamp DESC, o.game_id, o.player_id, horizon
        LIMIT 450
    """,
    "news_effect": f"""
        SELECT algorithm, stage, player_games, weeks, mae_stats, mae_news,
            mae_change, pct_change, ci95_low, ci95_high
        FROM `{PROJECT}.experiments.news_experiment_news_effect`
        WHERE stage = @stage ORDER BY algorithm
    """,
    "label_counts": LABEL_WINDOW + """
        SELECT source, classified, event_type, direction, severity, COUNT(*) AS headlines,
            MAX(labeled_at) AS latest_label
        FROM headlines GROUP BY 1, 2, 3, 4, 5
    """,
    "headline_list": LABEL_WINDOW + """
        SELECT title, source, published_at_utc, event_type, direction, severity, classified, link
        FROM headlines
        WHERE (@event_type = 'All categories' OR (@event_type = 'Unclassified' AND NOT classified)
               OR event_type = @event_type)
          AND (@direction = 'All directions' OR direction = @direction)
          AND (@search = '' OR STRPOS(LOWER(title), LOWER(@search)) > 0)
        ORDER BY published_at_utc DESC, headline_key LIMIT 250
    """,
}


@st.cache_resource
def warehouse():
    return bigquery.Client(project=PROJECT, location=BQ_LOCATION)


@st.cache_data(ttl=300, max_entries=120, show_spinner=False)
def read(name, *, live=False, **params):
    if DEMO and not live:
        from dashboard.preview import demo_read

        return demo_read(name, **params)
    types = {"start_date": "DATE", "end_date": "DATE", "season": "INT64", "week": "INT64"}
    config = bigquery.QueryJobConfig(
        maximum_bytes_billed=500_000_000,
        query_parameters=[
            bigquery.ScalarQueryParameter(key, types.get(key, "STRING"), value)
            for key, value in params.items()
        ],
    )
    result = warehouse().query(QUERIES[name], job_config=config).result(timeout=25)
    return pd.DataFrame.from_records((dict(row) for row in result),
                                     columns=[field.name for field in result.schema])


@st.cache_data(ttl=300, max_entries=5, show_spinner=False)
def backtest(run_id):
    if DEMO:
        from dashboard.preview import demo_backtest

        return demo_backtest()
    if not re.fullmatch(r"[a-f0-9]{64}", run_id):
        raise ValueError("Unknown training run ID")
    blob = storage.Client(project=PROJECT).bucket(BUCKET).blob(
        f"mlops/reports/{run_id}/out_of_sample_predictions.csv"
    )
    return pd.read_csv(io.BytesIO(blob.download_as_bytes(timeout=20)),
                       dtype={"player_id": str, "game_id": str})
