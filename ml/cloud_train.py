import hashlib
import io
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pandas as pd
from google.api_core.exceptions import PreconditionFailed
from google.cloud import storage

from ml.batch import settle
from ml.config import ARTIFACT_BUCKET, FEATURE_VERSION, MART, PROJECT
from ml.evaluate import InsufficientData
from ml.predict import load_artifact
from ml.train import train
from ml.warehouse import active_deployment, client, data_frame, dumps, mart, ops, query

LOGGER = logging.getLogger(__name__)


def upload(bucket, name, path, content_type):
    try:
        bucket.blob(name).upload_from_filename(str(path), content_type=content_type, if_generation_match=0)
    except PreconditionFailed:
        LOGGER.info("Reusing immutable artifact %s", name)
    return f"gs://{bucket.name}/{name}"


def fresh_features(bq):
    raw = bq.get_table(f"{PROJECT}.raw.player_week_raw")
    features = bq.get_table(f"{PROJECT}.{MART}.ml_player_week_features")
    max_age = timedelta(hours=int(os.environ.get("NFL_STATS_MAX_AGE_HOURS", "48")))
    if datetime.now(timezone.utc) - raw.modified > max_age:
        raise InsufficientData("Raw weekly stats are stale")
    if features.modified < raw.modified:
        raise RuntimeError("ML feature build predates the raw stats load")
    return raw.modified


def collect(bq):
    modified = fresh_features(bq)
    frame = data_frame(query(bq, f"""
        with completed_weeks as (
            select season, week from {mart('dim_game')}
            where game_type = 'REG'
            group by season, week
            having countif(not is_played or kickoff_ts_utc is null) = 0
        )
        select f.* from {mart('ml_player_week_features')} f
        join completed_weeks using (season, week)
        where f.label_available_at <= current_timestamp()
        order by season, week, player_id, game_id
    """))
    if fresh_features(bq) != modified:
        raise RuntimeError("Raw stats changed during feature extraction")
    if frame.empty:
        raise InsufficientData("No labeled player-games in completed weeks")
    return frame, int((frame.season * 100 + frame.week).max())


def register_dataset(bq, dataset_version, snapshot, count, week):
    query(bq, f"""
        merge {ops('training_datasets')} t using (select @dataset as dataset_version) s
        on t.dataset_version = s.dataset_version
        when not matched then insert values (
            @dataset, @version, @snapshot, current_timestamp(), cast(@count as int64), cast(@week as int64))
    """, dataset=dataset_version, version=FEATURE_VERSION, snapshot=snapshot, count=str(count), week=str(week))


def initialize_run(bq, run_id, dataset_version, sha, week):
    query(bq, f"""
        merge {ops('training_runs')} t using (select @run as run_id) s on t.run_id = s.run_id
        when matched and t.status in ('failed', 'skipped') then update set
            started_at = current_timestamp(), finished_at = null, status = 'running', reason = null
        when not matched then insert (run_id, started_at, git_sha, dataset_version, latest_week, status)
            values (@run, current_timestamp(), @sha, @dataset, cast(@week as int64), 'running')
    """, run=run_id, sha=sha, dataset=dataset_version, week=str(week))


def finish_run(bq, run_id, status, reason):
    query(bq, f"""
        update {ops('training_runs')}
        set status = @status, reason = @reason, finished_at = current_timestamp()
        where run_id = @run and status = 'running'
    """, status=status, reason=reason, run=run_id)


def register_model(bq, run_id, dataset_version, uri, report, expected_active):
    result = query(bq, f"""
        declare should_promote bool default false;
        begin transaction;
        if exists (select 1 from {ops('training_runs')} where run_id = @run and status = 'running') then
            merge {ops('model_versions')} t using (select @run as model_version) s
            on t.model_version = s.model_version
            when not matched then insert values
                (@run, 'weekly-ppr', @dataset, @version, @uri, current_timestamp());
            set should_promote = @decision = 'promoted' and exists (
                select 1 from {ops('active_deployments')} where model_name = 'weekly-ppr'
                and coalesce(model_version, '') = @expected
            );
            if should_promote then
                update {ops('active_deployments')}
                set model_version = @run, promoted_at = current_timestamp()
                where model_name = 'weekly-ppr';
            end if;
            update {ops('training_runs')} set status = 'succeeded', finished_at = current_timestamp(),
                report = parse_json(@report), artifact_uri = @uri,
                decision = if(should_promote, 'promoted', 'retained'),
                reason = if(@decision = 'promoted' and not should_promote,
                    'Deployment changed during training', @reason)
            where run_id = @run;
        end if;
        commit transaction;
        select decision, reason from {ops('training_runs')} where run_id = @run;
    """, run=run_id, dataset=dataset_version, version=FEATURE_VERSION, uri=uri, report=dumps(report),
        decision=report["decision"], reason=report["decision_reason"], expected=expected_active)
    deployment = next(iter(result))
    LOGGER.info("Run %s: %s (%s)", run_id, deployment.decision, deployment.reason)


def run():
    bq = client()
    owner = os.environ.get("CLOUD_RUN_EXECUTION") or uuid4().hex
    rows = query(bq, f"""
        update {ops('training_lease')} set owner = @owner,
            expires_at = timestamp_add(current_timestamp(), interval 55 minute)
        where name = 'weekly-ppr' and (owner is null or owner = @owner or expires_at <= current_timestamp());
        select @@row_count as acquired;
    """, owner=owner)
    if next(iter(rows)).acquired != 1:
        LOGGER.info("Skipping training: another execution holds the training lease")
        return
    try:
        run_leased(bq)
    finally:
        query(bq, f"""
            update {ops('training_lease')} set owner = null, expires_at = null
            where name = 'weekly-ppr' and owner = @owner
        """, owner=owner)


def run_leased(bq):
    sha = os.environ.get("NFL_GIT_SHA", "")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Set NFL_GIT_SHA to the full Git commit of the training image")
    gcs = storage.Client(project=PROJECT)
    bucket = gcs.bucket(ARTIFACT_BUCKET)
    try:
        frame, week = collect(bq)
    except InsufficientData as error:
        LOGGER.info("Skipping training: %s", error)
        return
    settle(bq)
    previous = query(bq, f"""
        select run_id from {ops('training_runs')}
        where status = 'succeeded' and latest_week >= cast(@week as int64) limit 1
    """, week=str(week))
    if next(iter(previous), None):
        LOGGER.info("Skipping training: no new completed labeled week after the last successful run")
        return

    # Hash and train from the same CSV bytes that operators can download to reproduce the run.
    csv = frame.to_csv(index=False).encode()
    dataset_version = hashlib.sha256(FEATURE_VERSION.encode() + csv).hexdigest()
    run_id = hashlib.sha256(f"{sha}:{dataset_version}".encode()).hexdigest()
    with TemporaryDirectory() as temp:
        output = Path(temp)
        source = output / "features.csv"
        source.write_bytes(csv)
        snapshot = upload(bucket, f"mlops/datasets/{dataset_version}.csv", source, "text/csv")
        register_dataset(bq, dataset_version, snapshot, len(frame), week)
        initialize_run(bq, run_id, dataset_version, sha, week)
        try:
            active_row = active_deployment(bq)
            active = load_artifact(active_row.artifact_uri, gcs, ARTIFACT_BUCKET) if active_row else None
            frozen_frame = pd.read_csv(io.BytesIO(csv), dtype={"player_id": str, "game_id": str})
            report = train(frozen_frame, output, active)
            report["comparison"] = []
            for filename in ("comparison.csv", "by_position.csv"):
                comparison = pd.read_csv(output / filename)
                report["comparison"].extend(json.loads(comparison.to_json(orient="records")))
            for filename in ("comparison.csv", "by_position.csv", "out_of_sample_predictions.csv", "report.json"):
                upload(bucket, f"mlops/reports/{run_id}/{filename}", output / filename, "application/octet-stream")
            uri = upload(bucket, f"mlops/models/{run_id}/model.joblib", output / "model.joblib",
                         "application/octet-stream")
            register_model(bq, run_id, dataset_version, uri, report, active_row.model_version if active_row else "")
        except InsufficientData as error:
            finish_run(bq, run_id, "skipped", str(error))
            LOGGER.info("Skipping training: %s", error)
        except Exception as error:
            finish_run(bq, run_id, "failed", type(error).__name__)
            raise


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run()
