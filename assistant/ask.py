"""AI fantasy assistant: answer a question about one player, grounded in our BigQuery data.

Flow: retrieve (SQL) -> build a context block -> one LLM call (Gemini on Vertex AI).
No Streamlit here, so it can be tested from the command line:

    python -m assistant.ask "Bijan Robinson" "Should I start him this week?"
    python -m assistant.ask "Bijan Robinson" "How has he been trending?" --as-of 2026-11-20T12:00:00Z
"""
import argparse
import datetime as dt
import logging
import os
import re

from google.api_core.exceptions import Forbidden, NotFound
from google.cloud import bigquery

PROJECT = os.environ.get("NFL_PROJECT", "ba882-team03-kalshi")
BQ_LOCATION = os.environ.get("NFL_BQ_LOCATION", "us-central1")
LLM_MODEL = os.environ.get("NFL_LLM_MODEL", "gemini-3.5-flash")
LLM_LOCATION = os.environ.get("NFL_LLM_LOCATION", "global")
# Optional: AI headline labels from the classification job. Leave unset until that table exists.
LABELS_TABLE = os.environ.get("NFL_LABELS_TABLE", "")  # e.g. "ba882-team03-kalshi.ai.headline_labels"

MART = f"`{PROJECT}.mart`"
STAGING = f"`{PROJECT}.staging`"
MLOPS = f"`{PROJECT}.mlops`"

NEWS_DAYS = 7
MAX_HEADLINES = 20
RECENT_GAMES = 5
LOGGER = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are a fantasy football assistant for PPR leagues.
Answer ONLY from the DATA block you are given: the model forecast, recent games and headlines.
Rules:
- Cite headlines you rely on by their tag, e.g. [H2]. Do not invent news, injuries or stats.
- If the DATA does not cover the question (e.g. no forecast, no recent news), say so plainly.
- Mention the model's projected PPR points when there is one, and treat it as an estimate, not a promise.
- If there is no saved forecast in the DATA, do not invent a point projection. Use the recent results and news.
- Weigh recent news against the stats: injuries, returns and role changes matter more than hype pieces.
- Give a clear recommendation when asked (start / sit / it's close), then 2-4 short reasons.
- Keep it under 150 words. No gambling advice."""


def _bq():
    return bigquery.Client(project=PROJECT, location=BQ_LOCATION)


def _run(sql, params):
    job = _bq().query(sql, job_config=bigquery.QueryJobConfig(query_parameters=params))
    return [dict(r) for r in job.result()]


def _ts(value):
    if value is None:
        return dt.datetime.now(dt.timezone.utc)
    if isinstance(value, str):
        value = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value


# ---------------------------------------------------------------- retrieval

def find_players(name, limit=10):
    """Players whose name contains `name` (case-insensitive). Used for lookups and the dropdown."""
    return _run(f"""
        select player_id, full_name, position, team, injury_status, last_week_seen
        from {MART}.dim_player
        where lower(full_name) like concat('%', lower(@name), '%')
        order by last_week_seen desc, full_name
        limit {int(limit)}""",
        [bigquery.ScalarQueryParameter("name", "STRING", name.strip())])


def list_players():
    """All players, most recently active first (for a dropdown)."""
    return _run(f"""
        select player_id, full_name, position, team
        from {MART}.dim_player
        order by last_week_seen desc, full_name""", [])


def get_context(player_id, as_of=None, *, labels_table=None, include_forecast=True):
    """Everything the LLM is allowed to see about one player, as of a point in time."""
    as_of = _ts(as_of)
    p = [bigquery.ScalarQueryParameter("pid", "STRING", player_id),
         bigquery.ScalarQueryParameter("as_of", "TIMESTAMP", as_of)]

    player = _run(f"""
        select player_id, full_name, position, team, injury_status, sleeper_status
        from {MART}.dim_player where player_id = @pid""", p[:1])
    if not player:
        return {"as_of": as_of, "player": None, "forecast": None, "games": [], "headlines": []}

    forecast = []
    if include_forecast:
        try:
            forecast = _run(f"""
                select f.game_id, f.season, f.week, f.predicted_ppr, f.prediction_horizon,
                       f.prediction_timestamp, f.feature_group, f.news_coverage, f.model_version,
                       g.kickoff_ts_utc, g.home_team, g.away_team
                from {MLOPS}.prediction_history f
                join {MART}.dim_game g using (game_id)
                where f.player_id = @pid
                  and g.kickoff_ts_utc > @as_of
                  and f.prediction_timestamp <= @as_of
                order by g.kickoff_ts_utc, f.prediction_timestamp desc
                limit 1""", p)
        except (Forbidden, NotFound) as error:
            LOGGER.warning("Forecast context unavailable: %s", error)

    games = _run(f"""
        select pw.season, pw.week, pw.team, pw.opponent_team, pw.fantasy_points_ppr,
               pw.targets, pw.receptions, pw.receiving_yards, pw.carries, pw.rushing_yards,
               pw.passing_yards, pw.passing_tds, pw.rushing_tds, pw.receiving_tds
        from {STAGING}.stg_player_week pw
        join {MART}.dim_game g using (game_id)
        where pw.player_id = @pid and g.kickoff_ts_utc < @as_of
        order by g.kickoff_ts_utc desc
        limit {RECENT_GAMES}""", p)

    labels_table = LABELS_TABLE if labels_table is None else labels_table
    if labels_table:
        if not re.fullmatch(r"[a-z][a-z0-9-]+\.[A-Za-z0-9_]+\.[A-Za-z0-9_]+", labels_table):
            raise ValueError("Expected a fully qualified BigQuery labels table")
        label_cols = "l.event_type, l.direction, l.severity"
        label_join = f"""left join (
            select headline_id, event_type, direction, severity
            from `{labels_table}`
            qualify row_number() over (partition by headline_id order by labeled_at desc) = 1
        ) l on l.headline_id = h.headline_key"""
    else:
        label_cols = ("cast(null as string) as event_type, cast(null as string) as direction, "
                      "cast(null as string) as severity")
        label_join = ""
    headlines = _run(f"""
        select h.headline_key, h.title, h.source, h.link, h.published_at_utc,
               b.match_confidence, {label_cols}
        from {MART}.bridge_headline_player b
        join {MART}.fact_headline h using (headline_key)
        {label_join}
        where b.player_id = @pid
          and h.published_at_utc <= @as_of
          and h.published_at_utc > timestamp_sub(@as_of, interval {NEWS_DAYS} day)
        qualify row_number() over (partition by h.headline_key order by b.match_confidence desc) = 1
        order by h.published_at_utc desc
        limit {MAX_HEADLINES}""", p)

    return {"as_of": as_of, "player": player[0],
            "forecast": forecast[0] if forecast else None, "games": games, "headlines": headlines}


# ---------------------------------------------------------------- prompt

def _fmt(x, nd=1):
    return "-" if x is None else (f"{x:.{nd}f}" if isinstance(x, float) else str(x))


def build_data_block(ctx):
    pl, fc = ctx["player"], ctx["forecast"]
    lines = [f"AS OF: {ctx['as_of']:%Y-%m-%d %H:%M} UTC"]
    lines.append(f"PLAYER: {pl['full_name']} ({pl['position']}, {pl['team']}); "
                 f"Sleeper injury status: {pl.get('injury_status') or 'none listed'}")

    if fc:
        opp = fc["away_team"] if fc["home_team"] == pl["team"] else fc["home_team"]
        where = "home" if fc["home_team"] == pl["team"] else "away"
        news = "stats + news" if fc["feature_group"] != "stats" else "stats only"
        lines.append(f"MODEL FORECAST: {fc['predicted_ppr']:.1f} PPR points, {fc['season']} week {fc['week']} "
                     f"vs {opp} ({where}), kickoff {fc['kickoff_ts_utc']:%a %b %d %H:%M} UTC; "
                     f"{fc['prediction_horizon']} forecast, features: {news}")
    else:
        lines.append("MODEL FORECAST: none provided")

    lines.append(f"LAST {len(ctx['games'])} GAMES (newest first):")
    for g in ctx["games"]:
        lines.append(f"  wk {g['week']} vs {g['opponent_team']}: {_fmt(g['fantasy_points_ppr'])} PPR | "
                     f"tgt {_fmt(g['targets'], 0)} rec {_fmt(g['receptions'], 0)} rec_yd {_fmt(g['receiving_yards'], 0)} | "
                     f"car {_fmt(g['carries'], 0)} rush_yd {_fmt(g['rushing_yards'], 0)} | "
                     f"pass_yd {_fmt(g['passing_yards'], 0)} | "
                     f"TD pass/rush/rec {_fmt(g['passing_tds'], 0)}/{_fmt(g['rushing_tds'], 0)}/{_fmt(g['receiving_tds'], 0)}")
    if not ctx["games"]:
        lines.append("  (none)")

    lines.append(f"HEADLINES, last {NEWS_DAYS} days (newest first):")
    for i, h in enumerate(ctx["headlines"], 1):
        label = ""
        if h.get("event_type"):
            label = f" [label: {h['event_type']}, {h.get('direction') or '?'}, {h.get('severity') or '?'}]"
        lines.append(f"  [H{i}] {h['published_at_utc']:%b %d} ({h['source']}): {h['title']}{label}")
    if not ctx["headlines"]:
        lines.append("  (no headlines matched to this player)")
    return "\n".join(lines)


# ---------------------------------------------------------------- LLM

_client = None


def _llm():
    global _client
    if _client is None:
        from google import genai
        _client = genai.Client(vertexai=True, project=PROJECT, location=LLM_LOCATION)
    return _client


def answer(player_id, question, as_of=None, *, labels_table=None, include_forecast=True):
    """Returns {"answer": str, "headlines_cited": [...], "context": ctx, "prompt": str}."""
    from google.genai import types

    ctx = get_context(player_id, as_of, labels_table=labels_table, include_forecast=include_forecast)
    if ctx["player"] is None:
        return {"answer": f"No player found with id {player_id}.", "headlines_cited": [],
                "context": ctx, "prompt": ""}

    prompt = f"DATA:\n{build_data_block(ctx)}\n\nQUESTION: {question.strip()}"
    thinking = None
    if LLM_MODEL.rsplit("/", 1)[-1].startswith("gemini-3"):
        thinking = types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW)
    resp = _llm().models.generate_content(
        model=LLM_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(system_instruction=SYSTEM_PROMPT, temperature=0.2,
                                          max_output_tokens=2048, thinking_config=thinking),
    )
    text = (resp.text or "").strip() or "The model returned no answer. Try rephrasing the question."
    cited = sorted({int(n) for n in re.findall(r"\[H(\d+)\]", text)})
    cited_headlines = [dict(ctx["headlines"][n - 1], citation=f"H{n}")
                       for n in cited if 0 < n <= len(ctx["headlines"])]
    return {"answer": text, "headlines_cited": cited_headlines, "context": ctx, "prompt": prompt}


# ---------------------------------------------------------------- CLI

def main():
    ap = argparse.ArgumentParser(description="Ask the AI fantasy assistant about one player.")
    ap.add_argument("player", help="player name (or part of it)")
    ap.add_argument("question")
    ap.add_argument("--as-of", help="pretend 'now' is this UTC time, e.g. 2026-11-20T12:00:00Z")
    ap.add_argument("--show-prompt", action="store_true", help="print the data sent to the LLM")
    args = ap.parse_args()

    matches = find_players(args.player)
    if not matches:
        raise SystemExit(f"No player matching '{args.player}'.")
    if len(matches) > 1:
        print("Several matches, using the first:")
        for m in matches:
            print(f"  {m['full_name']} ({m['position']}, {m['team']})  id={m['player_id']}")
    result = answer(matches[0]["player_id"], args.question, args.as_of)
    if args.show_prompt:
        print("\n--- DATA SENT TO THE LLM ---\n" + result["prompt"] + "\n----------------------------")
    print("\n" + result["answer"])
    if result["headlines_cited"]:
        print("\nSources:")
        for h in result["headlines_cited"]:
            print(f"  - {h['title']} ({h['source']}) {h['link']}")


if __name__ == "__main__":
    main()
