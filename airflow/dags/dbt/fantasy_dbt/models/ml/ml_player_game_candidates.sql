{% set games_sql %}
    select
        game_id, season, week, kickoff_ts_utc, home_team, away_team,
        timestamp_sub(kickoff_ts_utc, interval 1 hour) as prediction_cutoff
    from {{ ref('dim_game') }}
    where game_type = 'REG' and kickoff_ts_utc is not null
{% endset %}

{{ ml_candidate_features(games_sql, ref('ml_observed_player_games')) }}
