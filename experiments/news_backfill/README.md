# News experiment (separate from the production pipeline)

Question: **do news features improve fantasy-point forecasts?** Production can't answer it yet
(Google News has daily gaps and only ~4 covered weeks exist), so this experiment backfills
Google News for the whole season and reruns the team's own evaluation on it.

**Safe:** writes only to the new BigQuery dataset `experiments` and local files. Reads
`mart.ml_player_week_features` / `mart.dim_game`. No DAG, dbt model, mlops table or live model changes.
Undo: `bq rm -r -f -d ba882-team03-kalshi:experiments`.

| Step | Script | Time |
|---|---|---|
| 1. Backfill Google News, one day at a time, same 4 searches as production | `backfill.py` | ~30–60 min (resumable) |
| 2. Rebuild news features from the backfill, run `ml.evaluate` stats vs stats+news, bootstrap CIs, charts | `experiment.py` | ~5–10 min |

```bash
cd ~/nfl-fantasy-pipeline
python3 -m venv ~/exp-env && source ~/exp-env/bin/activate
pip install --no-cache-dir -r experiments/news_backfill/requirements.txt
python experiments/news_backfill/backfill.py
python experiments/news_backfill/experiment.py
```

**AI-labelled news (third feature set).** If `ai.headline_labels` covers the backfill
(`python -m news_ai.job --source backfill`, see `experiments/headline_labels/README.md`),
`experiment.py` also evaluates stats + AI-labelled news (LLM event type, direction, severity,
player names) on the same player-games. `--ai off` runs the original two-way comparison;
`--ai on` forces it with incomplete labels (the AI features then undercount).

Outputs in `news_experiment_results/`: `summary.md`, `news_effect.csv` (MAE change + 95% CI per model),
`comparison.csv`, 4 PNG charts for slides.

Method checks (synthetic data): random headlines → no effect detected (CI includes 0);
headlines that carry signal → ~20% MAE drop detected, CI below 0, promoted by the team's rule.

Caveats: backfilled headlines count as available at publish time (live ingestion uses ingestion
time); searching past dates returns what Google ranks today; Google caps ~100 results per search
(hence one day per search); Google has no ESPN athlete tags (`espn_tag_count` = 0).
