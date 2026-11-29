import argparse
import logging
from functools import lru_cache

import numpy as np
from google.cloud import storage

from ml.config import ARTIFACT_BUCKET, PROJECT
from ml.features import CATEGORICAL, NEWS, STATS
from ml.predict import load_artifact, score
from ml.warehouse import active_deployment, client, data_frame, dumps, mart, ops, query

LOGGER = logging.getLogger(__name__)


@lru_cache(maxsize=2)
def artifact(uri):
    return load_artifact(uri, storage.Client(project=PROJECT), ARTIFACT_BUCKET)


def upcoming(bq, player_games=None):
    filter_keys = ""
    params = {}
    if player_games is not None:
        filter_keys = """
            and exists (select 1 from unnest(json_query_array(@keys)) k
                where json_value(k, '$.player_id') = i.player_id and json_value(k, '$.game_id') = i.game_id)
        """
        params["keys"] = dumps(player_games)
    return data_frame(query(bq, f"""
        select i.* from {mart('ml_player_week_inference')} i
        where prediction_cutoff <= current_timestamp() and kickoff_ts_utc > current_timestamp()
        {filter_keys}
        order by kickoff_ts_utc, game_id, player_id
    """, **params))


def predictions(frame, deployment):
    bundle = artifact(deployment.artifact_uri)
    points = score(bundle, frame)
    if not np.isfinite(points).all():
        raise RuntimeError("Model returned a non-finite prediction")
    output = []
    for index, row in frame.iterrows():
        missing = row[CATEGORICAL + STATS + NEWS].isna()
        output.append({
            "player_id": row.player_id, "game_id": row.game_id,
            "season": int(row.season), "week": int(row.week), "position": row.position,
            "prediction_cutoff": row.prediction_cutoff.isoformat(),
            "kickoff": row.kickoff_ts_utc.isoformat(),
            "predicted_ppr": float(points.loc[index]), "news_coverage": row.news_coverage,
            "model_version": deployment.model_version, "missing_features": missing.index[missing].tolist(),
            "feature_group": "news" if bundle.get("news") is not None and row.news_coverage == "full" else "stats",
        })
    return output


def batch(bq):
    deployment = active_deployment(bq)
    if deployment is None:
        LOGGER.info("Skipping batch: no active model")
        return
    frame = upcoming(bq)
    if frame.empty:
        LOGGER.info("Skipping batch: no eligible player-games in the pregame window")
        return
    output = predictions(frame, deployment)
    # A stable key preserves the first prediction, including on scheduler retries.
    rows = query(bq, f"""
        merge {ops('player_week_predictions')} t
        using (
            select json_value(r, '$.player_id') as player_id, json_value(r, '$.game_id') as game_id,
                cast(json_value(r, '$.season') as int64) as season,
                cast(json_value(r, '$.week') as int64) as week,
                json_value(r, '$.position') as position,
                timestamp(json_value(r, '$.prediction_cutoff')) as prediction_cutoff,
                cast(json_value(r, '$.predicted_ppr') as float64) as predicted_ppr,
                json_value(r, '$.model_version') as model_version,
                json_value(r, '$.news_coverage') as news_coverage,
                json_value(r, '$.feature_group') as feature_group,
                json_value_array(r, '$.missing_features') as missing_features
            from unnest(json_query_array(@rows)) r
            where current_timestamp() < timestamp(json_value(r, '$.kickoff'))
        ) s
        on t.player_id = s.player_id and t.game_id = s.game_id
        when not matched then insert (
            player_id, game_id, season, week, position, prediction_timestamp, prediction_cutoff,
            predicted_ppr, model_version, news_coverage, feature_group, missing_features
        ) values (
            s.player_id, s.game_id, s.season, s.week, s.position, current_timestamp(),
            s.prediction_cutoff, s.predicted_ppr, s.model_version, s.news_coverage, s.feature_group, s.missing_features
        );
        select @@row_count as inserted;
    """, rows=dumps(output))
    LOGGER.info("Inserted %s first-time predictions", next(iter(rows)).inserted)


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
