import argparse
import logging
from datetime import timedelta
from functools import lru_cache

import numpy as np
from google.cloud import storage

from ml.config import ARTIFACT_BUCKET, PROJECT
from ml.features import CATEGORICAL, NEWS, STATS
from ml.predict import load_artifact, score
from ml.warehouse import active_deployment, client, data_frame, dumps, ops, mart, query

LOGGER = logging.getLogger(__name__)
PROVENANCE = ("latest_history_available_at", "latest_headline_published_at", "latest_headline_ingested_at")


@lru_cache(maxsize=2)
def artifact(uri):
    return load_artifact(uri, storage.Client(project=PROJECT), ARTIFACT_BUCKET)


def upcoming(bq, player_games):
    return data_frame(query(bq, f"""
        select i.* from {mart('ml_player_week_inference')} i
        join unnest(json_query_array(@keys)) k
            on json_value(k, '$.player_id') = i.player_id and json_value(k, '$.game_id') = i.game_id
    """, keys=dumps(player_games)))


def due_features(bq):
    # A left join lets the transaction record empty attempts and apply retry backoff.
    # Both views use the same warehouse clock and source snapshot for this query.
    return data_frame(query(bq, f"""
        select w.game_id as window_game_id, w.prediction_horizon as window_horizon,
            w.kickoff_ts_utc as window_kickoff, w.as_of_timestamp as window_as_of, i.*
        from {ops('due_prediction_horizons')} w
        left join {mart('ml_player_week_inference')} i
            on w.game_id = i.game_id and w.prediction_horizon = i.prediction_horizon
    """))


def predictions(frame, deployment):
    if frame.duplicated(["player_id", "game_id", "prediction_horizon"]).any():
        raise RuntimeError("Duplicate player-game horizon in feature results")
    lead_time = frame.kickoff_ts_utc - frame.as_of_timestamp
    if lead_time.isna().any() or (lead_time.le(timedelta(0)) | lead_time.gt(timedelta(days=7))).any():
        raise RuntimeError("Feature rows are outside the seven-day window before kickoff")
    if frame.latest_history_available_at.isna().any():
        raise RuntimeError("Missing prior-stat feature provenance")
    for field in PROVENANCE:
        if frame[field].gt(frame.as_of_timestamp).any():
            raise RuntimeError(f"{field} exceeds the prediction as-of time")

    bundle = artifact(deployment.artifact_uri)
    points = score(bundle, frame)
    if not np.isfinite(points).all():
        raise RuntimeError("Model returned a non-finite prediction")
    output = []
    for index, row in frame.iterrows():
        missing = row[CATEGORICAL + STATS + NEWS].isna()
        as_of = row.as_of_timestamp.isoformat()
        output.append({
            "player_id": row.player_id, "game_id": row.game_id,
            "season": int(row.season), "week": int(row.week), "position": row.position,
            "prediction_cutoff": as_of, "prediction_timestamp": as_of, "as_of_timestamp": as_of,
            "kickoff_ts_utc": row.kickoff_ts_utc.isoformat(),
            "prediction_horizon": row.prediction_horizon,
            "predicted_ppr": float(points.loc[index]), "news_coverage": row.news_coverage,
            "model_version": deployment.model_version, "missing_features": missing.index[missing].tolist(),
            "feature_group": "news" if bundle.get("news") is not None and row.news_coverage == "full" else "stats",
        })
    return output


def write_batch(bq, windows, output):
    return next(iter(query(bq, f"""
        declare inserted int64;
        begin transaction;
        -- Serialize insert-only batches, including manual jobs racing Airflow.
        delete from {ops('prediction_batch_runs')} where false;

        create temp table commit_windows as
        select d.game_id, d.prediction_horizon, timestamp(json_value(w, '$.as_of')) as as_of_timestamp
        from {ops('due_prediction_horizons')} d
        join unnest(json_query_array(@windows)) w
            on d.game_id = json_value(w, '$.game_id')
            and d.prediction_horizon = json_value(w, '$.horizon')
            and d.kickoff_ts_utc = timestamp(json_value(w, '$.kickoff'))
        where timestamp(json_value(w, '$.as_of')) <= d.as_of_timestamp
            and (d.retry_not_before is null
                or timestamp(json_value(w, '$.as_of')) >= d.retry_not_before);

        create temp table commit_predictions as
        select json_value(r, '$.player_id') as player_id, w.game_id, w.prediction_horizon,
            w.as_of_timestamp, timestamp(json_value(r, '$.kickoff_ts_utc')) as kickoff_ts_utc,
            cast(json_value(r, '$.season') as int64) as season,
            cast(json_value(r, '$.week') as int64) as week,
            json_value(r, '$.position') as position,
            cast(json_value(r, '$.predicted_ppr') as float64) as predicted_ppr,
            json_value(r, '$.model_version') as model_version,
            json_value(r, '$.news_coverage') as news_coverage,
            json_value(r, '$.feature_group') as feature_group,
            json_value_array(r, '$.missing_features') as missing_features
        from commit_windows w
        join unnest(json_query_array(@rows)) r
            on w.game_id = json_value(r, '$.game_id')
            and w.prediction_horizon = json_value(r, '$.prediction_horizon')
            and w.as_of_timestamp = timestamp(json_value(r, '$.as_of_timestamp'))
        where current_timestamp() < timestamp(json_value(r, '$.kickoff_ts_utc'));

        merge {ops('player_week_predictions')} t
        using commit_predictions s
        on t.player_id = s.player_id and t.game_id = s.game_id
            and coalesce(t.prediction_horizon, '1h') = s.prediction_horizon
        when not matched then insert (
            player_id, game_id, season, week, position, prediction_timestamp, prediction_cutoff,
            predicted_ppr, model_version, news_coverage, feature_group, missing_features,
            prediction_horizon, as_of_timestamp, kickoff_ts_utc
        ) values (
            s.player_id, s.game_id, s.season, s.week, s.position, s.as_of_timestamp, s.as_of_timestamp,
            s.predicted_ppr, s.model_version, s.news_coverage, s.feature_group, s.missing_features,
            s.prediction_horizon, s.as_of_timestamp, s.kickoff_ts_utc
        );
        set inserted = @@row_count;

        merge {ops('prediction_batch_runs')} t
        using (
            select w.game_id, w.prediction_horizon, w.as_of_timestamp, count(p.player_id) as prediction_count
            from commit_windows w
            left join commit_predictions p using (game_id, prediction_horizon)
            group by 1, 2, 3
        ) s on t.game_id = s.game_id and t.prediction_horizon = s.prediction_horizon
        when matched and t.prediction_count = 0 then update set
            as_of_timestamp = s.as_of_timestamp, completed_at = current_timestamp(),
            prediction_count = s.prediction_count, attempt_count = coalesce(t.attempt_count, 1) + 1
        when not matched then insert (
            game_id, prediction_horizon, as_of_timestamp, completed_at, prediction_count, attempt_count
        ) values (s.game_id, s.prediction_horizon, s.as_of_timestamp, current_timestamp(), s.prediction_count, 1);
        commit transaction;
        select inserted as inserted, (select count(*) from commit_windows) as attempted_windows;
    """, windows=dumps(windows), rows=dumps(output))))


def batch(bq):
    deployment = active_deployment(bq)
    if deployment is None:
        LOGGER.info("Skipping batch: no active model")
        return
    frame = due_features(bq)
    if frame.empty:
        LOGGER.info("Skipping batch: no forecast horizons are due")
        return
    window_columns = ["window_game_id", "window_horizon", "window_kickoff", "window_as_of"]
    windows = [
        {"game_id": game, "horizon": horizon, "kickoff": kickoff.isoformat(), "as_of": as_of.isoformat()}
        for game, horizon, kickoff, as_of in frame[window_columns].drop_duplicates().itertuples(index=False, name=None)
    ]
    eligible = frame.loc[frame.player_id.notna()]
    output = predictions(eligible, deployment) if not eligible.empty else []
    result = write_batch(bq, windows, output)
    LOGGER.info("Inserted %s snapshots across %s attempted horizons", result.inserted, result.attempted_windows)


def settle(bq):
    query(bq, f"""
        update {ops('player_week_predictions')} p
        set actual_ppr = o.fantasy_points_ppr, prediction_error = p.predicted_ppr - o.fantasy_points_ppr
        from {mart('ml_observed_player_games')} o
        where p.player_id = o.player_id and p.game_id = o.game_id
            and o.label_available_at <= current_timestamp()
            and (p.actual_ppr is distinct from o.fantasy_points_ppr)
    """)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument("--settle", action="store_true")
    args = parser.parse_args()
    settle(client()) if args.settle else batch(client())
