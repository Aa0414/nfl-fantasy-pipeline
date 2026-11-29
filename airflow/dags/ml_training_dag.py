"""Train on successfully built weekly stats; run pregame batch inference separately."""
from datetime import timedelta

import pendulum
from airflow.sdk import CronTriggerTimetable, dag, task

from dbt_config import ML_STATS_READY

PROJECT = "ba882-team03-kalshi"
REGION = "us-central1"


def run_cloud_job(environment_key, default, timeout):
    import logging
    import os

    from google.cloud import run_v2

    job = os.environ.get(environment_key, default)
    name = f"projects/{PROJECT}/locations/{REGION}/jobs/{job}"
    operation = run_v2.JobsClient().run_job(name=name)
    logging.info("Cloud Run job %s operation %s", name, operation.operation.name)
    execution = operation.result(timeout=timeout)
    if execution.succeeded_count != execution.task_count or execution.failed_count:
        raise RuntimeError(f"Cloud Run execution {execution.name} did not finish all tasks successfully")
    logging.info("Cloud Run execution %s completed", execution.name)


@dag(
    dag_id="nfl_ml_training",
    schedule=[ML_STATS_READY],
    start_date=pendulum.datetime(2026, 11, 1, tz="America/New_York"),
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=True,
    default_args={"retries": 1, "retry_delay": timedelta(minutes=10)},
    tags=["nfl", "ml", "cloud-run"],
)
def nfl_ml_training():
    @task(execution_timeout=timedelta(minutes=115))
    def train_models():
        run_cloud_job("NFL_TRAIN_JOB", "nfl-ml-train", timeout=6500)

    train_models()


@dag(
    dag_id="nfl_ml_batch",
    schedule=CronTriggerTimetable("*/15 * * * *", timezone="America/New_York"),
    start_date=pendulum.datetime(2026, 11, 1, tz="America/New_York"),
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=True,
    default_args={"retries": 1, "retry_delay": timedelta(minutes=2)},
    tags=["nfl", "ml", "cloud-run"],
)
def nfl_ml_batch():
    @task.short_circuit
    def game_window_open():
        from google.cloud import bigquery

        client = bigquery.Client(project=PROJECT, location=REGION)
        result = client.query(f"""
            select exists (
                select 1 from `{PROJECT}.mart.dim_game`
                where game_type = 'REG' and not is_played
                    and kickoff_ts_utc > current_timestamp()
                    and kickoff_ts_utc <= timestamp_add(current_timestamp(), interval 1 hour)
            ) as open
        """, location=REGION).result()
        return next(iter(result)).open

    @task(execution_timeout=timedelta(minutes=15))
    def predict_games():
        run_cloud_job("NFL_BATCH_JOB", "nfl-ml-batch", timeout=750)

    game_window_open() >> predict_games()


nfl_ml_training()
nfl_ml_batch()
