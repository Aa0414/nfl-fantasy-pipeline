import os
import re

FEATURE_VERSION = "ppr-pregame-v1"
SEED = 882
MIN_TRAIN_WEEKS = 4
MIN_TRAIN_ROWS = 100
MIN_SELECTION_WEEKS = 2
MIN_TEST_ROWS = 25
MIN_IMPROVEMENT = 0.01


def identifier(name, default):
    value = os.environ.get(name, default)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError(f"Invalid BigQuery identifier in {name}")
    return value


PROJECT = identifier("NFL_PROJECT", "ba882-team03-kalshi")
MART = identifier("NFL_MART_DATASET", "mart")
DATASET = identifier("NFL_MLOPS_DATASET", "mlops")
LOCATION = identifier("NFL_BQ_LOCATION", "us-central1")
ARTIFACT_BUCKET = os.environ.get("NFL_ARTIFACT_BUCKET", "ba882-nfl-kalshi-raw")
