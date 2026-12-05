"""Small illustrative dataset for UI review without cloud credentials."""

import datetime as dt
import random

import pandas as pd

DEMO_PLAYERS = [
    {"player_id": "demo-01", "full_name": "Jordan Brooks", "position": "QB", "team": "BUF"},
    {"player_id": "demo-02", "full_name": "Taylor Reed", "position": "RB", "team": "DET"},
    {"player_id": "demo-03", "full_name": "Casey Morgan", "position": "WR", "team": "MIN"},
    {"player_id": "demo-04", "full_name": "Riley Shaw", "position": "TE", "team": "KC"},
    {"player_id": "demo-05", "full_name": "Avery Blake", "position": "WR", "team": "PHI"},
    {"player_id": "demo-06", "full_name": "Drew Parker", "position": "RB", "team": "BAL"},
    {"player_id": "demo-07", "full_name": "Quinn Lane", "position": "QB", "team": "SEA"},
    {"player_id": "demo-08", "full_name": "Cameron Hill", "position": "WR", "team": "SF"},
]
END = dt.date(2026, 12, 4)
RUN_ID = "0" * 64
NEWS_TYPES = [
    ("injury", "negative", "high", "limited at practice"),
    ("injury_return", "positive", "moderate", "returns to practice"),
    ("role_change", "positive", "low", "could see more snaps this week"),
    ("performance", "positive", "low", "builds on a strong outing"),
    ("noise", "neutral", "none", "appears in weekly fantasy rankings"),
    (None, None, None, "prepares for the next matchup"),
]


def news_fixture():
    randomizer = random.Random(882)
    rows = []
    for offset in range(42):
        day = END - dt.timedelta(days=offset)
        for source, base in [("espn", 4), ("google", 11), ("yahoo", 5)]:
            for _ in range(base + randomizer.randrange(0, 8)):
                player = randomizer.choice(DEMO_PLAYERS)["full_name"]
                event, direction, severity, story = randomizer.choice(NEWS_TYPES)
                published = pd.Timestamp(day, tz="UTC") + pd.Timedelta(hours=randomizer.randrange(0, 23))
                rows.append(dict(
                    day=day, source=source, title=f"{player} {story}", player=player,
                    event_type=event, direction=direction, severity=severity, classified=event is not None,
                    published_at_utc=published, labeled_at=published if event is not None else None,
                    link="https://example.com", matched=randomizer.random() < 0.57,
                ))
    return pd.DataFrame(rows)


def demo_backtest():
    randomizer = random.Random(42)
    return pd.DataFrame([
        (2026, week, player["position"], actual, round(prediction, 2), "all", "stats", model,
         "holdout" if week == 12 else "selection")
        for week in range(7, 13)
        for player in DEMO_PLAYERS
        for actual in [round(randomizer.uniform(1, 34), 2)]
        for model in ["rolling_mean", "ridge", "random_forest", "gradient_boosting"]
        for prediction in [max(0, actual + randomizer.gauss(-1, 5))]
    ], columns=["season", "week", "position", "fantasy_points_ppr", "predicted_ppr",
                "cohort", "feature_group", "algorithm", "stage"])


def forecast_fixture():
    kickoff = pd.Timestamp("2026-12-06 18:00:00", tz="UTC")
    return pd.DataFrame([
        (2026, 13, player["full_name"], player["position"], player["team"], "LAC", horizon,
         kickoff - dt.timedelta(hours=hours), kickoff, 18.5 - i + hours / 168, None, "stats")
        for i, player in enumerate(DEMO_PLAYERS)
        for horizon, hours in [("7d", 162), ("24h", 24), ("1h", 1)]
    ], columns=["season", "week", "player", "position", "home_team", "away_team", "horizon",
                "prediction_timestamp", "kickoff_ts_utc", "predicted_ppr", "actual_ppr", "feature_group"]
    ).assign(model_version=RUN_ID, preliminary=lambda rows: rows.horizon.ne("1h"))


def demo_read(name, **params):
    if name == "stats_weeks":
        return pd.DataFrame({"season": [2026] * 12, "week": list(range(12, 0, -1))})
    if name == "weekly_ppr":
        week = params["week"]
        rows = [
            (p["full_name"], p["team"], p["position"], round(27 - 1.85 * i + week / 7, 2),
             None if week == 1 else round(24 - 1.75 * i, 2))
            for i, p in enumerate(DEMO_PLAYERS)
            if params["position"] in ("All positions", p["position"])
        ]
        return pd.DataFrame(rows, columns=["player", "team", "position", "actual_ppr", "baseline_ppr"])
    if name == "model_status":
        return pd.DataFrame([dict(
            model_name="weekly-ppr", model_version=RUN_ID, run_id=RUN_ID, latest_week=202612,
            trained_at=pd.Timestamp("2026-12-01 22:30", tz="UTC"),
            decision="promoted", reason="Initialized the rolling baseline.",
            baseline_mae=4.86, mae=4.86, rmse=6.20, r2=None, improvement_pct=0.0,
            stats_algorithm="rolling_mean",
            news_algorithm=None, full_coverage_rows=0, labeled_player_games=312,
        )])
    if name == "model_comparison":
        frame = demo_backtest()
        errors = frame.predicted_ppr - frame.fantasy_points_ppr
        return (frame.assign(error=errors.abs(), squared=errors.pow(2))
                .groupby(["cohort", "feature_group", "algorithm", "stage"], as_index=False)
                .agg(observations=("error", "size"), weeks=("week", "nunique"),
                     mae=("error", "mean"), rmse=("squared", lambda s: s.mean() ** 0.5))
                .assign(r2=None))
    if name in ("forecast_summary", "forecasts"):
        records = forecast_fixture()
        if name == "forecast_summary":
            return (records.groupby(["season", "week", "horizon", "model_version"], as_index=False)
                    .agg(snapshots=("horizon", "size"), scored=("actual_ppr", "count"),
                         latest_prediction=("prediction_timestamp", "max"))
                    .assign(mae=None))
        records = records[records.season.eq(params["season"]) & records.week.eq(params["week"])]
        for key, all_values in [("horizon", "All horizons"), ("position", "All positions")]:
            if params[key] != all_values:
                records = records[records[key].eq(params[key])]
        return records

    news = news_fixture()
    if name == "news_freshness":
        return news.groupby("source", as_index=False).agg(
            first_date=("day", "min"), latest_ingestion=("published_at_utc", "max"))
    news = news[news.day.between(params["start_date"], params["end_date"])]
    if params["source"] != "All sources":
        news = news[news.source.eq(params["source"])]
    if name == "news_counts":
        return news.groupby(["day", "source"], as_index=False).agg(
            headlines=("title", "count"), matched=("matched", "sum"))
    if name == "news_players":
        players = pd.DataFrame(DEMO_PLAYERS).rename(columns={"full_name": "player"})
        return (news[news.matched].groupby("player", as_index=False).size().rename(columns={"size": "headlines"})
                .merge(players[["player", "team", "position"]], on="player").sort_values("headlines", ascending=False))
    if name == "label_counts":
        return (news.groupby(["source", "classified", "event_type", "direction", "severity"],
                             as_index=False, dropna=False)
                .agg(headlines=("title", "count"), latest_label=("labeled_at", "max")))
    if name == "headline_list":
        if params["event_type"] == "Unclassified":
            news = news[~news.classified]
        elif params["event_type"] != "All categories":
            news = news[news.event_type.eq(params["event_type"])]
        if params["direction"] != "All directions":
            news = news[news.direction.eq(params["direction"])]
        if params["search"]:
            news = news[news.title.str.contains(params["search"], case=False, regex=False)]
        return news.sort_values("published_at_utc", ascending=False).head(250)
    raise KeyError(name)


def demo_answer(player_id):
    player = next(p for p in DEMO_PLAYERS if p["player_id"] == player_id)
    # Include both sides of the real application's forecast availability state.
    forecast = {"predicted_ppr": 18.5, "week": 13, "prediction_horizon": "7d"} if player_id == "demo-01" else None
    headline = news_fixture().query("player == @name", local_dict={"name": player["full_name"]}).iloc[0]
    return {
        "answer": ("This is an illustrative answer. " + (
            "The saved forecast is 18.5 PPR. Review the latest practice headline before setting your lineup. [H1]"
            if forecast else "There is no upcoming projection in this sample. Review recent news and form. [H1]"
        )),
        "context": {"forecast": forecast},
        "headlines_cited": [dict(headline, citation="H1")],
    }
