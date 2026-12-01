-- The raw stats snapshot has no first-seen timestamp. Eight hours after kickoff
-- is the historical availability assumption, and feature joins also require a prior week.
select
    p.player_id, p.game_id, p.season, p.week, p.position, p.team, p.name_norm,
    g.kickoff_ts_utc, timestamp_add(g.kickoff_ts_utc, interval 8 hour) as label_available_at,
    p.fantasy_points_ppr, p.targets, p.receptions, p.rushing_yards, p.passing_yards
from {{ ref('stg_player_week') }} p
join {{ ref('dim_game') }} g using (game_id, season, week)
where g.game_type = 'REG' and p.season_type = 'REG'
    and nullif(p.player_id, '') is not null
    and g.is_played and g.kickoff_ts_utc is not null
    and p.team in (g.home_team, g.away_team)
    and p.fantasy_points_ppr is not null
