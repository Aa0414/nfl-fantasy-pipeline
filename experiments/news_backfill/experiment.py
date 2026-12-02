"""Does news improve fantasy-point forecasts? (EXPERIMENT ONLY, read-only on production data)

Takes the production ML feature table (mart.ml_player_week_features), replaces its news
features with ones built from the backfilled Google News headlines (complete for the whole
season), and runs the team's own evaluation (ml.evaluate): the same 4 models, the same
expanding weekly splits (4 training weeks, 2+ selection weeks, 1 holdout week) and the same
MAE/RMSE metrics. Stats-only vs stats+news are compared on identical player-games.

    python experiments/news_backfill/experiment.py

Writes results to ./news_experiment_results/ (CSV, PNG charts, summary.md). Nothing in
BigQuery is modified.
"""
import datetime as dt
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from google.cloud import bigquery

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from ml.config import MIN_IMPROVEMENT  # noqa: E402
from ml.evaluate import InsufficientData, evaluate, summarize  # noqa: E402
from ml.features import KEYS, NEWS, TARGET, training_frame  # noqa: E402

PROJECT = "ba882-team03-kalshi"
LOCATION = "us-central1"
OUT = Path("news_experiment_results")
LOOKBACK = pd.Timedelta(days=7)
MATCH_CONFIDENCE = 0.7          # same score production gives a name-in-title match
BOOTSTRAPS = 2000
SEED = 882


def bq():
    return bigquery.Client(project=PROJECT, location=LOCATION)


def query(sql):
    return bq().query(sql).to_dataframe(create_bqstorage_client=False)


# ---------------------------------------------------------------- data
def load_features():
    """Same selection as the production training job (ml/cloud_train.py: collect)."""
    return query(f"""
        with completed_weeks as (
            select season, week from `{PROJECT}.mart.dim_game`
            where game_type = 'REG'
            group by season, week
            having countif(not is_played or kickoff_ts_utc is null) = 0
        )
        select f.* from `{PROJECT}.mart.ml_player_week_features` f
        join completed_weeks using (season, week)
        where f.label_available_at <= current_timestamp()
        order by season, week, player_id, game_id
    """)


def load_backfill():
    news = query(f"""
        select title, published_at, query_day
        from `{PROJECT}.experiments.google_news_backfill`
        where title is not null and published_at is not null
    """)
    news["published_at"] = pd.to_datetime(news.published_at, utc=True)
    return news


def clean_titles(titles):
    """Python version of the title cleaning in dbt int_headline_player_matches."""
    t = titles.str.lower()
    t = t.str.replace(r"['’]s\b", "", regex=True)
    t = t.str.replace(r"['’.]", "", regex=True)
    t = t.str.replace(r"[^a-z0-9 -]", " ", regex=True)
    t = t.str.replace(r"\s+", " ", regex=True).str.strip()
    return " " + t + " "


def match_headlines(news, names):
    """Headline <-> player name pairs: whole normalized name appears in the title."""
    cleaned = clean_titles(news.title)
    pairs = []
    for name in names:
        hit = cleaned.str.contains(f" {name} ", regex=False)
        if hit.any():
            pairs.append(pd.DataFrame({"player_name_norm": name,
                                       "published_at": news.published_at[hit].to_numpy()}))
    return pd.concat(pairs, ignore_index=True) if pairs else pd.DataFrame(
        columns=["player_name_norm", "published_at"])


def build_news_features(frame, news):
    frame = frame.copy()
    # Names shared by two players in the same data are ambiguous: leave them unmatched.
    owners = frame.groupby("player_name_norm").player_id.nunique()
    names = [n for n in owners.index[owners.eq(1)] if isinstance(n, str) and len(n) >= 5]
    matches = match_headlines(news, names)

    keys = frame[KEYS + ["player_name_norm", "prediction_cutoff"]]
    joined = keys.merge(matches, on="player_name_norm", how="inner")
    in_window = (joined.published_at < joined.prediction_cutoff) & (
        joined.published_at >= joined.prediction_cutoff - LOOKBACK)
    counts = joined.loc[in_window].groupby(KEYS).size().rename("google_headlines")
    frame = frame.merge(counts, on=KEYS, how="left")
    frame["google_headlines"] = frame.google_headlines.fillna(0)

    # Coverage: the backfill must have collected every day in the 7-day window + cutoff day.
    collected = set(pd.to_datetime(news.query_day).dt.date)
    cutoff_day = frame.prediction_cutoff.dt.date

    def covered(day):
        return all((day - dt.timedelta(days=i)) in collected for i in range(0, 8))

    full = cutoff_day.map(covered)
    frame["news_coverage"] = np.where(full, "full", "none")
    frame["headline_count"] = np.where(full, frame.google_headlines, np.nan)
    frame["espn_tag_count"] = np.where(full, 0.0, np.nan)     # Google has no ESPN athlete tags
    frame["mean_match_confidence"] = np.where(full & frame.google_headlines.gt(0), MATCH_CONFIDENCE, np.nan)
    return frame, matches


# ---------------------------------------------------------------- analysis
def paired_effect(predictions):
    """MAE change from adding news, same algorithm, same player-games (covered cohort)."""
    covered = predictions.loc[predictions.cohort.eq("covered")]
    rows, rng = [], np.random.default_rng(SEED)
    for algorithm in ("ridge", "random_forest", "gradient_boosting"):
        stats = covered.loc[covered.feature_group.eq("stats") & covered.algorithm.eq(algorithm)]
        news = covered.loc[covered.feature_group.eq("news") & covered.algorithm.eq(algorithm)]
        both = stats.merge(news, on=KEYS + ["stage", "week", TARGET], suffixes=("_stats", "_news"))
        if both.empty:
            continue
        for stage, part in [("all evaluation weeks", both)] + list(both.groupby("stage")):
            err_s = (part.predicted_ppr_stats - part[TARGET]).abs().to_numpy()
            err_n = (part.predicted_ppr_news - part[TARGET]).abs().to_numpy()
            diff = err_n - err_s
            idx = rng.integers(0, len(diff), size=(BOOTSTRAPS, len(diff)))
            boot = diff[idx].mean(axis=1)
            weekly = part.assign(d=diff).groupby("week").d.mean()
            rows.append({
                "algorithm": algorithm, "stage": stage, "player_games": len(part),
                "weeks": part.week.nunique(),
                "mae_stats": err_s.mean(), "mae_news": err_n.mean(),
                "mae_change": diff.mean(), "pct_change": 100 * diff.mean() / err_s.mean(),
                "ci95_low": np.percentile(boot, 2.5), "ci95_high": np.percentile(boot, 97.5),
                "weeks_news_better": int(weekly.lt(0).sum()),
            })
    return pd.DataFrame(rows)


def production_rule(result, summary):
    """Would the team's promotion rule pick news? (>= 1% MAE gain, no RMSE increase, both stages)"""
    news_name = result.selected.get(("covered", "news"))
    stats_name = result.selected.get(("covered", "stats"))
    if not news_name or not stats_name:
        return None
    covered = summary.loc[summary.cohort.eq("covered")].set_index(["feature_group", "algorithm", "stage"])
    checks = {}
    for stage in ("selection", "holdout"):
        n, s = covered.loc[("news", news_name, stage)], covered.loc[("stats", stats_name, stage)]
        checks[stage] = bool(n.mae <= s.mae * (1 - MIN_IMPROVEMENT) and n.rmse <= s.rmse)
    return {"best_stats_model": stats_name, "best_news_model": news_name,
            "passes_selection": checks["selection"], "passes_holdout": checks["holdout"],
            "news_would_be_promoted": all(checks.values())}


def charts(summary, effect, news, frame, predictions):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    labels = {"rolling_mean": "Rolling avg", "ridge": "Ridge",
              "random_forest": "Random Forest", "gradient_boosting": "Grad. Boosting"}

    # 1. MAE by model, stats vs stats+news (covered cohort, selection + holdout weeks)
    cov = predictions.loc[predictions.cohort.eq("covered")]
    mae = (cov.assign(err=(cov.predicted_ppr - cov[TARGET]).abs())
              .groupby(["algorithm", "feature_group"]).err.mean().unstack())
    mae = mae.reindex([a for a in labels if a in mae.index])
    fig, ax = plt.subplots(figsize=(8, 4.5))
    x = np.arange(len(mae))
    ax.bar(x - 0.2, mae["stats"], 0.4, label="Stats only", color="#4C78A8")
    if "news" in mae:
        ax.bar(x + 0.2, mae["news"], 0.4, label="Stats + news", color="#F58518")
    ax.set_xticks(x, [labels[a] for a in mae.index])
    ax.set_ylabel("MAE (PPR points, lower is better)")
    ax.set_ylim(mae.min().min() * 0.9, mae.max().max() * 1.03)
    ax.set_title("Forecast error with and without news")
    ax.legend(frameon=False)
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    fig.tight_layout()
    fig.savefig(OUT / "1_mae_stats_vs_news.png", dpi=200)
    plt.close(fig)

    # 2. Paired MAE change with 95% CI
    allw = effect.loc[effect.stage.eq("all evaluation weeks")]
    if not allw.empty:
        fig, ax = plt.subplots(figsize=(8, 3.6))
        y = np.arange(len(allw))
        ax.errorbar(allw.mae_change, y,
                    xerr=[allw.mae_change - allw.ci95_low, allw.ci95_high - allw.mae_change],
                    fmt="o", color="#F58518", ecolor="#999", capsize=4)
        ax.axvline(0, color="black", linewidth=1)
        ax.set_yticks(y, [labels[a] for a in allw.algorithm])
        ax.set_xlabel("Change in MAE from adding news (PPR points)  ←  news helps | news hurts  →")
        ax.set_title("Effect of news features (95% bootstrap CI)")
        for spine in ("top", "right"):
            ax.spines[spine].set_visible(False)
        fig.tight_layout()
        fig.savefig(OUT / "2_news_effect_ci.png", dpi=200)
        plt.close(fig)

    # 3. Backfilled headlines per day
    daily = news.groupby(news.published_at.dt.tz_convert("America/New_York").dt.date).size()
    fig, ax = plt.subplots(figsize=(9, 3.2))
    ax.bar(pd.to_datetime(daily.index), daily.to_numpy(), color="#4C78A8", width=0.9)
    ax.set_ylabel("Headlines")
    ax.set_title("Backfilled Google News headlines per day (complete season coverage)")
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(OUT / "3_backfill_coverage.png", dpi=200)
    plt.close(fig)

    # 4. Headlines before the game vs points above the player's own 3-game average
    f = frame.loc[frame.news_coverage.eq("full")].copy()
    f["vs_baseline"] = f[TARGET] - f.ppr_avg_3
    f["bucket"] = pd.cut(f.headline_count, [-0.5, 0.5, 2.5, 5.5, np.inf], labels=["0", "1-2", "3-5", "6+"])
    g = f.groupby("bucket", observed=True).agg(n=("vs_baseline", "size"), mean=("vs_baseline", "mean"),
                                               sd=("vs_baseline", "std"))
    g["se"] = g.sd / np.sqrt(g.n)
    fig, ax = plt.subplots(figsize=(7, 3.8))
    ax.bar(g.index.astype(str), g["mean"], yerr=1.96 * g.se, capsize=4,
           color=["#4C78A8" if v >= 0 else "#E45756" for v in g["mean"]])
    ax.axhline(0, color="black", linewidth=1)
    ax.set_xlabel("Google headlines in the 7 days before the game")
    ax.set_ylabel("PPR vs own 3-game average")
    ax.set_title("Do players in the news beat expectations?")
    for i, (n, m) in enumerate(zip(g.n, g["mean"])):
        ax.annotate(f"n={n}", (i, 0), textcoords="offset points", xytext=(0, -14 if m >= 0 else 6),
                    ha="center", fontsize=8, color="#555")
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    fig.tight_layout()
    fig.savefig(OUT / "4_headlines_vs_baseline.png", dpi=200)
    plt.close(fig)
    return g


def main():
    OUT.mkdir(exist_ok=True)
    print("Loading production ML features (read-only)...")
    frame = load_features()
    print(f"  {len(frame):,} player-games, weeks {frame.week.min()}-{frame.week.max()}")
    print("Loading backfilled Google headlines...")
    news = load_backfill()
    print(f"  {len(news):,} headlines, {news.query_day.nunique()} days collected")

    frame["prediction_cutoff"] = pd.to_datetime(frame.prediction_cutoff, utc=True)
    frame, matches = build_news_features(frame, news)
    drop = [c for c in ("latest_headline_published_at", "latest_headline_ingested_at") if c in frame]
    frame = training_frame(frame.drop(columns=drop))
    coverage = frame.groupby("week").agg(player_games=("player_id", "size"),
                                         full_news_coverage=("news_coverage", lambda s: s.eq("full").mean()),
                                         avg_headlines=("headline_count", "mean"))
    coverage.to_csv(OUT / "coverage_by_week.csv")
    print(f"  {len(matches):,} headline-player matches; "
          f"{frame.news_coverage.eq('full').mean():.0%} of player-games have full news coverage")

    print("Running the team's evaluation (4 models, expanding weekly splits)...")
    try:
        result = evaluate(frame)
    except InsufficientData as error:
        raise SystemExit(f"Not enough data: {error}")
    predictions = result.predictions
    summary = summarize(predictions)
    summary.to_csv(OUT / "comparison.csv", index=False)
    summarize(predictions, by_position=True).to_csv(OUT / "comparison_by_position.csv", index=False)
    predictions.to_csv(OUT / "out_of_sample_predictions.csv", index=False)

    effect = paired_effect(predictions)
    effect.to_csv(OUT / "news_effect.csv", index=False)
    rule = production_rule(result, summary)
    buckets = charts(summary, effect, news, frame, predictions)
    buckets.to_csv(OUT / "headlines_vs_baseline.csv")

    covered_weeks = sorted({int(k.split(":")[1]) for k in result.training_weeks if k.startswith("covered")})
    report = {"player_games": len(frame), "headlines": len(news), "matches": len(matches),
              "covered_eval_weeks": covered_weeks, "holdout_week": result.final_week,
              "selected_models": {f"{c}/{g}": a for (c, g), a in result.selected.items()},
              "production_rule": rule}
    (OUT / "report.json").write_text(json.dumps(report, indent=2, default=str))

    allw = effect.loc[effect.stage.eq("all evaluation weeks")]
    lines = ["# News experiment: Google News backfill", "",
             f"- Player-games: {len(frame):,}; headlines: {len(news):,}; matches: {len(matches):,}",
             f"- Evaluation weeks with news (covered cohort): {covered_weeks}; holdout week {result.final_week}",
             "", "| Model | Player-games | MAE stats | MAE +news | Change | 95% CI | Weeks news better |",
             "|---|---|---|---|---|---|---|"]
    for r in allw.itertuples():
        lines.append(f"| {r.algorithm} | {r.player_games} | {r.mae_stats:.2f} | {r.mae_news:.2f} | "
                     f"{r.mae_change:+.2f} ({r.pct_change:+.1f}%) | [{r.ci95_low:+.2f}, {r.ci95_high:+.2f}] | "
                     f"{r.weeks_news_better}/{r.weeks} |")
    if rule:
        lines += ["", f"- Team's promotion rule (>=1% MAE gain, no RMSE increase, selection AND holdout): "
                      f"best stats = {rule['best_stats_model']}, best news = {rule['best_news_model']}, "
                      f"news promoted = **{rule['news_would_be_promoted']}**"]
    lines += ["", "A CI entirely below 0 means news significantly reduced error; a CI that includes 0 "
                  "means no detectable effect.", "",
              "Caveat: backfilled headlines count as available at their publish time (live ingestion "
              "uses ingestion time), and searching past dates returns what Google still ranks today."]
    (OUT / "summary.md").write_text("\n".join(lines) + "\n")
    print("\n" + "\n".join(lines))
    print(f"\nAll results saved in ./{OUT}/")


if __name__ == "__main__":
    main()
