from pathlib import Path
from tempfile import TemporaryDirectory

import joblib
import pandas as pd

from ml.config import FEATURE_VERSION
from ml.features import inputs


def score(bundle, frame):
    if bundle["feature_version"] != FEATURE_VERSION:
        raise ValueError("The model artifact requires an incompatible feature version")
    result = pd.Series(bundle["stats"].predict(inputs(frame, "stats")), index=frame.index)
    if bundle.get("news") is not None:
        covered = frame.news_coverage.eq("full")
        if covered.any():
            result.loc[covered] = bundle["news"].predict(inputs(frame.loc[covered], "news"))
    return result


def load_artifact(path, storage_client=None, expected_bucket=None):
    if path.startswith("gs://"):
        bucket, _, name = path[5:].partition("/")
        if bucket != expected_bucket or not name.startswith("mlops/models/") or not name.endswith(".joblib"):
            raise ValueError("Unexpected model artifact URI")
        with TemporaryDirectory() as temp:
            local = Path(temp) / "bundle.joblib"
            storage_client.bucket(bucket).blob(name).download_to_filename(str(local))
            return joblib.load(local)
    return joblib.load(path)
