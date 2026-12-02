"""Backfill Google News headlines for every day of the season (EXPERIMENT ONLY).

Uses the same 4 searches as the production ingestion (functions/ingest/main.py) but asks
Google News for one past day at a time (`after:` / `before:`), so the whole season gets
consistent, gap-free coverage. Writes ONLY to `experiments.google_news_backfill`; the
production `raw` tables, DAGs and models are not touched.

    python experiments/news_backfill/backfill.py                 # 2026-09-01 .. yesterday
    python experiments/news_backfill/backfill.py --start 2026-11-01 --end 2026-11-07

Progress is saved per day under ./backfill_cache, so if it stops you can rerun the same
command and it continues where it left off.
"""
import argparse
import datetime as dt
import json
import time
from pathlib import Path
from urllib.parse import quote

import feedparser
import pandas as pd
import requests
from google.cloud import bigquery

PROJECT = "ba882-team03-kalshi"
LOCATION = "us-central1"
DATASET = "experiments"
TABLE = f"{PROJECT}.{DATASET}.google_news_backfill"
HEADERS = {"User-Agent": "Mozilla/5.0 (BA882 class project)"}
GOOGLE_QUERIES = {                      # identical to functions/ingest/main.py
    "nfl": "NFL",
    "injury": "NFL injury",
    "fantasy": "fantasy football",
    "depth": "NFL starter OR benched OR promoted",
}


def fetch(query, day, pause):
    """One Google News RSS search restricted to a single calendar day."""
    nxt = day + dt.timedelta(days=1)
    q = f"{query} after:{day:%Y-%m-%d} before:{nxt:%Y-%m-%d}"
    url = ("https://news.google.com/rss/search?q=" + quote(q) + "&hl=en-US&gl=US&ceid=US:en")
    for attempt in range(5):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=20)
            if resp.status_code == 200:
                return feedparser.parse(resp.content).entries, 200
            status = resp.status_code
        except requests.RequestException as error:
            status = type(error).__name__
        wait = pause * (2 ** attempt) * 2          # back off harder on 429 / 503
        print(f"    {query!r} {day}: status {status}, retrying in {wait:.0f}s")
        time.sleep(wait)
    return [], status


def rows_for(entries, label, day):
    rows = []
    for e in entries:
        published = pd.to_datetime(e.get("published"), utc=True, errors="coerce")
        source = e.get("source")
        rows.append({
            "query_day": day.isoformat(),
            "query": label,
            "title": e.get("title"),
            "link": e.get("link"),
            "publisher": source.get("title") if hasattr(source, "get") else None,
            "published_at": published.isoformat() if pd.notna(published) else None,
        })
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2026-09-01")
    parser.add_argument("--end", default=(dt.date.today() - dt.timedelta(days=1)).isoformat())
    parser.add_argument("--pause", type=float, default=2.5, help="seconds between requests")
    parser.add_argument("--cache", default="backfill_cache")
    args = parser.parse_args()

    start, end = dt.date.fromisoformat(args.start), dt.date.fromisoformat(args.end)
    cache = Path(args.cache)
    cache.mkdir(exist_ok=True)
    days = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    print(f"Backfilling {len(days)} days x {len(GOOGLE_QUERIES)} queries ({start} .. {end})")

    for n, day in enumerate(days, 1):
        path = cache / f"{day}.json"
        if path.exists():
            continue
        rows, statuses = [], {}
        for label, query in GOOGLE_QUERIES.items():
            entries, statuses[label] = fetch(query, day, args.pause)
            rows += rows_for(entries, label, day)
            time.sleep(args.pause)
        ok = all(s == 200 for s in statuses.values())
        # Only cache complete days, so a failed day is retried on the next run.
        if ok:
            path.write_text(json.dumps(rows))
        in_day = sum(1 for r in rows if r["published_at"] and r["published_at"][:10] == day.isoformat())
        print(f"[{n}/{len(days)}] {day}: {len(rows)} headlines ({in_day} published that day)"
              + ("" if ok else f"  !! incomplete {statuses}, will retry on rerun"))

    # ---------------------------------------------------------------- load to BigQuery
    frames = [pd.DataFrame(json.loads(p.read_text())) for p in sorted(cache.glob("*.json"))]
    frames = [f for f in frames if not f.empty]
    if not frames:
        raise SystemExit("No headlines collected; check the messages above.")
    df = pd.concat(frames, ignore_index=True)
    df["published_at"] = pd.to_datetime(df.published_at, utc=True, errors="coerce")
    df["query_day"] = pd.to_datetime(df.query_day).dt.date
    df = (df.dropna(subset=["title", "published_at"])
            .sort_values("published_at")
            .drop_duplicates(subset=["title"], keep="first")      # same story found by 2+ queries
            .reset_index(drop=True))
    df["backfilled_at"] = pd.Timestamp.now(tz="UTC")

    bq = bigquery.Client(project=PROJECT, location=LOCATION)
    bq.create_dataset(bigquery.Dataset(f"{PROJECT}.{DATASET}"), exists_ok=True)
    job = bq.load_table_from_dataframe(
        df, TABLE, job_config=bigquery.LoadJobConfig(write_disposition="WRITE_TRUNCATE"))
    job.result()
    days_with_news = df.published_at.dt.date.nunique()
    print(f"\nLoaded {len(df):,} unique headlines into {TABLE}")
    print(f"Published dates covered: {df.published_at.min():%Y-%m-%d} .. {df.published_at.max():%Y-%m-%d} "
          f"({days_with_news} distinct days)")
    near = (pd.to_datetime(df.published_at.dt.date) - pd.to_datetime(df.query_day)).abs().le(pd.Timedelta(days=1))
    print(f"Headlines published within 1 day of the day searched: {near.mean():.0%}")
    if near.mean() < 0.5:
        print("WARNING: most headlines don't match the searched day; Google may be ignoring the date filter.")


if __name__ == "__main__":
    main()
