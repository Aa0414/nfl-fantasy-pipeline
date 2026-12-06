from dataclasses import dataclass

import numpy as np
import pandas as pd
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score

from ml.config import MIN_SELECTION_WEEKS, MIN_TEST_ROWS, MIN_TRAIN_ROWS, MIN_TRAIN_WEEKS
from ml.features import ALGORITHMS, KEYS, TARGET, inputs, model


class InsufficientData(ValueError):
    pass


def week_keys(frame):
    return frame.season.astype(int) * 100 + frame.week.astype(int)


def week_ranges(frame):
    return sorted(int(week) for week in week_keys(frame).unique())


def temporal_folds(frame):
    weeks = week_keys(frame)
    for week in week_ranges(frame):
        test = frame.loc[weeks.eq(week)]
        train = frame.loc[weeks.lt(week) & frame.label_available_at.le(test.prediction_cutoff.min())]
        yield week, train, test


def eligible(train, test):
    return (len(train) >= MIN_TRAIN_ROWS and len(test) >= MIN_TEST_ROWS
            and len(week_ranges(train)) >= MIN_TRAIN_WEEKS)


def metrics(actual, predicted):
    n = len(actual)
    return {
        "observations": n,
        "mae": float(mean_absolute_error(actual, predicted)),
        "rmse": float(np.sqrt(mean_squared_error(actual, predicted))),
        "r2": float(r2_score(actual, predicted)) if n >= 10 and np.ptp(actual) > 0 else None,
    }


@dataclass
class Evaluation:
    predictions: pd.DataFrame
    training_weeks: dict
    final_week: int
    selected: dict
    holdout_train: pd.DataFrame
    holdout: pd.DataFrame


def evaluate(frame, news_groups=("news",)):
    """news_groups: feature groups compared with stats on the news-covered cohort."""
    folds = list(temporal_folds(frame))
    final_week, holdout_train, holdout = folds[-1] if folds else (None, frame, frame)
    if not eligible(holdout_train, holdout):
        raise InsufficientData("Latest week needs at least 25 labels and four earlier weeks / 100 labels")

    rows = []
    training_weeks = {}
    selected = {}
    for cohort in ("all", "covered"):
        groups = ("stats",) if cohort == "all" else ("stats", *news_groups)
        cohort_folds = []
        for week, train, test in folds:
            if cohort == "covered":
                train = train.loc[train.news_coverage.eq("full")]
                test = test.loc[test.news_coverage.eq("full")]
            if eligible(train, test):
                cohort_folds.append((week, train, test))
        selection_weeks = [week for week, _, _ in cohort_folds if week != final_week]
        if len(selection_weeks) < MIN_SELECTION_WEEKS and cohort == "covered":
            continue
        if len(selection_weeks) < MIN_SELECTION_WEEKS:
            # A first baseline evaluation can run before algorithm selection is possible.
            selected[cohort, "stats"] = "rolling_mean"
        for week, train, test in cohort_folds:
            stage = "holdout" if week == final_week else "selection"
            training_weeks[f"{cohort}:{week}"] = week_ranges(train)
            for group in groups:
                for algorithm in ALGORITHMS:
                    if group != "stats" and algorithm == "rolling_mean":
                        continue
                    pipeline = model(algorithm, group).fit(inputs(train, group), train[TARGET])
                    predictions = test[KEYS + ["season", "week", "position", TARGET]].copy()
                    predictions = predictions.assign(
                        predicted_ppr=pipeline.predict(inputs(test, group)), cohort=cohort,
                        feature_group=group, algorithm=algorithm, stage=stage,
                    )
                    rows.append(predictions)
    predictions = pd.concat(rows, ignore_index=True)
    scores = summarize(predictions.loc[predictions.stage.eq("selection")])
    for (cohort, group), subset in scores.groupby(["cohort", "feature_group"]):
        selected.setdefault((cohort, group), subset.sort_values(["mae", "rmse", "algorithm"]).iloc[0].algorithm)
    return Evaluation(predictions, training_weeks, final_week, selected, holdout_train, holdout)


def summarize(predictions, by_position=False):
    keys = ["cohort", "feature_group", "algorithm", "stage"]
    if by_position:
        keys.append("position")
    rows = []
    for values, subset in predictions.groupby(keys, dropna=False):
        rows.append({
            **dict(zip(keys, values)),
            **metrics(subset[TARGET].to_numpy(), subset.predicted_ppr),
            "weeks": len(week_ranges(subset)),
        })
    return pd.DataFrame(rows, columns=keys + ["observations", "mae", "rmse", "r2", "weeks"])
