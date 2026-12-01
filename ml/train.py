import argparse
import json
from pathlib import Path

import joblib
import pandas as pd

from ml.config import FEATURE_VERSION, MIN_IMPROVEMENT
from ml.evaluate import evaluate, metrics, summarize, week_ranges
from ml.features import TARGET, inputs, model, training_frame
from ml.predict import score


def improves(candidate, reference, minimum=MIN_IMPROVEMENT):
    return reference > 0 and candidate <= reference * (1 - minimum)


def promotion_decision(candidate, rolling, active=None):
    if not improves(candidate["mae"], rolling["mae"]) or candidate["rmse"] > rolling["rmse"]:
        return "retained", "Candidate did not reduce rolling-baseline MAE by 1% without increasing RMSE"
    if active is not None and (
        not improves(candidate["mae"], active["mae"]) or candidate["rmse"] > active["rmse"]
    ):
        return "retained", "Candidate did not reduce active-model MAE by 1% without increasing RMSE"
    return "promoted", "Candidate passed latest-week MAE and RMSE gates"


def _paired_news(result, summary):
    covered = summary.loc[summary.cohort.eq("covered")].set_index(
        ["feature_group", "algorithm", "stage"]
    )
    news_name = result.selected.get(("covered", "news"))
    stats_name = result.selected.get(("covered", "stats"))
    if not news_name or not stats_name:
        return None
    for stage in ("selection", "holdout"):
        news_key, stats_key = ("news", news_name, stage), ("stats", stats_name, stage)
        if news_key not in covered.index or stats_key not in covered.index:
            return None
        news, stats = covered.loc[news_key], covered.loc[stats_key]
        if not improves(news.mae, stats.mae) or news.rmse > stats.rmse:
            return None
    return news_name


def train(frame, output, active=None):
    frame = training_frame(frame)
    result = evaluate(frame)
    predictions = result.predictions
    summary = summarize(predictions)
    rolling_name = "rolling_mean"
    stats_name = result.selected["all", "stats"]
    news_name = _paired_news(result, summary)

    def fit_bundle(train_data, stats_algorithm, news_algorithm):
        stats = model(stats_algorithm, "stats").fit(inputs(train_data, "stats"), train_data[TARGET])
        covered = train_data.loc[train_data.news_coverage.eq("full")]
        news = (model(news_algorithm, "news").fit(inputs(covered, "news"), covered[TARGET])
                if news_algorithm else None)
        return {
            "stats": stats, "news": news, "feature_version": FEATURE_VERSION,
            "training_weeks": week_ranges(train_data),
            "stats_algorithm": stats_algorithm, "news_algorithm": news_algorithm,
            "last_label_available_at": train_data.label_available_at.max().isoformat(),
        }

    holdout = result.holdout
    validation_bundle = fit_bundle(result.holdout_train, stats_name, news_name)
    candidate_metrics = metrics(holdout[TARGET].to_numpy(), score(validation_bundle, holdout))
    rolling = predictions.loc[
        predictions.cohort.eq("all") & predictions.algorithm.eq(rolling_name) & predictions.stage.eq("holdout")
    ]
    rolling_metrics = metrics(rolling[TARGET].to_numpy(), rolling.predicted_ppr)
    active_metrics = None
    if (active is not None and max(active["training_weeks"]) < result.final_week
            and pd.Timestamp(active["last_label_available_at"]) <= holdout.prediction_cutoff.min()):
        active_metrics = metrics(holdout[TARGET].to_numpy(), score(active, holdout))
    decision, reason = promotion_decision(candidate_metrics, rolling_metrics, active_metrics)
    artifact_stats, artifact_news = stats_name, news_name
    if active is None and decision == "retained":
        artifact_stats, artifact_news = rolling_name, None
        decision, reason = "promoted", f"Initialized the rolling baseline. {reason}"
    if active is not None and active_metrics is None:
        decision, reason = "retained", "Active model was trained with data unavailable at the proposed holdout cutoff"

    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    bundle = fit_bundle(frame, artifact_stats, artifact_news)
    joblib.dump(bundle, output / "model.joblib", compress=3)
    summary.to_csv(output / "comparison.csv", index=False)
    summarize(predictions, by_position=True).to_csv(output / "by_position.csv", index=False)
    predictions.to_csv(output / "out_of_sample_predictions.csv", index=False)
    report = {
        "feature_version": FEATURE_VERSION, "observations": len(frame),
        "training_weeks": bundle["training_weeks"], "validation_week": result.final_week,
        "fold_training_weeks": result.training_weeks,
        "news_excluded_rows": int(frame.news_coverage.ne("full").sum()),
        "news_coverage_counts": frame.news_coverage.value_counts().to_dict(),
        "covered_comparison_available": ("covered", "news") in result.selected,
        "covered_holdout_available": bool(
            (predictions.cohort.eq("covered") & predictions.stage.eq("holdout")).any()
        ),
        "stats_algorithm": stats_name, "news_algorithm": news_name,
        "artifact_stats_algorithm": artifact_stats, "artifact_news_algorithm": artifact_news,
        "candidate_parameters": {
            group: validation_bundle[group].named_steps["regressor"].get_params()
            for group in ("stats", "news") if validation_bundle[group] is not None
        },
        "parameters": {
            group: bundle[group].named_steps["regressor"].get_params()
            for group in ("stats", "news") if bundle[group] is not None
        },
        "candidate": candidate_metrics, "rolling_baseline": rolling_metrics,
        "active": active_metrics, "decision": decision, "decision_reason": reason,
    }
    (output / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    return report


def main():
    parser = argparse.ArgumentParser(description="Train and evaluate the NFL PPR models")
    parser.add_argument("--input", required=True, help="CSV export of ml_player_week_features")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    report = train(pd.read_csv(args.input, dtype={"player_id": str, "game_id": str}), args.output)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
