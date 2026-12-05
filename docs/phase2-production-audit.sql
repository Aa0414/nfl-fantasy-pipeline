-- Run each SELECT separately with the billing project ba882-team03-kalshi and location us-central1.

-- Deployed warehouse schema. The experiment schema is queried separately.
SELECT table_schema, table_name, ordinal_position, column_name, data_type, is_nullable
FROM `ba882-team03-kalshi.region-us-central1.INFORMATION_SCHEMA.COLUMNS`
WHERE (table_schema = 'mlops')
   OR (table_schema = 'mart' AND table_name IN (
     'dim_game', 'dim_player', 'ml_game_prediction_windows', 'ml_observed_player_games',
     'ml_player_week_features', 'ml_player_week_inference'
   ))
ORDER BY table_schema, table_name, ordinal_position;

SELECT table_name, ordinal_position, column_name, data_type, is_nullable
FROM `ba882-team03-kalshi.experiments.INFORMATION_SCHEMA.COLUMNS`
WHERE STARTS_WITH(table_name, 'news_experiment_')
ORDER BY table_name, ordinal_position;

-- Registry, labels and ledger row counts with record timestamps.
SELECT 'mlops.active_deployments' AS relation, COUNT(*) AS row_count, MAX(promoted_at) AS latest
FROM `ba882-team03-kalshi.mlops.active_deployments`
UNION ALL
SELECT 'mlops.model_versions', COUNT(*), MAX(created_at)
FROM `ba882-team03-kalshi.mlops.model_versions`
UNION ALL
SELECT 'mlops.training_datasets', COUNT(*), MAX(registered_at)
FROM `ba882-team03-kalshi.mlops.training_datasets`
UNION ALL
SELECT 'mlops.training_runs', COUNT(*), MAX(started_at)
FROM `ba882-team03-kalshi.mlops.training_runs`
UNION ALL
SELECT 'mlops.model_comparison', COUNT(*), MAX(finished_at)
FROM `ba882-team03-kalshi.mlops.model_comparison`
UNION ALL
SELECT 'mlops.player_week_predictions', COUNT(*), MAX(prediction_timestamp)
FROM `ba882-team03-kalshi.mlops.player_week_predictions`
UNION ALL
SELECT 'mlops.prediction_history', COUNT(*), MAX(prediction_timestamp)
FROM `ba882-team03-kalshi.mlops.prediction_history`
UNION ALL
SELECT 'mlops.prediction_outcomes', COUNT(*), MAX(prediction_timestamp)
FROM `ba882-team03-kalshi.mlops.prediction_outcomes`
UNION ALL
SELECT 'mlops.prediction_batch_runs', COUNT(*), MAX(completed_at)
FROM `ba882-team03-kalshi.mlops.prediction_batch_runs`
UNION ALL
SELECT 'mart.ml_observed_player_games', COUNT(*), MAX(label_available_at)
FROM `ba882-team03-kalshi.mart.ml_observed_player_games`
WHERE label_available_at <= CURRENT_TIMESTAMP()
UNION ALL
SELECT 'mart.ml_player_week_features', COUNT(*), MAX(label_available_at)
FROM `ba882-team03-kalshi.mart.ml_player_week_features`;

-- Active model lineage. Null version/run/dataset fields expose missing registry rows.
SELECT a.model_name, a.model_version, a.promoted_at, v.feature_version,
  v.created_at, v.artifact_uri, v.dataset_version, d.registered_at, d.snapshot_uri,
  d.observations, r.started_at, r.finished_at, r.latest_week, r.git_sha,
  r.status, r.decision, r.reason,
  JSON_VALUE(r.report, '$.artifact_stats_algorithm') AS stats_algorithm,
  JSON_VALUE(r.report, '$.artifact_news_algorithm') AS news_algorithm,
  JSON_QUERY(r.report, '$.candidate') AS candidate_holdout,
  JSON_QUERY(r.report, '$.rolling_baseline') AS rolling_baseline_holdout,
  JSON_QUERY(r.report, '$.active') AS incumbent_holdout
FROM `ba882-team03-kalshi.mlops.active_deployments` a
LEFT JOIN `ba882-team03-kalshi.mlops.model_versions` v USING (model_name, model_version)
LEFT JOIN `ba882-team03-kalshi.mlops.training_runs` r ON r.run_id = v.model_version
LEFT JOIN `ba882-team03-kalshi.mlops.training_datasets` d ON d.dataset_version = v.dataset_version
WHERE a.model_name = 'weekly-ppr';

-- Full-history quality checks. Batch uniqueness is player/game/horizon across all versions.
-- Legacy rows are classified by the normalized history view. Their inferred kickoff time
-- cannot prove the original source schedule. Review them separately using the physical table.
WITH registered AS (
  SELECT DISTINCT model_version FROM `ba882-team03-kalshi.mlops.model_versions`
), grouped AS (
  SELECT p.prediction_horizon, COUNT(*) AS snapshots, COUNT(DISTINCT p.game_id) AS games,
    COUNT(DISTINCT p.model_version) AS versions,
    MAX(p.prediction_timestamp) AS latest_prediction,
    COUNTIF(p.prediction_timestamp IS NULL OR p.prediction_cutoff IS NULL
      OR p.kickoff_ts_utc IS NULL OR p.as_of_timestamp IS NULL
      OR p.prediction_cutoff > p.prediction_timestamp
      OR p.prediction_timestamp < p.as_of_timestamp
      OR p.prediction_timestamp >= p.kickoff_ts_utc
      OR p.as_of_timestamp >= p.kickoff_ts_utc
      OR p.as_of_timestamp < TIMESTAMP_SUB(p.kickoff_ts_utc, INTERVAL 7 DAY)
      OR p.prediction_horizon IS DISTINCT FROM CASE
        WHEN p.as_of_timestamp >= TIMESTAMP_SUB(p.kickoff_ts_utc, INTERVAL 1 HOUR) THEN '1h'
        WHEN p.as_of_timestamp >= TIMESTAMP_SUB(p.kickoff_ts_utc, INTERVAL 24 HOUR) THEN '24h'
        ELSE '7d' END) AS invalid_time_or_horizon,
    COUNTIF(p.player_id IS NULL OR p.game_id IS NULL OR p.predicted_ppr IS NULL
      OR IS_NAN(p.predicted_ppr) OR IS_INF(p.predicted_ppr) OR p.model_version IS NULL) AS invalid_payload,
    COUNTIF(v.model_version IS NULL) AS unregistered_snapshots,
    COUNT(*) - COUNT(DISTINCT TO_JSON_STRING(STRUCT(p.player_id, p.game_id))) AS duplicate_snapshot_keys
  FROM `ba882-team03-kalshi.mlops.prediction_history` p
  LEFT JOIN registered v USING (model_version)
  GROUP BY p.prediction_horizon
)
SELECT horizon, COALESCE(snapshots, 0) AS snapshots, COALESCE(games, 0) AS games,
  COALESCE(versions, 0) AS versions, latest_prediction,
  COALESCE(invalid_time_or_horizon, 0) AS invalid_time_or_horizon,
  COALESCE(invalid_payload, 0) AS invalid_payload,
  COALESCE(unregistered_snapshots, 0) AS unregistered_snapshots,
  COALESCE(duplicate_snapshot_keys, 0) AS duplicate_snapshot_keys
FROM UNNEST(ARRAY(
  SELECT h FROM UNNEST(['7d', '24h', '1h']) h
  UNION DISTINCT SELECT prediction_horizon FROM grouped WHERE prediction_horizon IS NOT NULL
)) AS horizon
LEFT JOIN grouped ON grouped.prediction_horizon = horizon;

SELECT prediction_horizon, model_version, COUNT(*) AS snapshots,
  COUNT(actual_ppr) AS scored, MAX(prediction_timestamp) AS latest_prediction
FROM `ba882-team03-kalshi.mlops.prediction_outcomes`
GROUP BY prediction_horizon, model_version
ORDER BY prediction_horizon, model_version;

-- Counts by forecast generation date in Eastern time, game, horizon and model.
SELECT DATE(prediction_timestamp, 'America/New_York') AS forecast_date_et,
  game_id, season, week, kickoff_ts_utc, prediction_horizon, model_version,
  COUNT(*) AS snapshots, COUNT(actual_ppr) AS scored,
  MIN(prediction_timestamp) AS first_forecast, MAX(prediction_timestamp) AS latest_forecast
FROM `ba882-team03-kalshi.mlops.prediction_outcomes`
GROUP BY forecast_date_et, game_id, season, week, kickoff_ts_utc, prediction_horizon, model_version
ORDER BY forecast_date_et DESC, kickoff_ts_utc, game_id, prediction_horizon, model_version;

-- Current eligibility and due work. This cannot reconstruct older eligibility.
WITH candidates AS (
  SELECT game_id, prediction_horizon, COUNT(*) AS candidates,
    COUNTIF(latest_history_available_at IS NULL
      OR latest_history_available_at > as_of_timestamp
      OR latest_headline_published_at > as_of_timestamp
      OR latest_headline_ingested_at > as_of_timestamp) AS provenance_violations
  FROM `ba882-team03-kalshi.mart.ml_player_week_inference`
  GROUP BY game_id, prediction_horizon
)
SELECT w.game_id, w.kickoff_ts_utc, w.as_of_timestamp, w.prediction_horizon,
  COALESCE(c.candidates, 0) AS candidates,
  COALESCE(c.provenance_violations, 0) AS provenance_violations,
  d.game_id IS NOT NULL AS due, b.prediction_count, b.attempt_count, b.completed_at
FROM `ba882-team03-kalshi.mart.ml_game_prediction_windows` w
LEFT JOIN candidates c USING (game_id, prediction_horizon)
LEFT JOIN `ba882-team03-kalshi.mlops.due_prediction_horizons` d USING (game_id, prediction_horizon)
LEFT JOIN `ba882-team03-kalshi.mlops.prediction_batch_runs` b USING (game_id, prediction_horizon)
ORDER BY w.kickoff_ts_utc, w.game_id;

-- Historical or upcoming games with forecast attempts. Absence of an attempt requires
-- correlation with actual run logs and wake windows to explain the missed horizon.
SELECT g.season, g.week, g.game_id, g.kickoff_ts_utc, horizon,
  b.as_of_timestamp, b.completed_at, b.prediction_count, b.attempt_count
FROM `ba882-team03-kalshi.mart.dim_game` g
CROSS JOIN UNNEST(['7d', '24h', '1h']) AS horizon
LEFT JOIN `ba882-team03-kalshi.mlops.prediction_batch_runs` b
  ON g.game_id = b.game_id AND horizon = b.prediction_horizon
WHERE g.game_type = 'REG'
  AND g.kickoff_ts_utc BETWEEN TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 14 DAY)
    AND TIMESTAMP_ADD(CURRENT_TIMESTAMP(), INTERVAL 7 DAY)
ORDER BY g.kickoff_ts_utc, g.game_id, horizon;

-- Allen's experiment tables. Run schema discovery above first.
SELECT algorithm, stage, player_games, weeks, mae_stats, mae_news,
  mae_change, pct_change, ci95_low, ci95_high
FROM `ba882-team03-kalshi.experiments.news_experiment_news_effect`
ORDER BY algorithm, stage;

-- Compare news models with the rolling mean over the same covered cohort and stage.
WITH covered AS (
  SELECT stage, algorithm, feature_group, observations, mae, rmse
  FROM `ba882-team03-kalshi.experiments.news_experiment_comparison`
  WHERE cohort = 'covered' AND stage IN ('selection', 'holdout')
), rolling AS (
  SELECT stage, observations, mae, rmse FROM covered
  WHERE algorithm = 'rolling_mean' AND feature_group = 'stats'
)
SELECT n.stage, n.algorithm, n.observations, n.mae AS news_mae, n.rmse AS news_rmse,
  r.observations AS baseline_observations, r.mae AS baseline_mae, r.rmse AS baseline_rmse,
  100 * SAFE_DIVIDE(r.mae - n.mae, r.mae) AS improvement_pct,
  n.mae <= 0.99 * r.mae AND n.rmse <= r.rmse AS clears_rolling_gate
FROM covered n
JOIN rolling r USING (stage)
WHERE n.feature_group = 'news'
ORDER BY n.stage, n.mae, n.rmse;

SELECT * FROM `ba882-team03-kalshi.experiments.news_experiment_headlines_vs_baseline` LIMIT 20;
SELECT * FROM `ba882-team03-kalshi.experiments.news_experiment_coverage_by_week` LIMIT 30;
SELECT * FROM `ba882-team03-kalshi.experiments.news_experiment_comparison_by_position` LIMIT 100;
