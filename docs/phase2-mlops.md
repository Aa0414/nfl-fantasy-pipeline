# Phase 2 NFL fantasy predictions

See the [December 5 production validation](phase2-production-validation.md) for rollout evidence and live sign-off checks, and the [Streamlit integration contract](phase2-streamlit-integration.md) for the reviewed dashboard patch, its SQL, and field mappings.

The target is `fantasy_points_ppr` for a QB, RB, WR or TE in a scheduled regular-season game. Training and model comparison use the cutoff one hour before kickoff. Live forecasts are available from seven days before kickoff until the game starts.

```mermaid
flowchart LR
    Raw["News, Sleeper and weekly stats DAGs"] --> BQ["BigQuery raw"]
    BQ --> DBT["Cosmos nfl_dbt_build"]
    DBT --> Features["dbt ML features and candidate games"]
    DBT -->|Successful stats-triggered build| Airflow["nfl_ml_training"]
    Airflow --> Train["Cloud Run training job"]
    Features --> Train
    Train --> GCS["GCS frozen datasets, reports and model versions"]
    Train --> Registry["BigQuery training and active deployment registry"]
    Features --> Serving["Cloud Run API and batch job"]
    GCS --> Serving
    Registry --> Serving
    Serving --> Pred["BigQuery predictions"]
    DBT -->|Observed PPR| Pred
    Pred --> Looker["Looker Studio monitoring views"]
```

## Data contract

| Inputs | Definition |
| --- | --- |
| Population | A player who appeared in the last 42 days of the same season and whose last observed team is scheduled to play. Training also requires an observed PPR label for that player and team. |
| `ppr_lag_1`, `ppr_avg_3`, `ppr_avg_5` | Latest and rolling PPR from available earlier NFL weeks. Averages use up to their named numbers of prior games. |
| `ppr_sd_3`, `targets_avg_3`, `receptions_avg_3`, `rushing_yards_avg_3`, `passing_yards_avg_3` | Population standard deviation of PPR and averages from up to three prior games. SQL averages ignore null values. |
| `position`, `team`, `opponent`, `is_home` | Position and team from the latest eligible prior game with opponent and home/away from the schedule. |
| `news_coverage`, `covered_source_days` | Presence of a retained raw ingestion on each of the seven complete UTC calendar days before the cutoff day for ESPN, Google and Yahoo. Full means 21 source-days and a usable player name. Zero source-days means none. Other cases mean partial. |
| `headline_count`, `espn_tag_count`, `mean_match_confidence` | Distinct headlines published within those seven UTC days and ingested by cutoff. An ESPN tag or whole normalized name in the title links the headline to the last observed player name. Within-game ambiguous names are suppressed. Matches score 1.0 for a tag and 0.7 for a title; these are rules, with no calibrated interpretation. |

The benchmark and live models share candidate and news feature SQL. Complete coverage permits zero headline counts. Partial or absent coverage leaves news features null and routes to the stats-only model. The ingestion and publication maxima and the latest prior-stat availability timestamp are carried through for dbt assertions. The Python allowlist includes only the feature columns defined above and uses coverage for routing. The reporting mart, current-game stats, current roster and injury snapshots, lines, final scores and `points_vs_baseline` are outside the model feature allowlist.

### Forecast horizons

| `prediction_horizon` | Live window | Interpretation |
| --- | --- | --- |
| `7d` | From 168 hours before kickoff until the 24-hour window | Preliminary initial forecast |
| `24h` | From 24 hours before kickoff until the one-hour window | Preliminary update |
| `1h` | From one hour before kickoff until kickoff | Final forecast |

The live BigQuery statement supplies `as_of_timestamp` using its own clock. The stats, schedule and news reads share that statement snapshot. Statistics also have to pass the existing prior-week and availability checks. Headlines must have been published in the prior seven complete UTC days and ingested by the as-of time. ESPN tags must come from the admitted article version. The live `prediction_timestamp` and `prediction_cutoff` equal the as-of time. A batch can run shortly after the nominal milestone. The exact one-hour training benchmark still comes from `ml_player_week_features`. Compare early forecasts in their own horizon and report them as preliminary.

### Known source limits

- The source code on the audited main commit loads a replace-in-place 2026 stats and schedule snapshot. Run the live audit to verify the actual seasons, weeks, schemas, coverage and sample counts. The initial Phase 1 dashboard describes a smaller historical snapshot.
- Historical schedule records have no publish history. Historical kickoff and team fields are reconstructed from the retained schedule. Schedule changes cannot be replayed.
- Stats have no per-game first-seen time. Historical evaluation uses kickoff plus eight hours and requires an earlier NFL week. This estimates availability and cannot establish when a correction or late stat line first reached the warehouse. Production training additionally checks the raw table age and the feature build time. To certify historical warehouse availability, archive append-only schedule and stats snapshots with observed timestamps and rerun the evaluation from those snapshots.
- Retained headline presence is a conservative coverage proxy. Empty polls, duplicates dropped by the raw merge, a paused feed or a collection backfill can reduce eligible weeks. Retained headlines do not measure feed completeness or validated identity precision. Use the audit to check matches and manually review a sample before interpreting any news effect.
- Week 1, players with no recent participation, and players who move teams before recording an appearance can be absent or assigned to their previous team. Injured or inactive players can be included. Evaluation is conditional on recording a label; missing labels remain null in monitoring. A point-in-time roster or participation feed would improve candidate eligibility.

## Evaluate or train locally

Use Python 3.12 for compatibility with the deployed image and set ADC through your organization’s GCP sign-in. For local BigQuery work, use an isolated dbt target and dataset where practical. The commands below explicitly use the checked-in production target and write its models.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r ml/requirements.txt pytest httpx
OPENBLAS_NUM_THREADS=2 OMP_NUM_THREADS=2 python -m pytest -q tests/test_ml.py

python3.12 -m venv .venv-dbt
.venv-dbt/bin/pip install dbt-core==1.12.7 dbt-bigquery==1.12.3
export DBT_PROJECT=airflow/dags/dbt/fantasy_dbt
export DBT_PROFILES=airflow/include/dbt
.venv-dbt/bin/dbt deps --project-dir "$DBT_PROJECT" --profiles-dir "$DBT_PROFILES"
.venv-dbt/bin/dbt parse --project-dir "$DBT_PROJECT" --profiles-dir "$DBT_PROFILES"
gcloud auth application-default login
.venv-dbt/bin/dbt build --project-dir "$DBT_PROJECT" --profiles-dir "$DBT_PROFILES" --select '+tag:ml'
python -m ml.audit

mkdir -p artifacts
bq --location=us-central1 query --use_legacy_sql=false --format=csv --max_rows=100000 \
  'SELECT f.* FROM `ba882-team03-kalshi.mart.ml_player_week_features` f
   JOIN (SELECT season, week FROM `ba882-team03-kalshi.mart.dim_game`
         WHERE game_type = "REG" GROUP BY season, week
         HAVING COUNTIF(NOT is_played OR kickoff_ts_utc IS NULL) = 0) USING (season, week)
   ORDER BY season, week, player_id, game_id' > artifacts/features.csv
OPENBLAS_NUM_THREADS=2 OMP_NUM_THREADS=2 python -m ml.train \
  --input artifacts/features.csv --output artifacts/local
```

The Airflow integration test loads all DAGs through Airflow's `DagBag` and calls the publish task with news and stats events. Run it in an Airflow 3.3 and Cosmos environment with `airflow/requirements.txt`. Set `AIRFLOW_HOME/include/dbt/profiles.yml` and `AIRFLOW_HOME/dbt_venv/bin/dbt` as in the Astro image. You can also run `astro dev run dags list-import-errors` from `airflow/`. The live dbt build runs fixture and data tests for prior-game calculations, horizon boundaries, key and label integrity, cutoff timestamps, ranges and news coverage. With BigQuery ADC and an authorized test project, run `NFL_TEST_BQ_PROJECT=YOUR_TEST_PROJECT python -m pytest -q tests/test_prediction_bigquery.py`. Install Jinja2 in that test environment. The integration checks use only synthetic inputs and session-temporary tables.

### How to read the comparison

- The rolling mean, Ridge, Random Forest and histogram gradient boosting share the same expanding weekly splits. A training label must be available by the earliest kickoff cutoff of the evaluation week. Numerical imputation and categorical encoding are saved with each fitted estimator. The rolling baseline uses recent PPR alone.
- `all` evaluates stats-only models on the broader eligible population. `covered` compares the same algorithms with and without news on identical training and validation keys. Compare stats with news in `covered`; compare an algorithm against its own stats-only version to isolate the additional inputs.
- Each fold requires four earlier weeks and at least 100 training rows, plus 25 evaluation rows. Algorithm selection uses MAE on at least two expanding validation weeks, with RMSE as the first tiebreaker. The latest eligible dataset week is held out of selection. A dataset with fewer selection weeks can report and initialize the rolling baseline. A paired conclusion requires eligible covered validation folds and an eligible covered holdout.
- `comparison.csv` and `by_position.csv` expose MAE, RMSE, R² for samples of at least ten with nonconstant actuals, observation counts and week counts. `out_of_sample_predictions.csv` retains audit keys. `report.json` captures exclusions, training weeks, selected algorithms and promotion evidence. The artifact is refitted on all available labels after evaluation. Use later weeks to measure the deployed routing policy prospectively.
- News is selected only if its MAE improves at least 1% against the selected covered stats model, without an RMSE increase, across the selection weeks and on the holdout. The selected news model handles fully covered predictions and the selected stats model handles other predictions. The candidate must also meet the same MAE/RMSE gate on the latest week against the rolling baseline and the active model, when present and eligible for independent scoring. If a first candidate fails the gate, the rolling baseline initializes the empty deployment. An existing deployment is retained if the candidate fails or if the active model trained on labels unavailable at the holdout cutoff.

## Deploy to Cloud Run and Astronomer

For a release already deployed, use the read-only [production audit](phase2-production-audit.sql) and [validation checklist](phase2-production-validation.md#read-only-verification-and-next-actions) before any deployment or job execution.

Run these commands from the reviewed upgrade commit. They assume authorization in `ba882-team03-kalshi`, an existing Astro deployment, and configured runtime identities. Build the updated dbt models before running the warehouse bootstrap. Use a dedicated private artifact bucket in `us-central1` or grant IAM scoped to the `mlops/` prefix of the existing bucket. The model artifact contains a joblib-serialized Python pipeline. Limit artifact writes and active deployment updates to the training identity.

| Execution identity | Required access |
| --- | --- |
| Deployment operator | Enable APIs, build/publish to Artifact Registry, deploy Cloud Run, act as the runtime identities, bootstrap BigQuery and deploy Astro. |
| Training service account | BigQuery Job User on the project, read access to `raw` and `mart`, Data Editor on `mlops`, GCS Object Creator and Viewer on artifacts. |
| Serving and batch service account | BigQuery Job User, read access to `raw` and `mart` for the referenced views, read access to deployment metadata, prediction history and model artifacts. Batch also requires Data Editor on `mlops` to persist predictions. Assign separate identities for read-only API and batch writes. |
| Astro worker identity | BigQuery access already required by ingestion and dbt, read access to `mlops.due_prediction_horizons` and its underlying tables, plus `roles/run.invoker` on each Cloud Run job. |

```bash
export NFL_PROJECT=ba882-team03-kalshi
export NFL_BQ_LOCATION=us-central1
export NFL_ARTIFACT_BUCKET=YOUR_PRIVATE_ARTIFACT_BUCKET
export TRAIN_SA=YOUR_TRAIN_SERVICE_ACCOUNT_EMAIL
export BATCH_SA=YOUR_BATCH_SERVICE_ACCOUNT_EMAIL
export API_SA=YOUR_API_SERVICE_ACCOUNT_EMAIL
export ASTRO_SA=YOUR_ASTRO_WORKER_SERVICE_ACCOUNT_EMAIL
export ASTRO_DEPLOYMENT_ID=YOUR_ASTRO_DEPLOYMENT_ID

gcloud config set project "$NFL_PROJECT"
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com
gcloud artifacts repositories describe nfl-ml --location "$NFL_BQ_LOCATION" ||
  gcloud artifacts repositories create nfl-ml --repository-format=docker --location "$NFL_BQ_LOCATION"
gcloud storage buckets describe "gs://$NFL_ARTIFACT_BUCKET" ||
  gcloud storage buckets create "gs://$NFL_ARTIFACT_BUCKET" \
    --location "$NFL_BQ_LOCATION" --uniform-bucket-level-access --public-access-prevention
python -m ml.warehouse

export NFL_GIT_SHA="$(git rev-parse HEAD)"
export IMAGE="$NFL_BQ_LOCATION-docker.pkg.dev/$NFL_PROJECT/nfl-ml/pipeline:$NFL_GIT_SHA"
gcloud builds submit --config ml/cloudbuild.yaml --substitutions "_IMAGE=$IMAGE" .
export SHARED_ENV="NFL_PROJECT=$NFL_PROJECT,NFL_BQ_LOCATION=$NFL_BQ_LOCATION,NFL_ARTIFACT_BUCKET=$NFL_ARTIFACT_BUCKET"

gcloud run jobs deploy nfl-ml-train --region "$NFL_BQ_LOCATION" --image "$IMAGE" \
  --service-account "$TRAIN_SA" --command python --args=-m,ml.cloud_train \
  --set-env-vars "$SHARED_ENV,NFL_GIT_SHA=$NFL_GIT_SHA" \
  --cpu 2 --memory 4Gi --tasks 1 --parallelism 1 --task-timeout 50m --max-retries 1
gcloud run jobs deploy nfl-ml-batch --region "$NFL_BQ_LOCATION" --image "$IMAGE" \
  --service-account "$BATCH_SA" --command python --args=-m,ml.batch \
  --set-env-vars "$SHARED_ENV" --cpu 1 --memory 1Gi --tasks 1 --task-timeout 5m --max-retries 1
gcloud run deploy nfl-ml-api --region "$NFL_BQ_LOCATION" --image "$IMAGE" \
  --service-account "$API_SA" --set-env-vars "$SHARED_ENV" --no-allow-unauthenticated \
  --cpu 1 --memory 1Gi --min-instances 0 --max-instances 2
for job in nfl-ml-train nfl-ml-batch; do
  gcloud run jobs add-iam-policy-binding "$job" --region "$NFL_BQ_LOCATION" \
    --member="serviceAccount:$ASTRO_SA" --role=roles/run.invoker
done
(cd airflow && astro deploy "$ASTRO_DEPLOYMENT_ID")
```

For the first deployment, build the ML dbt models before bootstrapping BigQuery. In Astro, review the parsed DAGs and unpause `nfl_weekly_stats`, `nfl_daily_news`, `nfl_ml_training` and `nfl_ml_batch` as needed. The training DAG is queued only after a stats-triggered `nfl_dbt_build` finishes successfully. The job skips stale stats or a completed week already trained, and a BigQuery lease serializes manual and automated training. For a manual check with a current stats snapshot, run:

```bash
gcloud run jobs execute nfl-ml-train --region "$NFL_BQ_LOCATION" --wait
gcloud run jobs execute nfl-ml-batch --region "$NFL_BQ_LOCATION" --wait
export API_URL="$(gcloud run services describe nfl-ml-api --region "$NFL_BQ_LOCATION" --format='value(status.url)')"
curl --fail-with-body -H "Authorization: Bearer $(gcloud auth print-identity-token)" "$API_URL/health"
```

### Upgrade an existing deployment

1. Pause `nfl_ml_batch` and let any running old batch jobs finish. Keep weekly training on its existing stats-ready schedule.
2. As an authorized deployment operator, build the ML dbt models including `ml_game_prediction_windows` and `ml_player_week_inference`. The existing `dbt build --select '+tag:ml'` command includes both.
3. Run `python -m ml.warehouse` with deployment ADC. It adds nullable snapshot metadata to the existing table, seeds final-horizon completion from legacy rows, and recreates the due-work, history, and monitoring views. Legacy predictions retain their original scoring timestamp and use their stored cutoff as the original feature as-of time.
4. Build the image and update the API, batch job, and Astro code using the deployment commands above. The current model artifact and training feature version remain valid. For an upgrade, run the batch smoke check and the API checks below before resuming `nfl_ml_batch`. Weekly training can continue using the previous image with the upgraded schema while the rollout is underway.
5. In monitoring dashboards add a `prediction_horizon` filter. Use `1h` for final-forecast monitoring and the exact-cutoff training comparison for the benchmark.

Astro checks the due-work view every 15 minutes. It launches the batch job when an active deployment has a due game horizon. Each transaction records forecasts and the attempt together. An empty attempt remains eligible after a cooldown. For `7d` the cooldowns are 1 hour, 6 hours, then 24 hours. For `24h` they are 30 minutes, 2 hours, then 6 hours. For `1h` the cooldown is 15 minutes. An existing empty ledger row from the previous release is eligible immediately if its horizon is still open. The migration adds a nullable attempt counter to preserve older rows.

A successful attempt closes that horizon and preserves the first snapshot per player, game and horizon. Retries ignore feature snapshots from before the cooldown expired. If an earlier window was missed, the batch scores the current horizon. The transaction rechecks kickoff, stage and schedule time before inserting. Weekly training settles actuals across all stored horizons. For manual settlement, run `python -m ml.batch --settle`. A stats-only deployment can proceed independently of any decision to expand news coverage.

### API and demo smoke checks

```bash
# Supply real player and game IDs for a scheduled game within seven days.
curl --fail-with-body -X POST "$API_URL/predict" \
  -H "Authorization: Bearer $(gcloud auth print-identity-token)" \
  -H 'Content-Type: application/json' \
  --data '{"player_games":[{"player_id":"YOUR_PLAYER_ID","game_id":"YOUR_GAME_ID"}]}'

# Read prior snapshots for the same game, including after kickoff.
curl --fail-with-body -H "Authorization: Bearer $(gcloud auth print-identity-token)" \
  "$API_URL/predictions/YOUR_GAME_ID/YOUR_PLAYER_ID"

# Replay saved forecasts from games that have kicked off, with their original timestamps and model versions.
curl --fail-with-body -H "Authorization: Bearer $(gcloud auth print-identity-token)" "$API_URL/demo"
```

Live responses carry the as-of time, horizon, `preliminary` flag, model version and news coverage. The request scores on demand. Scheduled jobs own the persisted snapshots. History is read from the warehouse and needs no active model. Demo responses set `source=historical_replay` and replay the original stored values. If no stored game has kicked off, demo shows recent saved forecasts marked `stored_snapshot`. Demo returns 404 until the batch job has stored at least one forecast. Historical schedule and stats lack revision timestamps, so demo uses the retained scoring snapshots.

The default GCP project and region match Phase 1. Optional settings include `NFL_MART_DATASET` and `NFL_MLOPS_DATASET` for the Python components, `NFL_STATS_MAX_AGE_HOURS` for controlled training backfills, and `NFL_TRAIN_JOB` / `NFL_BATCH_JOB` for the Astro worker. Set `NFL_MLOPS_DATASET` on Astro if you override the registry dataset.

## Monitoring and reporting

| Relation | Use in Looker Studio |
| --- | --- |
| `mlops.prediction_outcomes` | Display predicted and actual PPR as separate series. A null actual means the row has yet to settle or has no observed label. |
| `mlops.weekly_prediction_monitoring` | Compare MAE, RMSE, prediction count, scored count, last training time and full-news coverage by week, horizon, model version and position. A null position identifies the weekly aggregate. |
| `mlops.weekly_feature_missingness` | Track missing-feature counts and rates by feature, week, horizon and deployment. |
| `mlops.training_data_freshness` | Compare latest estimated label availability and covered rows with the weekly stats schedule. Check Airflow logs and the raw table modified time to diagnose delays. |
| `mlops.model_comparison` | Filter by run and stage. Use `all/stats/rolling_mean` for the historical baseline and `covered` for the paired stats versus news comparison. Filter null position for overall comparison. |

Training uses a weekly single-task CPU job with no resident training worker. The API scales to zero, and the batch DAG launches a Cloud Run job only for a due NFL forecast horizon. Artifacts and training snapshots are stored by immutable version. Use bucket retention and lifecycle policies that preserve the active artifact and enough historical versions to reproduce course results.

The branch contains deployment configuration and local tests. Live BigQuery row counts, real model metrics and active Cloud Run or Astro deployments require team credentials and execution in the project.
