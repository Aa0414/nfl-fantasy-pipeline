-- Use the warehouse clock in the same statement that reads the feature sources.
with upcoming as (
    select
        game_id, season, week, kickoff_ts_utc, home_team, away_team,
        {{ ml_inference_clock() }} as as_of_timestamp
    from {{ ref('dim_game') }}
    where game_type = 'REG' and not is_played
)

select *,
    case
        when as_of_timestamp >= timestamp_sub(kickoff_ts_utc, interval 1 hour) then '1h'
        when as_of_timestamp >= timestamp_sub(kickoff_ts_utc, interval 24 hour) then '24h'
        else '7d'
    end as prediction_horizon
from upcoming
where as_of_timestamp < kickoff_ts_utc
    and kickoff_ts_utc <= timestamp_add(as_of_timestamp, interval 7 day)
