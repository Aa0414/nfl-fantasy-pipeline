select i.*
from {{ ref('ml_player_game_inputs') }} i
join {{ ref('dim_game') }} g using (game_id)
where not g.is_played and i.kickoff_ts_utc > current_timestamp()
    and i.kickoff_ts_utc <= timestamp_add(current_timestamp(), interval 7 day)
