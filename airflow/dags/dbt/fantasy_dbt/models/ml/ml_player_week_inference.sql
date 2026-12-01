{% set live_games_sql %}
    select game_id, season, week, kickoff_ts_utc, home_team, away_team,
        as_of_timestamp as prediction_cutoff
    from {{ ref('ml_game_prediction_windows') }}
{% endset %}

with live_candidates as (
    {{ ml_candidate_features(live_games_sql, ref('ml_observed_player_games')) }}
),

live_inputs as (
    {{ ml_news_features('live_candidates', live_tags=true) }}
)

select i.*, w.as_of_timestamp, w.prediction_horizon
from live_inputs i
join {{ ref('ml_game_prediction_windows') }} w using (game_id)
