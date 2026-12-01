{% macro ml_news_features(candidate_relation, live_tags=false) %}
with candidates as (
    select *,
        timestamp(date(prediction_cutoff)) as news_end,
        timestamp(date_sub(date(prediction_cutoff), interval 7 day)) as news_start
    from {{ candidate_relation }}
),

-- Presence in the raw feed is a conservative proxy for observed coverage.
-- Use complete UTC days so the same daily-ingestion rule applies to every kickoff.
observed_source_days as (
    {% for table, source_name in [
        ('espn_news_raw', 'espn'), ('google_news_raw', 'google'), ('yahoo_news_raw', 'yahoo')
    ] %}
    select distinct '{{ source_name }}' as source, date(safe_cast(ingested_at as timestamp)) as ingest_day
    from {{ source('raw', table) }}
    where nullif(trim(link), '') is not null and safe_cast(ingested_at as timestamp) is not null
    {% if not loop.last %} union all {% endif %}
    {% endfor %}
),

coverage as (
    select g.game_id, count(d.source) as covered_source_days
    from (select distinct game_id, news_start, news_end from candidates) g
    left join observed_source_days d on d.ingest_day >= date(g.news_start) and d.ingest_day < date(g.news_end)
    group by 1
),

headlines as (
    select *,
        concat(' ', trim(regexp_replace(
            regexp_replace(regexp_replace(lower(title), r"['’.]", ''), r'[^a-z0-9 -]', ' '),
            r'\s+', ' ')), ' ') as title_clean
    from {{ ref('fact_headline') }}
    where published_at_utc <= ingested_at_utc
),

unique_names as (
    select game_id, player_name_norm
    from candidates
    where nullif(player_name_norm, '') is not null
    group by 1, 2
    having count(distinct player_id) = 1
),

matches as (
    select c.game_id, c.player_id, h.headline_key, h.published_at_utc, h.ingested_at_utc,
        max(if(t.name_norm is not null, 1.0, 0.7)) as match_confidence
    from candidates c
    join unique_names u using (game_id, player_name_norm)
    join coverage v on c.game_id = v.game_id and v.covered_source_days = 21
    join headlines h on h.published_at_utc >= c.news_start
        and h.published_at_utc < c.news_end
        and h.ingested_at_utc <= c.prediction_cutoff
    {% if live_tags %}
    left join (
        select distinct trim(e.link) as link, e.ingested_at, {{ norm_name('tag.label') }} as name_norm
        from {{ source('raw', 'espn_news_raw') }} e, unnest(e.tags) tag
        where tag.type = 'athlete' and tag.label is not null
    ) t on h.link = t.link and h.source = 'espn' and c.player_name_norm = t.name_norm
        and t.ingested_at = h.ingested_at_utc and t.ingested_at <= c.prediction_cutoff
    {% else %}
    left join {{ ref('stg_headline_athlete_tags') }} t
        on h.link = t.link and h.source = 'espn' and c.player_name_norm = t.name_norm
    {% endif %}
    where t.name_norm is not null or strpos(h.title_clean, concat(' ', c.player_name_norm, ' ')) > 0
    group by 1, 2, 3, 4, 5
),

counts as (
    select game_id, player_id, count(*) as headline_count,
        countif(match_confidence = 1.0) as espn_tag_count,
        avg(match_confidence) as mean_match_confidence,
        max(published_at_utc) as latest_headline_published_at,
        max(ingested_at_utc) as latest_headline_ingested_at
    from matches
    group by 1, 2
)

select c.* except (player_name_norm, news_start, news_end),
    case
        when v.covered_source_days = 0 then 'none'
        when v.covered_source_days = 21 and u.player_name_norm is not null then 'full'
        else 'partial'
    end as news_coverage,
    v.covered_source_days,
    u.player_name_norm is not null as news_matchable,
    if(v.covered_source_days = 21 and u.player_name_norm is not null, coalesce(n.headline_count, 0), null)
        as headline_count,
    if(v.covered_source_days = 21 and u.player_name_norm is not null, coalesce(n.espn_tag_count, 0), null)
        as espn_tag_count,
    n.mean_match_confidence, n.latest_headline_published_at, n.latest_headline_ingested_at
from candidates c
join coverage v on c.game_id = v.game_id
left join unique_names u on c.game_id = u.game_id and c.player_name_norm = u.player_name_norm
left join counts n on c.game_id = n.game_id and c.player_id = n.player_id
{% endmacro %}
