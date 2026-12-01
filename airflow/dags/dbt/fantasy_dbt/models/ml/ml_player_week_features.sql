{{ config(materialized='table', cluster_by=['season', 'week']) }}

select i.*, p.fantasy_points_ppr, p.label_available_at
from {{ ref('ml_player_game_inputs') }} i
join {{ ref('ml_observed_player_games') }} p using (player_id, game_id, season, week, team)
where p.label_available_at <= current_timestamp()
