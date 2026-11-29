"""
Airflow DAG nfl_dbt_build: rebuilds staging + mart with dbt (via Cosmos) and runs all dbt tests.
Runs automatically whenever news, players or stats raw data is loaded.
max_active_runs=1 -> if two ingestion DAGs finish together, builds queue instead of overlapping.
"""
from datetime import timedelta

import pendulum
from airflow.sdk.exceptions import AirflowSkipException
from airflow.sdk import Asset, get_current_context, task
from cosmos import DbtDag

from dbt_config import (
    EXECUTION_CONFIG,
    ML_STATS_READY,
    OPERATOR_ARGS,
    PROFILE_CONFIG,
    PROJECT_CONFIG,
    RAW_NEWS,
    RAW_PLAYERS,
    RAW_STATS,
    RENDER_CONFIG,
)

nfl_dbt_build = DbtDag(
    dag_id="nfl_dbt_build",
    project_config=PROJECT_CONFIG,
    profile_config=PROFILE_CONFIG,
    execution_config=EXECUTION_CONFIG,
    render_config=RENDER_CONFIG,
    operator_args=OPERATOR_ARGS,
    schedule=(RAW_NEWS | RAW_PLAYERS | RAW_STATS),
    start_date=pendulum.datetime(2026, 11, 1, tz="America/New_York"),
    catchup=False,
    max_active_runs=1,
    max_active_tasks=1,   # one dbt process at a time (small DEV worker)
    default_args={
        "retries": 1,
        "retry_delay": timedelta(minutes=5),
    },
    tags=["nfl", "dbt", "bigquery"],
)


@task(outlets=[ML_STATS_READY])
def publish_ml_stats_ready():
    """Publish only after a stats-triggered Cosmos build and tests have succeeded."""
    events = get_current_context().get("triggering_asset_events") or {}
    if not any(getattr(asset, "uri", asset) == RAW_STATS.uri and records
               for asset, records in events.items()):
        raise AirflowSkipException("No weekly statistics asset in this dbt run")
    print("Weekly statistics and downstream dbt models are ready for ML")


with nfl_dbt_build:
    dbt_leaves = list(nfl_dbt_build.leaves)
    ready = publish_ml_stats_ready()
    for leaf in dbt_leaves:
        leaf >> ready
