"""Draw a random sample of headlines for hand labelling (step 2 of the AI-label experiment).

    python experiments/headline_labels/sample.py            # 200 headlines -> hand_labels.csv

Fill in event_type / direction / severity / main_player for every row WITHOUT looking at the
LLM labels (open the CSV in Google Sheets or Excel), then run validate.py. Allowed values are
in README.md. The sample is random (fixed seed), so accuracy numbers describe the whole feed.
"""
import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from news_ai.job import PROJECT, SOURCES, bq  # noqa: E402

COLUMNS = ["headline_id", "source_table", "title",
           "event_type", "direction", "severity", "main_player", "notes"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--out", default="hand_labels.csv")
    ap.add_argument("--seed", type=int, default=882)
    args = ap.parse_args()
    if Path(args.out).exists():
        raise SystemExit(f"{args.out} already exists; move it first so hand labels are not overwritten.")

    client = bq()
    union = "\nunion all\n".join(SOURCES.values())
    frame = client.query(f"""
        with candidates as ({union})
        select headline_id, any_value(source_table) as source_table, any_value(title) as title
        from candidates
        group by headline_id
        order by farm_fingerprint(concat(headline_id, '{args.seed}'))
        limit {int(args.n)}""").to_dataframe(create_bqstorage_client=False)
    for column in COLUMNS[3:]:
        frame[column] = ""
    frame[COLUMNS].to_csv(args.out, index=False)
    print(f"Wrote {len(frame)} headlines to {args.out} (project {PROJECT}). "
          f"By source: {frame.source_table.value_counts().to_dict()}")


if __name__ == "__main__":
    main()
