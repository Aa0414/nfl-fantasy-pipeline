"""Score the LLM labels and the keyword baseline against hand labels (step 3).

    python experiments/headline_labels/validate.py hand_labels.csv

Writes ./headline_label_validation/ (summary.md, per-class report, confusion matrices, chart).
Player matching is compared with the production rule (whole normalized roster name in the
title, as in dbt int_headline_player_matches).
"""
import argparse
import sys
from pathlib import Path

import pandas as pd
from sklearn.metrics import accuracy_score, classification_report, confusion_matrix, f1_score

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from news_ai.job import PROJECT, TABLE, bq  # noqa: E402
from news_ai.keywords import classify_title  # noqa: E402
from news_ai.labels import DIRECTIONS, EVENT_TYPES, SEVERITIES, SEVERITY_SCORE, norm_name  # noqa: E402

OUT = Path("headline_label_validation")
FIELDS = {"event_type": EVENT_TYPES, "direction": DIRECTIONS, "severity": SEVERITIES}


def load_hand_labels(path):
    hand = pd.read_csv(path, dtype=str).fillna("")
    for field, allowed in FIELDS.items():
        hand[field] = hand[field].str.strip().str.lower()
        bad = hand.loc[~hand[field].isin(allowed), ["headline_id", field]]
        if len(bad):
            raise SystemExit(f"{len(bad)} rows have a missing or invalid {field}, e.g.\n{bad.head()}\n"
                             f"Allowed: {', '.join(allowed)}")
    return hand


def load_llm_labels(client, ids):
    sql = f"""
        select headline_id, event_type, direction, severity,
               array(select p.name from unnest(players) p) as player_names
        from `{TABLE}`
        where headline_id in unnest(@ids)
        qualify row_number() over (partition by headline_id order by labeled_at desc) = 1"""
    from google.cloud import bigquery
    config = bigquery.QueryJobConfig(query_parameters=[bigquery.ArrayQueryParameter("ids", "STRING", ids)])
    return client.query(sql, job_config=config).to_dataframe(create_bqstorage_client=False)


def roster_names(client):
    names = client.query(f"select distinct name_norm from `{PROJECT}.mart.dim_player` "
                         f"where name_norm is not null").to_dataframe(create_bqstorage_client=False)
    return [n for n in names.name_norm if len(n) >= 5]


def title_match(title, names):
    """Production name_in_title rule (int_headline_player_matches)."""
    import re
    t = title.lower()
    t = re.sub(r"['’]s\b", "", t)
    t = re.sub(r"['’.]", "", t)
    t = re.sub(r"[^a-z0-9 -]", " ", t)
    t = " " + re.sub(r"\s+", " ", t).strip() + " "
    return [n for n in names if f" {n} " in t]


def score(hand, predicted, prefix):
    row = {"method": prefix}
    for field in FIELDS:
        y, p = hand[field], predicted[field]
        row[f"{field}_accuracy"] = accuracy_score(y, p)
        row[f"{field}_macro_f1"] = f1_score(y, p, average="macro", zero_division=0)
    row["severity_within_1"] = (hand.severity.map(SEVERITY_SCORE)
                                - predicted.severity.map(SEVERITY_SCORE)).abs().le(1).mean()
    row["noise_vs_news_accuracy"] = accuracy_score(hand.event_type.eq("noise"), predicted.event_type.eq("noise"))
    return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("hand_labels")
    args = ap.parse_args()
    OUT.mkdir(exist_ok=True)

    hand = load_hand_labels(args.hand_labels)
    client = bq()
    llm = load_llm_labels(client, hand.headline_id.tolist())
    missing = set(hand.headline_id) - set(llm.headline_id)
    if missing:
        print(f"WARNING: {len(missing)} hand-labelled headlines have no LLM label yet "
              f"(run python -m news_ai.job); they are left out.")
    hand = hand.loc[~hand.headline_id.isin(missing)].reset_index(drop=True)
    llm = hand[["headline_id"]].merge(llm, on="headline_id", how="left")
    keyword = pd.DataFrame([classify_title(t) for t in hand.title], columns=list(FIELDS))

    results = pd.DataFrame([score(hand, llm, "LLM"), score(hand, keyword, "keyword baseline")])

    # Player matching: does the method find the player the hand label names?
    names = roster_names(client)
    has_player = hand.main_player.str.strip().ne("")
    target = hand.main_player.map(norm_name)
    llm_found = [t in {norm_name(n) for n in ps} for t, ps in zip(target, llm.player_names)]
    rule_found = [t in title_match(title, names) for t, title in zip(target, hand.title)]
    results["player_recall"] = [pd.Series(llm_found)[has_player].mean(),
                                pd.Series(rule_found)[has_player].mean()]
    results.to_csv(OUT / "accuracy.csv", index=False)

    with open(OUT / "per_class.txt", "w") as f:
        for method, pred in (("LLM", llm), ("keyword baseline", keyword)):
            for field, allowed in FIELDS.items():
                f.write(f"===== {method}: {field}\n")
                f.write(classification_report(hand[field], pred[field], labels=list(allowed), zero_division=0))
                cm = pd.DataFrame(confusion_matrix(hand[field], pred[field], labels=list(allowed)),
                                  index=[f"true {a}" for a in allowed], columns=allowed)
                f.write(cm.to_string() + "\n\n")
    disagreements = hand.assign(llm_event=llm.event_type, keyword_event=keyword.event_type)
    disagreements.loc[disagreements.llm_event.ne(disagreements.event_type),
                      ["title", "event_type", "llm_event", "keyword_event"]].to_csv(
        OUT / "llm_mistakes.csv", index=False)

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    show = ["event_type_accuracy", "direction_accuracy", "severity_accuracy", "noise_vs_news_accuracy",
            "player_recall"]
    ax = results.set_index("method")[show].T.plot.bar(figsize=(8, 4), rot=20, color=["#3b6fb6", "#b0b0b0"])
    ax.set_ylim(0, 1)
    ax.set_ylabel("share correct")
    ax.set_title(f"LLM vs keyword baseline on {len(hand)} hand-labelled headlines")
    plt.tight_layout()
    plt.savefig(OUT / "llm_vs_keywords.png", dpi=200)

    lines = [f"# AI headline labels vs hand labels ({len(hand)} headlines)", "",
             "| Metric | LLM | Keyword baseline |", "|---|---|---|"]
    for column in results.columns[1:]:
        lines.append(f"| {column} | {results.loc[0, column]:.1%} | {results.loc[1, column]:.1%} |")
    lines += ["", f"player_recall: share of headlines whose hand-labelled main player is found "
                  f"({int(has_player.sum())} headlines name a player). Keyword column uses the "
                  f"production name-in-title rule."]
    (OUT / "summary.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(f"\nSaved in ./{OUT}/")


if __name__ == "__main__":
    main()
