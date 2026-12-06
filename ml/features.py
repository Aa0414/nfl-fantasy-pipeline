import numpy as np
import pandas as pd
from sklearn.base import BaseEstimator, RegressorMixin
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingRegressor, RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from sklearn.utils.validation import check_is_fitted

from ml.config import SEED

TARGET = "fantasy_points_ppr"
KEYS = ["player_id", "game_id"]
CATEGORICAL = ["position", "team", "opponent"]
STATS = [
    "is_home", "ppr_lag_1", "ppr_avg_3", "ppr_avg_5", "ppr_sd_3",
    "targets_avg_3", "receptions_avg_3", "rushing_yards_avg_3", "passing_yards_avg_3",
]
NEWS = ["headline_count", "espn_tag_count", "mean_match_confidence"]
# AI-labelled news (news_ai/): counts of LLM-classified headlines per player, 7 days before cutoff.
AI_NEWS = [
    "ai_headline_count", "ai_injury_negative", "ai_injury_severity_max", "ai_return_count",
    "ai_role_up", "ai_role_down", "ai_net_direction", "ai_noise_share",
]
# Extra columns each feature group adds on top of CATEGORICAL + STATS.
GROUPS = {"stats": [], "news": NEWS, "ai_news": AI_NEWS}
ALGORITHMS = ("rolling_mean", "ridge", "random_forest", "gradient_boosting")


class RollingMean(RegressorMixin, BaseEstimator):
    def fit(self, X, y):
        self.n_features_in_ = X.shape[1]
        return self

    def predict(self, X):
        check_is_fitted(self)
        return np.asarray(X).ravel()


def inputs(frame, group):
    columns = CATEGORICAL + STATS + GROUPS[group]
    result = frame.loc[:, columns].copy()
    for column in result.columns.difference(CATEGORICAL):
        result[column] = pd.to_numeric(result[column], errors="raise").astype(float)
    for column in CATEGORICAL:
        result[column] = result[column].astype(object).where(result[column].notna(), np.nan)
    return result


def model(algorithm, group):
    if algorithm == "rolling_mean":
        return Pipeline([
            ("average", ColumnTransformer([
                ("ppr", SimpleImputer(strategy="median", keep_empty_features=True), ["ppr_avg_3"]),
            ])),
            ("regressor", RollingMean()),
        ])
    estimator = {
        "ridge": Ridge(alpha=10.0),
        "random_forest": RandomForestRegressor(
            n_estimators=100, min_samples_leaf=8, n_jobs=2, random_state=SEED
        ),
        "gradient_boosting": HistGradientBoostingRegressor(
            max_iter=120, max_leaf_nodes=15, random_state=SEED, early_stopping=False
        ),
    }[algorithm]
    preprocessor = ColumnTransformer([
        ("numeric", Pipeline([
            ("impute", SimpleImputer(strategy="median", add_indicator=True, keep_empty_features=True)),
            ("scale", StandardScaler()),
        ]), STATS + GROUPS[group]),
        ("categories", Pipeline([
            ("impute", SimpleImputer(strategy="most_frequent", keep_empty_features=True)),
            ("encode", OneHotEncoder(handle_unknown="ignore", sparse_output=False)),
        ]), CATEGORICAL),
    ])
    return Pipeline([("preprocess", preprocessor), ("regressor", estimator)])


def training_frame(frame):
    frame = frame.copy()
    required = KEYS + ["season", "week", TARGET, "prediction_cutoff", "label_available_at",
                       "news_coverage"] + CATEGORICAL + STATS + NEWS
    if missing := set(required) - set(frame.columns):
        raise ValueError(f"Missing training fields: {sorted(missing)}")
    for column in ("prediction_cutoff", "label_available_at"):
        frame[column] = pd.to_datetime(frame[column], utc=True, format="mixed")
    frame[TARGET] = pd.to_numeric(frame[TARGET], errors="raise")
    mandatory = KEYS + ["season", "week", "prediction_cutoff", "label_available_at", "ppr_avg_3"]
    if frame[mandatory].isna().any().any() or frame.duplicated(KEYS).any():
        raise ValueError("Missing required features or duplicate player-game keys")
    if not np.isfinite(frame[TARGET]).all() or (frame.label_available_at <= frame.prediction_cutoff).any():
        raise ValueError("Invalid labels or label availability timestamps")
    for column in ("latest_history_available_at", "latest_headline_published_at", "latest_headline_ingested_at"):
        if column in frame:
            available = pd.to_datetime(frame[column], utc=True, format="mixed")
            if available.gt(frame.prediction_cutoff).any():
                raise ValueError(f"{column} exceeds the prediction cutoff")
    if not frame.news_coverage.isin(["full", "partial", "none"]).all():
        raise ValueError("Invalid news coverage")
    covered = frame.news_coverage.eq("full")
    full = frame.loc[covered, NEWS].apply(pd.to_numeric, errors="raise")
    if (full[NEWS[:2]].isna().any().any() or frame.loc[~covered, NEWS].notna().any().any()
            or full.espn_tag_count.lt(0).any() or full.espn_tag_count.gt(full.headline_count).any()):
        raise ValueError("Inconsistent news coverage")
    return frame.sort_values(["season", "week", "prediction_cutoff"] + KEYS).reset_index(drop=True)
