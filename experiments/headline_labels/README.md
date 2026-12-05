# AI headline labels experiment

Question: **does reading the headlines beat counting them?** Today the only news features are
counts (`headline_count`, `espn_tag_count`, `mean_match_confidence`), so "Player X ruled out
with a hamstring injury" weighs the same as "Five sleepers for Week 14". Here an LLM (Gemini on
Vertex AI) labels every headline once, and the labels become player-game features. The team's
own evaluation then compares three feature sets on the same player-games:

| Feature set | Columns added to the stats features |
|---|---|
| `stats` | none |
| `news` | `headline_count`, `espn_tag_count`, `mean_match_confidence` |
| `ai_news` | `ai_headline_count`, `ai_injury_negative`, `ai_injury_severity_max`, `ai_return_count`, `ai_role_up`, `ai_role_down`, `ai_net_direction`, `ai_noise_share` |

Same models, same expanding weekly splits, same MAE/RMSE and the same 1% promotion rule
(`ml/config.py: MIN_IMPROVEMENT`).

**Writes only** `ai.headline_labels` in BigQuery (new dataset) and local files. No DAG, dbt
model, mlops table or live model changes. The small change in `ml/features.py` /
`ml/evaluate.py` adds the optional `ai_news` group; production training still uses
`stats` + `news` exactly as before.

## What the LLM records per headline

| Field | Values |
|---|---|
| `event_type` | `injury`, `injury_return`, `role_change`, `transaction`, `suspension`, `coaching_scheme`, `performance`, `off_field`, `noise` |
| `direction` | `positive`, `negative`, `neutral`: effect on the player's fantasy points next game (noise is always neutral) |
| `severity` | `none`, `minor` (questionable, limited practice), `moderate` (likely misses a game, named starter, benched), `major` (IR, season-ending, trade, multi-game suspension) |
| `players` | every player the headline is about, by full roster name ("Hollywood Brown" → "Marquise Brown"), each with its own event/direction/severity |

The full instructions are `SYSTEM_PROMPT` in `news_ai/classify.py`. Labels use only the
headline text, and the features keep the 7-day publish-time window, so the point-in-time rules
still hold.

## Steps

Prerequisite: the news backfill has been loaded (`experiments/news_backfill/backfill.py`), so
`experiments.google_news_backfill` exists.

```bash
cd ~/nfl-fantasy-pipeline
source .venv/bin/activate          # or: python3 -m venv ~/exp-env && source ~/exp-env/bin/activate
pip install -r experiments/headline_labels/requirements.txt

# 1. Label headlines (cached in ai.headline_labels; reruns only label new ones)
python -m news_ai.job --dry-run    # how many need labels, no LLM calls
python -m news_ai.job --limit 50   # small paid test; check a few rows in BigQuery
python -m news_ai.job              # everything: production fact_headline + backfill

# 2. Draw 200 random headlines and label them by hand (do NOT look at the LLM labels)
python experiments/headline_labels/sample.py      # -> hand_labels.csv

# 3. LLM vs keyword baseline vs hand labels
python experiments/headline_labels/validate.py hand_labels.csv

# 4. stats vs news counts vs AI-labelled news: the news backfill experiment picks up the labels
python experiments/news_backfill/experiment.py
```

The experiment only needs the backfill labelled: `python -m news_ai.job --source backfill`.
`--thinking minimal` turns down the model's (billed) thinking tokens.

## Hand labelling guide (`hand_labels.csv`)

Fill `event_type`, `direction`, `severity` with the values in the table above, and
`main_player` with the full name of the player the headline is mainly about (blank if none).
Judge the headline as a fantasy manager would on the day it was published. When a headline has
two events, label the one that matters most for fantasy points. Use `notes` for unclear cases.

## Outputs

- `headline_label_validation/`: `summary.md` (accuracy, macro-F1, player recall for the LLM
  and for the keyword / name-in-title baseline), `per_class.txt` (confusion matrices),
  `llm_mistakes.csv`, `llm_vs_keywords.png`.
- `news_experiment_results/` (from `experiments/news_backfill/experiment.py`): `summary.md` now
  has three comparisons (counts vs stats, AI vs stats, AI vs counts) with 95% bootstrap CIs and the
  promotion rule for each feature set; `ai_news_effect.csv`, `ai_feature_summary.csv`; charts 1
  and 2 show all three feature sets.

## Cost

About 25 headlines per Gemini call, each headline labelled once (about 620 calls for the
15.4k backfilled headlines, about 1,000 for backfill + production). It is billed to the GCP
project. Thinking tokens are billed as output, so `--thinking minimal` is much cheaper than the
default. Use `--dry-run` to see the count first.

Undo: `bq rm -r -f -d ba882-team03-kalshi:ai`.
