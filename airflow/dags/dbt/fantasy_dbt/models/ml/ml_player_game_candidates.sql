with games as (
    select
        game_id, season, week, kickoff_ts_utc, home_team, away_team,
        timestamp_sub(kickoff_ts_utc, interval 1 hour) as prediction_cutoff
    from {{ ref('dim_game') }}
    where game_type = 'REG' and kickoff_ts_utc is not null
),

histories as (
    select
        g.game_id, g.season, g.week, g.kickoff_ts_utc, g.prediction_cutoff,
        g.home_team, g.away_team, h.player_id,
        array_agg(struct(h.team, h.position, h.name_norm, h.label_available_at,
            h.fantasy_points_ppr, h.targets, h.receptions, h.rushing_yards, h.passing_yards)
            order by h.kickoff_ts_utc desc, h.game_id desc limit 5) as previous_games
    from games g
    join {{ ref('ml_observed_player_games') }} h
        on h.season = g.season
        and h.week < g.week
        and h.label_available_at <= g.prediction_cutoff
        and h.kickoff_ts_utc >= timestamp_sub(g.prediction_cutoff, interval 42 day)
    group by 1, 2, 3, 4, 5, 6, 7, 8
)

select
    player_id, game_id, season, week, kickoff_ts_utc, prediction_cutoff,
    previous_games[offset(0)].name_norm as player_name_norm,
    previous_games[offset(0)].position as position,
    previous_games[offset(0)].team as team,
    if(previous_games[offset(0)].team = home_team, away_team, home_team) as opponent,
    cast(previous_games[offset(0)].team = home_team as int64) as is_home,
    previous_games[offset(0)].label_available_at as latest_history_available_at,
    previous_games[offset(0)].fantasy_points_ppr as ppr_lag_1,
    (select avg(p.fantasy_points_ppr) from unnest(previous_games) p with offset i where i < 3) as ppr_avg_3,
    (select avg(p.fantasy_points_ppr) from unnest(previous_games) p) as ppr_avg_5,
    (select stddev_pop(p.fantasy_points_ppr) from unnest(previous_games) p with offset i where i < 3) as ppr_sd_3,
    (select avg(p.targets) from unnest(previous_games) p with offset i where i < 3) as targets_avg_3,
    (select avg(p.receptions) from unnest(previous_games) p with offset i where i < 3) as receptions_avg_3,
    (select avg(p.rushing_yards) from unnest(previous_games) p with offset i where i < 3) as rushing_yards_avg_3,
    (select avg(p.passing_yards) from unnest(previous_games) p with offset i where i < 3) as passing_yards_avg_3
from histories
where previous_games[offset(0)].team in (home_team, away_team)
