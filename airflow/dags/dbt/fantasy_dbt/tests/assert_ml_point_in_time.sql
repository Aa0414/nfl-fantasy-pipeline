select *
from {{ ref('ml_player_game_inputs') }}
where latest_history_available_at is null or latest_history_available_at > prediction_cutoff
    or prediction_cutoff != timestamp_sub(kickoff_ts_utc, interval 1 hour)
    or latest_headline_published_at > prediction_cutoff
    or latest_headline_ingested_at > prediction_cutoff
    or covered_source_days not between 0 and 21
    or news_coverage != case
        when covered_source_days = 0 then 'none'
        when covered_source_days = 21 and news_matchable then 'full'
        else 'partial'
    end
    or is_home not in (0, 1)
    or ppr_sd_3 < 0
    or (news_coverage = 'full' and (
        headline_count is null or espn_tag_count is null or espn_tag_count < 0 or headline_count < espn_tag_count
        or (headline_count > 0 and (mean_match_confidence is null or mean_match_confidence not between 0.7 and 1))
        or (headline_count = 0 and mean_match_confidence is not null)
    ))
    or (news_coverage != 'full' and (
        headline_count is not null or espn_tag_count is not null or mean_match_confidence is not null
    ))
