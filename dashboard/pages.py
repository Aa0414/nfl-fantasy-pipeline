"""Pages and interactions for the NFL dashboard."""

import datetime as dt
import logging
import os
import re
import time
from collections import deque
from threading import Lock

import altair as alt
import pandas as pd
import streamlit as st
from google.api_core.exceptions import GoogleAPICallError, RetryError
from google.auth.exceptions import DefaultCredentialsError, GoogleAuthError

from dashboard import data

SOURCES = {"espn": "ESPN", "google": "Google News", "yahoo": "Yahoo Sports"}
ALGORITHMS = {
    "rolling_mean": "Recent PPR average",
    "ridge": "Ridge",
    "random_forest": "Random Forest",
    "gradient_boosting": "Gradient Boosting",
}
POSITIONS = ["All positions", "QB", "RB", "WR", "TE"]
ORANGE = "#D95032"
BLUE = "#2868A3"
SOURCE_SCALE = alt.Scale(domain=list(SOURCES.values()), range=[BLUE, ORANGE, "#148478"])
PPR_CONFIG = st.column_config.NumberColumn(format="%.2f")


def pretty(value):
    return str(value).replace("_", " ").title()


def timestamp(value):
    return pd.Timestamp(value).strftime("%b %d, %Y · %H:%M UTC") if pd.notna(value) else "Unavailable"


def ratio(n, total):
    return f"{n / total:.1%}" if total else "—"


def week_label(key):
    season, week = divmod(int(key), 100)
    return f"Week {week} · {season}"


def chart(spec, height=275):
    st.altair_chart(spec.properties(height=height), width="stretch")


def news_filters(key, days, *, live=False):
    fresh = data.read("news_freshness", live=live)
    if fresh.empty:
        st.info("No collected headlines are available yet.")
        st.stop()
    start = fresh["first_date"].min()
    end = pd.Timestamp(fresh["latest_ingestion"].max()).date()
    left, right = st.columns([2, 1])
    source = right.selectbox("Source", ["All sources", *sorted(fresh.source)],
                             format_func=lambda value: SOURCES.get(value, value), key=f"{key}-source")
    dates = left.date_input("Collection dates (UTC)", (max(start, end - dt.timedelta(days=days - 1)), end),
                            min_value=start, max_value=end, key=f"{key}-dates")
    if len(dates) != 2:
        st.info("Choose both a start date and an end date.")
        st.stop()
    return fresh, dict(start_date=dates[0], end_date=dates[1], source=source)


def pick_week(weeks, key, column=st):
    options = list(dict.fromkeys(int(i.season) * 100 + int(i.week) for i in weeks.itertuples()))
    selected = column.selectbox("Season and week", options, format_func=week_label, key=key)
    return divmod(selected, 100)


def pipeline():
    st.title("Pipeline Overview")
    st.caption("Follow NFL news coverage and the latest recorded fantasy performance.")
    fresh, params = news_filters("news", 30)
    counts = data.read("news_counts", **params)
    total, matched = int(counts.headlines.sum()), int(counts.matched.sum())
    chosen = fresh if params["source"] == "All sources" else fresh[fresh.source.eq(params["source"])]
    a, b, c = st.columns([1, 1, 1.4])
    a.metric("Headlines collected", f"{total:,}", border=True)
    b.metric("Matched to a player", f"{matched:,}",
             delta=f"{ratio(matched, total)} of headlines" if total else None, delta_color="off", border=True)
    c.metric("Latest news ingestion", timestamp(chosen.latest_ingestion.max()), border=True)

    if counts.empty:
        st.info("No news was collected for these filters.")
    else:
        counts["source_name"] = counts.source.map(SOURCES).fillna(counts.source)
        trend, sources = st.columns([1.6, 1])
        with trend:
            st.subheader("Headline volume over time")
            chart(alt.Chart(counts).mark_bar().encode(
                x=alt.X("day:T", title="Collection date (UTC)", axis=alt.Axis(format="%b %d")),
                y=alt.Y("sum(headlines):Q", title="Headlines", scale=alt.Scale(zero=True)),
                color=alt.Color("source_name:N", title="Source", scale=SOURCE_SCALE),
                tooltip=["day:T", "source_name:N", "headlines:Q", "matched:Q"],
            ))
        with sources:
            st.subheader("Headlines by source")
            by_source = counts.groupby("source_name", as_index=False)[["headlines", "matched"]].sum()
            by_source["match_rate"] = by_source.matched / by_source.headlines
            chart(alt.Chart(by_source).mark_bar(cornerRadiusEnd=4).encode(
                y=alt.Y("source_name:N", title=None, sort="-x"),
                x=alt.X("headlines:Q", title="Headlines"),
                color=alt.Color("source_name:N", legend=None, scale=SOURCE_SCALE),
                tooltip=["source_name:N", "headlines:Q", "matched:Q",
                         alt.Tooltip("match_rate:Q", format=".1%", title="Matched share")],
            ))
        st.subheader("Most mentioned players")
        mentions = data.read("news_players", **params)
        if mentions.empty:
            st.info("No headlines in this window could be matched to a player.")
        else:
            chart(alt.Chart(mentions).mark_bar(color=ORANGE, cornerRadiusEnd=4).encode(
                y=alt.Y("player:N", title=None, sort="-x"),
                x=alt.X("headlines:Q", title="Distinct matched headlines"),
                tooltip=["player:N", "team:N", "position:N", "headlines:Q"],
            ))
            st.caption("One headline can mention several players.")

    with st.expander("Latest ingestion by source"):
        st.dataframe(chosen.assign(source=chosen.source.map(SOURCES).fillna(chosen.source),
                                  latest_ingestion=chosen.latest_ingestion.map(timestamp)),
                     column_order=["source", "latest_ingestion"],
                     column_config={"source": "Source", "latest_ingestion": "Latest ingestion (UTC)"},
                     hide_index=True, width="stretch")

    st.subheader("Weekly PPR vs recent baseline")
    weeks = data.read("stats_weeks")
    if weeks.empty:
        st.info("No weekly fantasy scores have loaded yet.")
        return
    week_col, position_col = st.columns(2)
    season, week = pick_week(weeks, "actual-week", week_col)
    position = position_col.selectbox("Position", POSITIONS, key="ppr-position")
    ppr = data.read("weekly_ppr", season=season, week=week, position=position)
    if ppr.empty:
        st.info("No scores match these filters.")
        return
    order = ppr.player.tolist()
    series = ppr.rename(columns={"actual_ppr": "Actual PPR", "baseline_ppr": "Previous 3-game average"})
    series = series.melt(id_vars=["player", "team", "position"], value_vars=[
        "Actual PPR", "Previous 3-game average"
    ], var_name="measure", value_name="ppr")
    chart(alt.Chart(series).mark_bar().encode(
        x=alt.X("ppr:Q", title="PPR points"), y=alt.Y("player:N", sort=order, title=None),
        yOffset="measure:N",
        color=alt.Color("measure:N", title=None, scale=alt.Scale(
            domain=["Actual PPR", "Previous 3-game average"], range=[BLUE, "#A6B5C4"])),
        tooltip=["player:N", "team:N", "position:N", "measure:N", alt.Tooltip("ppr:Q", format=".2f")],
    ), height=360)
    st.caption("Top 15 by actual PPR. The baseline averages up to three preceding games.")


def ml_rows(name, *, unavailable, **params):
    try:
        return data.read(name, **params)
    except (GoogleAPICallError, RetryError, GoogleAuthError, TimeoutError):
        logging.getLogger(__name__).exception("ML dashboard query failed: %s", name)
        st.warning(unavailable)
        return None


def backtest_panel(run_id, holdout_week):
    comparison = ml_rows("model_comparison", run_id=run_id,
                         unavailable="The active model’s backtest could not be loaded.")
    if comparison is None:
        return
    options = ["All eligible · stats only"]
    if comparison.cohort.eq("covered").any():
        options.append("Full news coverage · stats vs news")
    cohort_name = st.selectbox("Evaluation sample", options, key="comparison-cohort")
    cohort = "all" if cohort_name == options[0] else "covered"
    stage = st.radio("Evaluation stage", ["holdout", "selection"], horizontal=True,
                     format_func=lambda s: {"holdout": "Latest holdout", "selection": "Model selection"}[s])
    scores = comparison[comparison.cohort.eq(cohort) & comparison.stage.eq(stage)].copy()
    if scores.empty:
        st.info("No comparison is available for this evaluation sample and stage.")
        return

    st.caption(f"Latest holdout: {week_label(holdout_week)}. Lower MAE and RMSE indicate smaller errors.")
    scores["model"] = scores.algorithm.map(ALGORITHMS).fillna(scores.algorithm)
    scores["features"] = scores.feature_group.map({"stats": "Stats only", "news": "Stats + news"})
    chart(alt.Chart(scores).mark_bar(cornerRadiusEnd=4).encode(
        y=alt.Y("model:N", title=None, sort="-x"), yOffset="features:N",
        x=alt.X("mae:Q", title="MAE (PPR points)"),
        color=alt.Color("features:N", title=None, scale=alt.Scale(
            domain=["Stats only", "Stats + news"], range=[BLUE, ORANGE])),
        tooltip=["model:N", "features:N", "observations:Q",
                 alt.Tooltip("mae:Q", format=".2f"), alt.Tooltip("rmse:Q", format=".2f")],
    ))
    st.dataframe(scores[["model", "features", "observations", "weeks", "mae", "rmse", "r2"]],
                 column_config={"model": "Model", "features": "Features", "observations": "Player-games",
                                "weeks": "Weeks", "mae": PPR_CONFIG, "rmse": PPR_CONFIG, "r2": PPR_CONFIG},
                 hide_index=True, width="stretch")

    st.subheader("Backtest predictions vs actual PPR")
    try:
        rows = data.backtest(run_id)
    except Exception:
        logging.getLogger(__name__).exception("Backtest artifact could not be read")
        st.info("Detailed backtest predictions could not be loaded. The comparison above is available.")
        return
    rows = rows[rows.cohort.eq(cohort) & rows.stage.eq(stage)].copy()
    if rows.empty:
        st.info("No detailed backtest predictions for this selection.")
        return
    rows["series"] = (rows.algorithm.map(ALGORITHMS).fillna(rows.algorithm)
                      + " · " + rows.feature_group.map({"stats": "Stats only", "news": "Stats + news"}))
    choices = sorted(rows.series.unique())
    default = next((item for item in choices if item.startswith(ALGORITHMS["rolling_mean"])), choices[0])
    left, right = st.columns(2)
    series = left.selectbox("Model and features", choices, index=choices.index(default), key="scatter-model")
    position = right.selectbox("Position", POSITIONS, key="backtest-position")
    scatter = rows[rows.series.eq(series)]
    if position != "All positions":
        scatter = scatter[scatter.position.eq(position)]
    if scatter.empty:
        st.info("No validated player-games match this position.")
        return
    bounds = [float(scatter[["fantasy_points_ppr", "predicted_ppr"]].min().min()),
              float(scatter[["fantasy_points_ppr", "predicted_ppr"]].max().max())]
    if bounds[0] == bounds[1]:
        bounds = [bounds[0] - 1, bounds[1] + 1]
    diagonal = alt.Chart(pd.DataFrame({"actual": bounds, "predicted": bounds})).mark_line(
        color="#8494A4", strokeDash=[5, 4]
    ).encode(x="actual:Q", y="predicted:Q")
    if len(scatter) > 4000:
        scatter = scatter.sample(n=4000, random_state=882)
        st.caption("Showing a sample of 4,000 validated player-games.")
    dots = alt.Chart(scatter).mark_circle(color=BLUE, opacity=0.42, size=38).encode(
        x=alt.X("fantasy_points_ppr:Q", title="Actual PPR"),
        y=alt.Y("predicted_ppr:Q", title="Predicted PPR"),
        tooltip=["week:O", "position:N", alt.Tooltip("fantasy_points_ppr:Q", format=".2f"),
                 alt.Tooltip("predicted_ppr:Q", format=".2f")],
    )
    chart((dots + diagonal).interactive())


def forecast_panel():
    totals = ml_rows("forecast_summary", unavailable="Saved forecasts could not be loaded.")
    if totals is None:
        return
    if totals.empty:
        st.info("The pipeline has not recorded any live forecasts yet.")
        return
    a, b, c = st.columns(3)
    season, week = pick_week(totals, "forecast-week", a)
    horizon = b.selectbox("Forecast horizon", ["All horizons", "7d", "24h", "1h"])
    position = c.selectbox("Position", POSITIONS, key="forecast-position")
    sample = totals[totals.season.eq(season) & totals.week.eq(week)]
    if horizon != "All horizons":
        sample = sample[sample.horizon.eq(horizon)]
    snapshots = int(sample.snapshots.sum())
    scored = int(sample.scored.sum())
    a, b, c = st.columns(3)
    a.metric("Saved forecasts", f"{snapshots:,}", border=True)
    b.metric("With actual PPR", f"{scored:,}", border=True)
    c.metric("Latest forecast", timestamp(sample.latest_prediction.max()), border=True)
    st.caption("Counts include all positions. The 7d and 24h forecasts are preliminary.")
    if snapshots and not scored:
        st.info("Actual scores have not been linked to these forecasts yet.")
    elif scored:
        display = sample[["horizon", "model_version", "snapshots", "scored", "mae"]].copy()
        st.dataframe(display, hide_index=True, width="stretch",
                     column_config={"horizon": "Horizon", "model_version": "Model version",
                                    "snapshots": "Forecasts", "scored": "Scored",
                                    "mae": st.column_config.NumberColumn("Live MAE", format="%.2f")})

    records = ml_rows("forecasts", season=season, week=week, horizon=horizon, position=position,
                      unavailable="Forecast details could not be loaded.")
    if records is None:
        return
    if records.empty:
        st.info("No forecasts match these filters.")
        return
    records["matchup"] = records.away_team.fillna("—") + " @ " + records.home_team.fillna("—")
    for field in ["prediction_timestamp", "kickoff_ts_utc"]:
        records[field] = records[field].map(timestamp)
    st.dataframe(records, hide_index=True, width="stretch",
                 column_order=["player", "position", "matchup", "horizon", "predicted_ppr", "actual_ppr",
                               "prediction_timestamp", "kickoff_ts_utc", "preliminary", "model_version", "feature_group"],
                 column_config={"player": "Player", "position": "Position", "matchup": "Matchup",
                                "horizon": "Horizon", "predicted_ppr": st.column_config.NumberColumn(
                                    "Forecast PPR", format="%.2f"),
                                "actual_ppr": st.column_config.NumberColumn("Actual PPR", format="%.2f"),
                                "prediction_timestamp": "Saved at (UTC)", "kickoff_ts_utc": "Kickoff (UTC)",
                                "preliminary": "Preliminary", "model_version": "Model version",
                                "feature_group": "Features"})
    if len(records) == 450:
        st.caption("Showing up to 450 forecasts. Select a position or horizon to narrow the table.")


def active_model_summary(state):
    a, b, c = st.columns(3)
    algorithm = state.stats_algorithm if pd.notna(state.stats_algorithm) else None
    a.metric("Active stats model", ALGORITHMS.get(algorithm, algorithm or "Unavailable"), border=True)
    b.metric("Holdout baseline MAE", f"{state.baseline_mae:.2f} PPR" if pd.notna(state.baseline_mae) else "—",
             border=True, help="Rolling baseline in the active model’s holdout week.")
    full, size = int(state.full_coverage_rows), int(state.labeled_player_games)
    c.metric("Full news coverage", ratio(full, size), border=True, help=f"{full:,} of {size:,} feature rows.")

    st.caption(f"{state.model_name} · Model version {state.model_version} · Registered {timestamp(state.trained_at)}")
    if pd.notna(state.news_algorithm):
        st.caption(f"News model for fully covered players · {ALGORITHMS.get(state.news_algorithm, state.news_algorithm)}")
    if pd.isna(state.run_id):
        st.info("Evaluation for the active model is unavailable.")
        return
    st.caption(f"{week_label(state.latest_week)} holdout")
    for column, (label, value) in zip(st.columns(4), [
        ("Active MAE (PPR)", state.mae), ("Active RMSE (PPR)", state.rmse),
        ("Active R²", state.r2), ("MAE improvement", state.improvement_pct),
    ]):
        suffix = "%" if label == "MAE improvement" else ""
        column.metric(label, f"{value:.2f}{suffix}" if pd.notna(value) else "—", border=True)
    if pd.notna(state.reason):
        st.caption(str(state.reason))


def news_experiment_panel():
    st.subheader("News Experiment")
    st.caption("Google News backfill evaluation. MAE is in PPR points. Negative changes favor news features.")
    if data.DEMO:
        st.info("Experiment results are available in live mode.")
        return

    stage = st.selectbox("Experiment stage", ["all evaluation weeks", "selection", "holdout"],
                         format_func=pretty)
    effect = ml_rows("news_effect", stage=stage, unavailable="The experiment results could not be loaded.")
    if effect is None:
        return
    if effect.empty:
        st.info("No published experiment results match this stage.")
        return
    effect["algorithm"] = effect.algorithm.map(ALGORITHMS).fillna(effect.algorithm)
    st.dataframe(effect, hide_index=True, width="stretch", column_config={
        "algorithm": "Model", "stage": "Stage", "player_games": "Player-games", "weeks": "Weeks",
        "mae_stats": st.column_config.NumberColumn("Stats-only MAE", format="%.2f"),
        "mae_news": st.column_config.NumberColumn("MAE with news", format="%.2f"),
        "mae_change": st.column_config.NumberColumn("MAE change", format="%+.2f"),
        "pct_change": st.column_config.NumberColumn("Change (%)", format="%+.2f"),
        "ci95_low": st.column_config.NumberColumn("95% CI lower", format="%+.2f"),
        "ci95_high": st.column_config.NumberColumn("95% CI upper", format="%+.2f"),
    })


def machine_learning():
    st.title("ML Performance")
    st.caption("Compare historical model accuracy and review forecasts saved before kickoff.")
    mode = st.radio("View", ["Historical backtest", "Saved pregame forecasts", "News Experiment"], horizontal=True)
    if mode == "News Experiment":
        news_experiment_panel()
        return
    if mode == "Saved pregame forecasts":
        forecast_panel()
        return

    status = ml_rows("model_status", unavailable="The active model status could not be loaded.")
    if status is None:
        return
    if status.empty:
        st.info("No active production model is registered.")
        return
    if len(status) != 1:
        st.error("The warehouse returned multiple active model registrations.")
        return

    state = status.iloc[0]
    active_model_summary(state)
    if pd.notna(state.run_id):
        backtest_panel(state.run_id, state.latest_week)


def classification():
    st.title("Headline Classification")
    st.caption("Browse the events tagged in NFL headlines and see how much of the news feed has been labeled.")
    live = not data.CLASSIFICATION_DEMO
    _, params = news_filters("labels", 60, live=live)
    counts = data.read("label_counts", live=live, **params)
    total = int(counts.headlines.sum())
    labeled = counts[counts.classified.eq(True)].copy()
    covered = int(labeled.headlines.sum())
    a, b, c = st.columns(3)
    a.metric("Headlines in view", f"{total:,}", border=True)
    b.metric("Classified headlines", f"{covered:,}", border=True)
    c.metric("Classification coverage", ratio(covered, total), border=True)
    st.caption("Coverage is the share of collected headlines in this view with a matching label.")
    if covered:
        st.caption(f"Latest label in this view: {timestamp(labeled.latest_label.max())}")
        a, b = st.columns(2)
        with a:
            st.subheader("What the news covers")
            chart(alt.Chart(labeled.fillna({"event_type": "Unspecified"})).mark_bar(color=ORANGE).encode(
                y=alt.Y("event_type:N", title=None, sort="-x"),
                x=alt.X("sum(headlines):Q", title="Classified headlines"),
                tooltip=["event_type:N", alt.Tooltip("sum(headlines):Q", title="Headlines")],
            ))
        with b:
            st.subheader("Direction by news source")
            labeled["source_name"] = labeled.source.map(SOURCES).fillna(labeled.source)
            chart(alt.Chart(labeled.fillna({"direction": "Unspecified"})).mark_bar().encode(
                x=alt.X("sum(headlines):Q", title="Classified headlines"),
                y=alt.Y("direction:N", title=None, sort="-x"),
                color=alt.Color("source_name:N", title="Source", scale=SOURCE_SCALE),
                tooltip=["direction:N", "source_name:N", alt.Tooltip("sum(headlines):Q", title="Headlines")],
            ))
    else:
        st.info("No classified articles match these collection dates and source.")

    st.subheader("Browse headlines")
    a, b, c = st.columns([1, 1, 1.5])
    categories = sorted(labeled.event_type.dropna().unique())
    directions = sorted(labeled.direction.dropna().unique())
    category = a.selectbox("Category", ["All categories", "Unclassified", *categories],
                           format_func=lambda v: pretty(v) if v in categories else v)
    direction = b.selectbox("Direction", ["All directions", *directions],
                            format_func=lambda v: pretty(v) if v in directions else v)
    search = c.text_input("Search headline titles", max_chars=100).strip()
    news = data.read("headline_list", live=live, **params, event_type=category,
                     direction=direction, search=search)
    if news.empty:
        st.info("No headlines match these filters.")
        return
    news["event_type"] = [pretty(event) if pd.notna(event) else ("Unspecified" if classified else "Unclassified")
                          for event, classified in zip(news.event_type, news.classified)]
    news["source"] = news.source.map(SOURCES).fillna(news.source)
    news["published_at_utc"] = news.published_at_utc.map(timestamp)
    st.dataframe(news, hide_index=True, width="stretch",
                 column_order=["title", "source", "event_type", "direction", "severity", "published_at_utc", "link"],
                 column_config={"title": st.column_config.TextColumn("Headline", width="large"),
                                "source": "Source", "event_type": "Category", "direction": "Direction",
                                "severity": "Severity", "published_at_utc": "Published (UTC)",
                                "link": st.column_config.LinkColumn("Article", display_text="Read article")})
    st.caption("Labels are generated by AI. The table shows up to 250 headlines, newest first.")


@st.cache_data(ttl=1800, show_spinner=False)
def assistant_players():
    if data.ASSISTANT_DEMO:
        from dashboard.preview import DEMO_PLAYERS

        return DEMO_PLAYERS
    from assistant.ask import list_players

    return list_players()


@st.cache_resource
def request_history():
    return deque(), Lock()


def admit_assistant_request(now):
    """Bound the number of paid requests made by this application instance."""
    maximum = int(os.getenv("NFL_ASSISTANT_REQUESTS_PER_HOUR", "60"))
    calls, lock = request_history()
    with lock:
        while calls and calls[0] <= now - 3600:
            calls.popleft()
        if len(calls) >= maximum:
            return False
        calls.append(now)
        return True


def assistant():
    st.title("AI Assistant")
    st.caption("Ask about a player's recent games and NFL headlines. Saved forecasts are shown when available.")
    try:
        players = assistant_players()
    except DefaultCredentialsError:
        st.info("Sign in to Google Cloud on the host to load real player data.")
        return
    if not players:
        st.info("No players are available yet.")
        return
    lookup = {p["player_id"]: p for p in players}

    def name(player_id):
        p = lookup[player_id]
        return f"{p['full_name']} ({p['position']}, {p['team'] or '—'})"

    with st.form("ask-player"):
        player = st.selectbox("Player", list(lookup), index=None, format_func=name,
                              placeholder="Select a player")
        question = st.text_input("Question", value="How has this player been trending?", max_chars=300)
        ask = st.form_submit_button("Ask assistant", type="primary")

    if ask and not (player and question.strip()):
        st.info("Choose a player and enter a question.")
    elif ask:
        now = time.monotonic()
        last_request = st.session_state.get("last_assistant_request", 0)
        if last_request and now - last_request < 10:
            st.info("Wait a few seconds before asking another question.")
        elif not data.ASSISTANT_DEMO and not admit_assistant_request(now):
            st.info("The assistant has reached its hourly limit. Please try again later.")
        else:
            st.session_state.last_assistant_request = now
            st.session_state.pop("assistant_response", None)
            with st.spinner("Checking player data and preparing an answer…"):
                try:
                    if data.ASSISTANT_DEMO:
                        from dashboard.preview import demo_answer

                        result = demo_answer(player)
                    else:
                        from assistant.ask import answer

                        result = answer(player, question, labels_table=data.LABELS,
                                        include_forecast=data.ASSISTANT_FORECASTS)
                    st.session_state.assistant_response = (name(player), result)
                except Exception:
                    logging.getLogger(__name__).exception("Assistant request failed")
                    st.error("The assistant could not answer right now. Try again in a moment.")

    if response := st.session_state.get("assistant_response"):
        player_name, result = response
        st.subheader(player_name)
        st.text(result["answer"])
        fc = result["context"]["forecast"]
        if fc:
            st.metric("Saved forecast", f"{fc['predicted_ppr']:.1f} PPR",
                      help=f"Week {fc['week']} · {fc['prediction_horizon']} horizon", border=True)
        elif data.ASSISTANT_FORECASTS:
            st.caption("A saved forecast was not available for this answer.")
        else:
            st.caption("This answer uses recent games and news. Forecasts are currently off.")
        if result["headlines_cited"]:
            st.subheader("Sources")
            sources = pd.DataFrame(result["headlines_cited"])
            sources = sources[sources.link.fillna("").map(
                lambda value: bool(re.match(r"https?://", value, flags=re.IGNORECASE))
            )].copy()
            sources["citation"] = sources.get("citation", "")
            sources["published_at_utc"] = sources.published_at_utc.map(timestamp)
            st.dataframe(sources, hide_index=True, width="stretch",
                         column_order=["citation", "title", "source", "published_at_utc", "link"],
                         column_config={"citation": "Citation", "title": "Headline", "source": "Source",
                                        "published_at_utc": "Published (UTC)",
                                        "link": st.column_config.LinkColumn("Article", display_text="Read article")})
