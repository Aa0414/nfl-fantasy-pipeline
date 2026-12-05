# Streamlit ML Performance integration

Reviewed December 5, 2026 against merged [PR #38](https://github.com/Aa0414/nfl-fantasy-pipeline/pull/38) at `c81d905`. The feature branch updates `dashboard/data.py`, `dashboard/pages.py` and `dashboard/preview.py`. The warehouse fields come from checked-in definitions and the archived schema. The news query follows Allen's CSV producer. Dry-run both under the dashboard identity once the live connection is available.

## Active model and holdout metrics

The dashboard uses the registered active version as its run ID and requires the matching training dataset and a successful promotion. A later retained candidate cannot replace the active version's summary or backtests. The first deployment can initialize the rolling baseline. In that case, the metrics come from the baseline artifact that was actually deployed. For a promoted stats/news routed artifact, the candidate report records the combined policy.

```sql
WITH registered AS (
    SELECT a.model_name, a.model_version, v.created_at AS trained_at,
        r.run_id, r.latest_week, r.decision, r.reason,
        JSON_VALUE(r.report, '$.artifact_stats_algorithm') AS stats_algorithm,
        JSON_VALUE(r.report, '$.artifact_news_algorithm') AS news_algorithm,
        SAFE_CAST(JSON_VALUE(r.report, '$.rolling_baseline.mae') AS FLOAT64) AS baseline_mae,
        IF(STARTS_WITH(r.reason, 'Initialized the rolling baseline.'),
           JSON_QUERY(r.report, '$.rolling_baseline'),
           JSON_QUERY(r.report, '$.candidate')) AS metrics
    FROM `ba882-team03-kalshi.mlops.active_deployments` a
    JOIN `ba882-team03-kalshi.mlops.model_versions` v USING (model_name, model_version)
    LEFT JOIN `ba882-team03-kalshi.mlops.training_runs` r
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
FROM scored CROSS JOIN `ba882-team03-kalshi.mlops.training_data_freshness` f
```

The UI expects one registered version. Zero rows display an empty state. Multiple rows display a registry error. A registered version with missing evaluation retains its identity while evaluation is shown as unavailable. `trained_at` is the registration timestamp from `model_versions.created_at`. `latest_week` is the integer season/week of the active holdout. Coverage counts represent the current training-data freshness view. `mae`, `rmse`, `r2`, `baseline_mae` and `improvement_pct` are nullable FLOAT64. `model_name`, `model_version`, `run_id`, `decision`, `reason`, `stats_algorithm` and `news_algorithm` are STRING.

### Historical backtests

```sql
SELECT cohort, feature_group, algorithm, stage, observations, weeks, mae, rmse, r2
FROM `ba882-team03-kalshi.mlops.model_comparison` WHERE run_id = @run_id AND position IS NULL
ORDER BY stage, cohort, feature_group, mae
```

`run_id` is STRING and comes from the active-model lookup. `cohort`, `feature_group`, `algorithm` and `stage` are STRING. `observations` and `weeks` are INT64. The metrics are FLOAT64. Detailed scatter points still come from `mlops/reports/<run_id>/out_of_sample_predictions.csv` in GCS. The historical benchmark uses a one-hour cutoff.

## Saved forecasts and actuals

```sql
SELECT season, week, prediction_horizon AS horizon, model_version, COUNT(*) AS snapshots,
    COUNT(actual_ppr) AS scored, MAX(prediction_timestamp) AS latest_prediction,
    AVG(ABS(prediction_error)) AS mae
FROM `ba882-team03-kalshi.mlops.prediction_outcomes` GROUP BY 1, 2, 3, 4 ORDER BY 1 DESC, 2 DESC, 3, 4
```

`season`, `week`, `snapshots` and `scored` are INT64. The horizon and model version are STRING. `latest_prediction` is TIMESTAMP UTC and `mae` is FLOAT64. Grouping by `model_version` keeps error measurements attributable during model transitions.

```sql
SELECT COALESCE(d.full_name, o.player_id) AS player, o.position, g.home_team, g.away_team,
    o.prediction_horizon AS horizon, o.prediction_timestamp, o.kickoff_ts_utc,
    o.predicted_ppr, o.actual_ppr, o.model_version, o.feature_group,
    o.prediction_horizon IN ('7d', '24h') AS preliminary
FROM `ba882-team03-kalshi.mlops.prediction_outcomes` o
LEFT JOIN `ba882-team03-kalshi.mart.dim_player` d USING (player_id)
LEFT JOIN `ba882-team03-kalshi.mart.dim_game` g USING (game_id)
WHERE o.season = @season AND o.week = @week
  AND (@horizon = 'All horizons' OR o.prediction_horizon = @horizon)
  AND (@position = 'All positions' OR o.position = @position)
ORDER BY o.kickoff_ts_utc, o.predicted_ppr DESC, o.prediction_timestamp DESC, o.game_id, o.player_id, horizon
LIMIT 450
```

`season` and `week` are INT64 parameters. `horizon` and `position` are STRING parameters. Forecast timestamps are UTC and PPR values are FLOAT64. Player, matchup, horizon, position, version and feature group are STRING. `preliminary` is BOOL. `prediction_outcomes` hydrates available actuals from observed stats over `prediction_history`, which is the raw history lens for the API and assistant. The dashboard leaves unresolved actual PPR blank and shows a clear empty state for filters with no saved snapshots.

## News Experiment

The separate view queries only the experiment result table. It displays a live-data empty or unavailable state and uses no illustrative experiment values. Allen's experiment treats publication time as observed availability. Serving uses actual ingestion by cutoff. The published result tables still require a live schema and result check. Counts are expected to be INT64, MAEs and deltas FLOAT64, and stage and algorithm STRING, per the CSV producer.

```sql
SELECT algorithm, stage, player_games, weeks, mae_stats, mae_news,
    mae_change, pct_change, ci95_low, ci95_high
FROM `ba882-team03-kalshi.experiments.news_experiment_news_effect`
WHERE stage = @stage ORDER BY algorithm
```

The selected stage is bound as a STRING. The output contains paired stats-only and news MAEs together with their signed difference, percentage change, and 95% interval. Review the full set of five published tables and compare rolling-baseline MAE/RMSE within the exact covered cohort and stage using [production audit SQL](phase2-production-audit.sql). The experiment's code also compares the best covered stats and news models in both stages. The production gate continues to require a 1% MAE reduction without higher RMSE.

## Run and verify

From the repository root, with the dashboard requirements installed, run `python -m streamlit run dashboard/app.py`. `NFL_DASHBOARD_DEMO=1` enables the labeled preview. Leave it unset for live use. The Streamlit client binds query parameters with the existing reader and enforces a 500 MB per-query byte cap.

The Cloud Run identity needs BigQuery job creation and read access to the referenced data, including `experiments` and underlying relations for views, plus object read access for GCS backtest reports. Use the existing dashboard configuration for assistant and classification permissions. After dry-runs, use the actual dashboard identity to verify all ML views, a forecast with known actual PPR where available, and an empty horizon filter. Reproduction steps for live access are in the [production validation report](phase2-production-validation.md).
