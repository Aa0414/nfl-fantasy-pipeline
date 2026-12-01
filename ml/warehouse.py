import json

import pandas as pd
from google.cloud import bigquery

from ml.config import DATASET, LOCATION, MART, PROJECT


def client():
    return bigquery.Client(project=PROJECT, location=LOCATION)


def ops(name):
    return f"`{PROJECT}.{DATASET}.{name}`"


def mart(name):
    return f"`{PROJECT}.{MART}.{name}`"


def query(bq, sql, **params):
    config = bigquery.QueryJobConfig(query_parameters=[
        bigquery.ScalarQueryParameter(name, "STRING", value) for name, value in params.items()
    ])
    return bq.query(sql, job_config=config, location=LOCATION).result()


def data_frame(rows):
    return pd.DataFrame.from_records([dict(row) for row in rows], columns=[f.name for f in rows.schema])


def active_deployment(bq):
    rows = list(query(bq, f"""
        select a.model_version, v.artifact_uri, v.created_at
        from {ops('active_deployments')} a
        join {ops('model_versions')} v using (model_version)
        where a.model_name = 'weekly-ppr'
    """))
    if len(rows) > 1:
        raise RuntimeError("Multiple active deployments for weekly-ppr")
    return rows[0] if rows else None


def due_prediction_sql():
    """A cheap gate over game windows and the attempt ledger."""
    return f"""
        with windows as (
            select w.*, b.prediction_count,
                timestamp_add(b.completed_at, interval (
                    case
                        when b.attempt_count is null then 0
                        when w.prediction_horizon = '1h' then 15
                        when w.prediction_horizon = '24h' then
                            case b.attempt_count when 1 then 30 when 2 then 120 else 360 end
                        else case b.attempt_count when 1 then 60 when 2 then 360 else 1440 end
                    end
                ) minute) as retry_not_before
            from {mart('ml_game_prediction_windows')} w
            left join {ops('prediction_batch_runs')} b using (game_id, prediction_horizon)
        )
        select * except (prediction_count) from windows
        where (prediction_count is null
            or (prediction_count = 0 and as_of_timestamp >= retry_not_before))
            and exists (
                select 1 from {ops('active_deployments')} a
                join {ops('model_versions')} v using (model_version)
                where a.model_name = 'weekly-ppr'
            )
    """


def bootstrap(bq):
    query(bq, f"""
    create schema if not exists `{PROJECT}.{DATASET}` options(location='{LOCATION}');
    create table if not exists {ops('training_datasets')} (
        dataset_version string not null, feature_version string not null,
        snapshot_uri string not null, registered_at timestamp not null,
        observations int64 not null, latest_week int64 not null
    );
    create table if not exists {ops('training_runs')} (
        run_id string not null, started_at timestamp not null, finished_at timestamp,
        git_sha string not null, dataset_version string not null, latest_week int64 not null,
        status string not null, report json, artifact_uri string, decision string, reason string
    ) partition by date(started_at);
    create table if not exists {ops('model_versions')} (
        model_version string not null, model_name string not null, dataset_version string not null,
        feature_version string not null, artifact_uri string not null, created_at timestamp not null
    );
    create table if not exists {ops('active_deployments')} (
        model_name string not null, model_version string, promoted_at timestamp
    );
    merge {ops('active_deployments')} t using (select 'weekly-ppr' as model_name) s
    on t.model_name = s.model_name
    when not matched then insert (model_name) values (s.model_name);
    create table if not exists {ops('training_lease')} (name string not null, owner string, expires_at timestamp);
    merge {ops('training_lease')} t using (select 'weekly-ppr' as name) s
    on t.name = s.name when not matched then insert (name) values (s.name);
    """)
    query(bq, f"""
    create table if not exists {ops('player_week_predictions')} (
        player_id string not null, game_id string not null, season int64 not null, week int64 not null,
        position string, prediction_timestamp timestamp not null, prediction_cutoff timestamp not null,
        predicted_ppr float64 not null, model_version string not null, news_coverage string not null,
        feature_group string not null,
        missing_features array<string>, actual_ppr float64, prediction_error float64,
        prediction_horizon string, as_of_timestamp timestamp, kickoff_ts_utc timestamp
    ) partition by date(prediction_timestamp) cluster by season, week, game_id;
    alter table {ops('player_week_predictions')}
        add column if not exists prediction_horizon string,
        add column if not exists as_of_timestamp timestamp,
        add column if not exists kickoff_ts_utc timestamp;
    create table if not exists {ops('prediction_batch_runs')} (
        game_id string not null, prediction_horizon string not null,
        as_of_timestamp timestamp not null, completed_at timestamp not null,
        prediction_count int64 not null, attempt_count int64
    ) cluster by game_id;
    alter table {ops('prediction_batch_runs')} add column if not exists attempt_count int64;
    -- Legacy rows were generated in the final window. Preserve the existing row bytes.
    merge {ops('prediction_batch_runs')} t
    using (
        select game_id, '1h' as prediction_horizon, min(prediction_cutoff) as as_of_timestamp,
            min(prediction_timestamp) as completed_at, count(*) as prediction_count
        from {ops('player_week_predictions')}
        where prediction_horizon is null
        group by game_id
    ) s on t.game_id = s.game_id and t.prediction_horizon = s.prediction_horizon
    when not matched then insert (game_id, prediction_horizon, as_of_timestamp, completed_at, prediction_count)
    values (s.game_id, s.prediction_horizon, s.as_of_timestamp, s.completed_at, s.prediction_count);
    create or replace view {ops('due_prediction_horizons')} as
    {due_prediction_sql()};
    create or replace view {ops('prediction_history')} as
    select p.* except (prediction_horizon, as_of_timestamp, kickoff_ts_utc),
        coalesce(p.prediction_horizon, '1h') as prediction_horizon,
        coalesce(p.as_of_timestamp, p.prediction_cutoff) as as_of_timestamp,
        coalesce(p.kickoff_ts_utc, timestamp_add(p.prediction_cutoff, interval 1 hour)) as kickoff_ts_utc
    from {ops('player_week_predictions')} p;
    create or replace view {ops('prediction_outcomes')} as
    select p.* except (actual_ppr, prediction_error),
        coalesce(o.fantasy_points_ppr, p.actual_ppr) as actual_ppr,
        p.predicted_ppr - coalesce(o.fantasy_points_ppr, p.actual_ppr) as prediction_error
    from {ops('prediction_history')} p
    left join {mart('ml_observed_player_games')} o
        on p.player_id = o.player_id and p.game_id = o.game_id and o.label_available_at <= current_timestamp();
    create or replace view {ops('weekly_prediction_monitoring')} as
    select p.season, p.week, p.model_version, p.prediction_horizon, p.position,
        count(*) as predictions, count(p.actual_ppr) as scored_predictions,
        avg(abs(p.prediction_error)) as mae, sqrt(avg(pow(p.prediction_error, 2))) as rmse,
        safe_divide(countif(p.news_coverage = 'full'), count(*)) as full_news_coverage_rate,
        max(p.prediction_timestamp) as latest_prediction_at,
        max(v.created_at) as last_trained_at
    from {ops('prediction_outcomes')} p
    join {ops('model_versions')} v using (model_version)
    group by grouping sets ((p.season, p.week, p.model_version, p.prediction_horizon, p.position),
                            (p.season, p.week, p.model_version, p.prediction_horizon));
    create or replace view {ops('weekly_feature_missingness')} as
    with totals as (
        select season, week, model_version, prediction_horizon, count(*) as predictions
        from {ops('prediction_outcomes')} group by 1, 2, 3, 4
    ), missing as (
        select p.season, p.week, p.model_version, p.prediction_horizon, feature, count(*) as missing_predictions
        from {ops('prediction_outcomes')} p, unnest(p.missing_features) feature
        group by 1, 2, 3, 4, 5
    )
    select m.*, t.predictions, safe_divide(m.missing_predictions, t.predictions) as missing_rate
    from missing m join totals t using (season, week, model_version, prediction_horizon);
    create or replace view {ops('model_comparison')} as
    select r.run_id, r.latest_week, r.finished_at, r.decision,
        json_value(m, '$.cohort') as cohort,
        json_value(m, '$.feature_group') as feature_group,
        json_value(m, '$.algorithm') as algorithm,
        json_value(m, '$.stage') as stage,
        json_value(m, '$.position') as position,
        safe_cast(json_value(m, '$.observations') as int64) as observations,
        safe_cast(json_value(m, '$.weeks') as int64) as weeks,
        safe_cast(json_value(m, '$.mae') as float64) as mae,
        safe_cast(json_value(m, '$.rmse') as float64) as rmse,
        safe_cast(json_value(m, '$.r2') as float64) as r2
    from {ops('training_runs')} r, unnest(json_query_array(r.report, '$.comparison')) m;
    create or replace view {ops('training_data_freshness')} as
    select
        max(label_available_at) as latest_estimated_label_availability,
        count(*) as labeled_player_games, countif(news_coverage = 'full') as full_coverage_rows
    from {mart('ml_player_week_features')};
    """)


def dumps(value):
    return json.dumps(value, allow_nan=False)


if __name__ == "__main__":
    bootstrap(client())
