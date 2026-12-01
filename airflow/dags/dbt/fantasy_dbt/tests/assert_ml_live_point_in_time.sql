select *
from {{ ref('ml_player_week_inference') }}
where as_of_timestamp is null
    or as_of_timestamp >= kickoff_ts_utc
    or as_of_timestamp < timestamp_sub(kickoff_ts_utc, interval 7 day)
    or prediction_cutoff != as_of_timestamp
    or latest_history_available_at is null
    or latest_history_available_at > as_of_timestamp
    or latest_headline_published_at > as_of_timestamp
    or latest_headline_ingested_at > as_of_timestamp
    or prediction_horizon != case
        when as_of_timestamp >= timestamp_sub(kickoff_ts_utc, interval 1 hour) then '1h'
        when as_of_timestamp >= timestamp_sub(kickoff_ts_utc, interval 24 hour) then '24h'
        else '7d'
    end
