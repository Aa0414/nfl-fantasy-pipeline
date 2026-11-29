"""Summarize the live input tables and coverage without exporting player-level records."""
import json

from ml.config import MART, PROJECT
from ml.warehouse import client, mart, query


def audit(bq):
    tables = ["raw.player_week_raw", "raw.schedule_raw", "raw.espn_news_raw", "raw.google_news_raw",
              "raw.yahoo_news_raw", f"{MART}.ml_player_week_features", f"{MART}.ml_player_week_inference"]
    for name in tables:
        table = bq.get_table(f"{PROJECT}.{name}")
        print(json.dumps({"table": name, "modified": table.modified, "rows": table.num_rows,
                          "columns": {field.name: field.field_type for field in table.schema}}, default=str))

    checks = {
        "raw_stats": f"""
            select season, count(distinct week) as weeks, count(*) as row_count,
                count(distinct if(player_id is not null and game_id is not null,
                    to_json_string(struct(trim(player_id), game_id)), null)) as distinct_valid_keys,
                countif(player_id is not null and game_id is not null) as rows_with_valid_keys,
                countif(fantasy_points_ppr is null) as missing_ppr,
                countif(player_id is null or game_id is null) as missing_keys
            from `{PROJECT}.raw.player_week_raw`
            where position in ('QB', 'RB', 'WR', 'TE')
            group by season order by season
        """,
        "labeled_candidates": f"""
            select o.season, o.week, count(*) as observed_labels, count(f.player_id) as eligible_labels,
                countif(f.news_coverage = 'full') as fully_covered,
                countif(f.news_coverage = 'partial') as partially_covered,
                countif(f.news_coverage = 'none') as without_coverage,
                countif(f.player_id is not null and f.targets_avg_3 is null) as missing_targets_features,
                countif(f.player_id is not null and f.receptions_avg_3 is null) as missing_receptions_features,
                countif(f.player_id is not null and f.passing_yards_avg_3 is null) as missing_passing_features,
                countif(f.player_id is not null and f.rushing_yards_avg_3 is null) as missing_rushing_features,
                sum(f.headline_count) as matched_player_headlines, sum(f.espn_tag_count) as tagged_player_headlines,
                avg(f.mean_match_confidence) as mean_player_match_confidence
            from {mart('ml_observed_player_games')} o
            left join {mart('ml_player_week_features')} f using (player_id, game_id, season, week)
            where o.label_available_at <= current_timestamp()
            group by o.season, o.week order by o.season, o.week
        """,
        "scheduled_games": f"""
            select g.season, g.week, count(distinct g.game_id) as scheduled_games,
                count(distinct if(g.kickoff_ts_utc is null, g.game_id, null)) as unknown_kickoff,
                count(distinct i.game_id) as games_with_candidates_next_7_days, count(i.player_id) as candidates
            from {mart('dim_game')} g
            left join {mart('ml_player_week_inference')} i using (game_id)
            where g.game_type = 'REG' and not g.is_played
            group by g.season, g.week order by g.season, g.week
        """,
        "news_history": f"""
            select source, count(*) as headlines, min(ingested_at_utc) as first_ingestion,
                max(ingested_at_utc) as latest_ingestion, count(distinct date(ingested_at_utc)) as observed_days,
                countif(published_at_utc is null or ingested_at_utc is null) as missing_timestamps,
                countif(published_at_utc > ingested_at_utc) as reversed_timestamps
            from {mart('fact_headline')} group by source order by source
        """,
        "phase1_matching": f"""
            select match_method, count(*) as matched_pairs, count(distinct headline_key) as matched_headlines,
                avg(match_confidence) as heuristic_confidence
            from {mart('bridge_headline_player')} group by match_method order by match_method
        """,
    }
    for name, sql in checks.items():
        print(json.dumps({name: [dict(row) for row in query(bq, sql)]}, default=str))


if __name__ == "__main__":
    audit(client())
