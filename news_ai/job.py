"""Label every headline that has no AI label yet and append the labels to ai.headline_labels.

Each headline is labelled once and cached, so reruns only pay for new headlines.

    python -m news_ai.job --dry-run          # how many headlines need labels, no LLM calls
    python -m news_ai.job --limit 50         # small paid test
    python -m news_ai.job                    # everything unlabelled (production + experiment backfill)
    python -m news_ai.job --source backfill --thinking minimal   # only what the experiment needs, cheaper

headline_id = to_hex(md5(trim(link))), the same value as mart.fact_headline.headline_key,
so the AI assistant (assistant/ask.py, NFL_LABELS_TABLE) can join on it directly.
"""
import argparse
import datetime as dt
import os

from google.api_core.exceptions import NotFound
from google.cloud import bigquery

from news_ai.classify import BATCH_SIZE, LLM_MODEL, THINKING_LEVEL, WORKERS, classify

PROJECT = os.environ.get("NFL_PROJECT", "ba882-team03-kalshi")
LOCATION = os.environ.get("NFL_BQ_LOCATION", "us-central1")
DATASET = os.environ.get("NFL_AI_DATASET", "ai")
TABLE = f"{PROJECT}.{DATASET}.headline_labels"
SAVE_EVERY = 200  # rows; progress is saved this often, so an interrupted run loses little

SCHEMA = [
    bigquery.SchemaField("headline_id", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("source_table", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("title", "STRING"),
    bigquery.SchemaField("event_type", "STRING"),
    bigquery.SchemaField("direction", "STRING"),
    bigquery.SchemaField("severity", "STRING"),
    bigquery.SchemaField("players", "RECORD", mode="REPEATED", fields=[
        bigquery.SchemaField("name", "STRING"),
        bigquery.SchemaField("team", "STRING"),
        bigquery.SchemaField("event_type", "STRING"),
        bigquery.SchemaField("direction", "STRING"),
        bigquery.SchemaField("severity", "STRING"),
    ]),
    bigquery.SchemaField("model", "STRING"),
    bigquery.SchemaField("prompt_version", "STRING"),
    bigquery.SchemaField("labeled_at", "TIMESTAMP"),
]

SOURCES = {
    "production": f"""
        select headline_key as headline_id, 'fact_headline' as source_table, title
        from `{PROJECT}.mart.fact_headline` where title is not null""",
    "backfill": f"""
        select to_hex(md5(trim(link))) as headline_id, 'google_news_backfill' as source_table, title
        from `{PROJECT}.experiments.google_news_backfill`
        where title is not null and link is not null""",
}


def bq():
    return bigquery.Client(project=PROJECT, location=LOCATION)


def ensure_table(client):
    client.create_dataset(bigquery.Dataset(f"{PROJECT}.{DATASET}"), exists_ok=True)
    table = bigquery.Table(TABLE, schema=SCHEMA)
    table.clustering_fields = ["headline_id"]
    client.create_table(table, exists_ok=True)


def unlabeled(client, sources, limit=None):
    union = "\nunion all\n".join(SOURCES[s] for s in sources)
    sql = f"""
        with candidates as ({union})
        select headline_id, any_value(source_table) as source_table, any_value(title) as title
        from candidates c
        where not exists (select 1 from `{TABLE}` l where l.headline_id = c.headline_id)
        group by headline_id
        order by headline_id
        {f'limit {int(limit)}' if limit else ''}"""
    return [dict(r) for r in client.query(sql).result()]


def save(client, rows):
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    rows = [{**r, "labeled_at": now} for r in rows]
    job = client.load_table_from_json(rows, TABLE, job_config=bigquery.LoadJobConfig(
        schema=SCHEMA, write_disposition="WRITE_APPEND"))
    job.result()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--source", choices=["all", *SOURCES], default="all")
    ap.add_argument("--limit", type=int, help="label at most this many headlines")
    ap.add_argument("--dry-run", action="store_true", help="count unlabelled headlines and stop")
    ap.add_argument("--model", default=LLM_MODEL)
    ap.add_argument("--thinking", choices=["", "minimal", "low", "medium", "high"], default=THINKING_LEVEL,
                    help="model thinking level (thinking tokens are billed); empty = model default")
    ap.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    ap.add_argument("--workers", type=int, default=WORKERS)
    args = ap.parse_args()

    client = bq()
    ensure_table(client)
    sources = list(SOURCES) if args.source == "all" else [args.source]
    if "backfill" in sources:
        try:
            client.get_table(f"{PROJECT}.experiments.google_news_backfill")
        except NotFound:
            if args.source == "backfill":
                raise SystemExit("experiments.google_news_backfill not found; run the news backfill first.")
            print("No experiments.google_news_backfill table; labelling production headlines only.")
            sources.remove("backfill")
    todo = unlabeled(client, sources, args.limit)
    print(f"{len(todo):,} unlabelled headlines in {', '.join(sources)} -> {TABLE}")
    if args.dry_run or not todo:
        return

    pending, done = [], 0
    for rows in classify(todo, model=args.model, batch_size=args.batch_size, workers=args.workers,
                         thinking=args.thinking):
        pending += rows
        if len(pending) >= SAVE_EVERY:
            save(client, pending)
            done += len(pending)
            pending = []
            print(f"  saved {done:,}/{len(todo):,}")
    if pending:
        save(client, pending)
        done += len(pending)
    print(f"Done: {done:,} labels saved, {len(todo) - done:,} headlines skipped by the model "
          f"(they stay unlabelled and are retried next run).")


if __name__ == "__main__":
    main()
