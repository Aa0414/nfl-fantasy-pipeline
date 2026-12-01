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
    def predictions_due():
        import os
        import re

        from google.cloud import bigquery

        dataset = os.environ.get("NFL_MLOPS_DATASET", "mlops")
        if not re.fullmatch(r"[A-Za-z0-9_]+", dataset):
            raise ValueError("Invalid NFL_MLOPS_DATASET")
        client = bigquery.Client(project=PROJECT, location=REGION)
        result = client.query(f"""
            select exists (
                select 1 from `{PROJECT}.{dataset}.due_prediction_horizons`
            ) as predictions_due
        """, location=REGION).result()
        return next(iter(result)).predictions_due

    @task(execution_timeout=timedelta(minutes=15))
    def predict_games():
        run_cloud_job("NFL_BATCH_JOB", "nfl-ml-batch", timeout=750)

    predictions_due() >> predict_games()


nfl_ml_training()
nfl_ml_batch()
