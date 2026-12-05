# Phase 2 production validation

**December 5, 2026.** The December 1 production rollout migrated the forecast schema, updated the Cloud Run API and jobs, and stored **451 genuine preliminary seven-day forecasts for 14 games**. The dashboard integration is patched and tested locally on `fix/phase2-production-readiness`. The follow-up authentication preflight still found no local ADC. The live audit, cloud smoke, and experiment result checks require an authorized BU Google Cloud session. Astro access is also pending. Treat the warehouse and service results below as dated rollout evidence.

## Repository and deployment status

| Component | Evidence |
| --- | --- |
| GitHub | Fetched main at `569304f` initially and fast-forwarded the validation branch to `c81d9050baf58f8962639870f72117828bfbe880` after PR #38 merged during the audit. PR #35 merged at `b729343`, #36 at `ecb8d35`, and #37 at `569304f`. Since #35, main added Gemini, the news experiment, and Streamlit. `ml/`, `airflow/` and the original MLOps tests match the rollout commit. [PR #35](https://github.com/Aa0414/nfl-fantasy-pipeline/pull/35), [PR #36](https://github.com/Aa0414/nfl-fantasy-pipeline/pull/36), [PR #37](https://github.com/Aa0414/nfl-fantasy-pipeline/pull/37). |
| Streamlit | [PR #38](https://github.com/Aa0414/nfl-fantasy-pipeline/pull/38) was a draft at first review and merged during this audit. Its branch head `8cd0942` matches the dashboard files in merged main. The follow-up feature patch builds on that merge and has five passing Streamlit regression checks. Live access and deployment still require verification. See the [integration contract](phase2-streamlit-integration.md). |
| Project | Target `ba882-team03-kalshi`, BigQuery and Cloud Run location `us-central1`, verified against the checked-in profile and December 1 resource IDs. Current Chrome personal account could not select the project and the BU account requested sign-in. Local BigQuery ADC was absent. |
| BigQuery dbt and schema | December 1 selected dbt build passed and the warehouse migration added nullable `prediction_horizon`, `as_of_timestamp`, and `kickoff_ts_utc` with unchanged preexisting payload fingerprint (0 rows before the migration). The full test result file shows 65 data tests and 2 unit tests passed. |
| Cloud Run API | December 1 revision `nfl-ml-api-00002-rqx` served 100% traffic. Authenticated `/health`, `/openapi.json`, `/predict`, `/predictions/{game_id}/{player_id}`, and `/demo` smoke returned HTTP 200. Health verified model artifact compatibility and demo returned 20 stored forecasts. Today the archived URL returned HTTP 403 to an unauthenticated `/health` request. Authenticated endpoints and the current revision still require verification. |
| Cloud Run jobs | December 1 revisions of `nfl-ml-train` and `nfl-ml-batch` were both generation 2. API and jobs used image digest `sha256:31c6c1fdd9c137576c8bf7f9048571a657ab7d4d7752e4f2a3eb9f27f772f4e1` from build `1258af64-e5e7-4972-aa2a-f5fb4d23c81b` and source `b729343092f192cb2a3f02b4b6ed6eafbe74e670`. Batch execution `nfl-ml-batch-qswp6` succeeded. The rollout kept the existing model. |
| GCS | December 1 authenticated health and live scoring both loaded the registered artifact successfully. Current object metadata, generation and runtime read access require verification. |
| Scheduler | December 1 inventory showed `nfl-news-daily` (07:00 ET daily) and `nfl-players-twice-weekly` (07:00 ET Tuesdays and Saturdays) paused. The repository's ML batch scheduler is Airflow. Current job states are unknown. |
| Astro and permissions | December 1 console handoff recorded the `nfl-fantasy` bundle at `6129b09`, ingestion and Cosmos deployed, and no ML DAGs visible. Historical configuration shows a 05:00–10:00 ET wake window as observed in December (10:00–15:00 UTC). The ML batch DAG checks every 15 minutes when the deployment is awake. That wake window can miss an entire 1h horizon, and upcoming-game tags alone cannot confirm any missed execution. Current Astro console requires sign-in. Effective inherited Cloud Run invocation and BigQuery permissions for the Astro worker still need confirmation. |

The [MLOps runbook](phase2-mlops.md) describes the implementation. A successful stats-triggered Cosmos build publishes the training asset. The Cloud Run training job uses a BigQuery lease, skips already-trained weeks, registers an immutable dataset and GCS artifacts, and applies the MAE/RMSE promotion gate. The serving service validates the registered artifact and can score eligible player-games or return saved history. The batch job checks warehouse time and writes history plus a game/horizon attempt ledger in one transaction. Empty candidate sets back off and are retried within the remaining window. The 1h benchmark uses the exact one-hour cutoff. Saved live forecasts capture the real warehouse as-of time.

## BigQuery evidence

All relations below are in project `ba882-team03-kalshi`. The rows and timestamps are the latest archived evidence available, from before or after the December 1 rollout as marked. “Unknown” requires a current query. View metadata often reports zero rows, so count view results with SQL. Schema details and types can be obtained using the metadata query below. The [dashboard contract](phase2-streamlit-integration.md) gives concrete SQL and typed output for the dashboard relations.

| Dataset and relation | Schema and grain | Archived count and freshness | Dashboard use |
| --- | --- | --- | --- |
| `mlops.active_deployments` | One row per model name. `model_name`, `model_version` STRING; `promoted_at` TIMESTAMP. | 1 row, table modified Nov 30 21:17:44 UTC; active version confirmed Dec 1. | Join registry and run for active model. |
| `mlops.model_versions` | One per version. `model_version`, `model_name`, `dataset_version`, `feature_version`, `artifact_uri` STRING; `created_at` TIMESTAMP. | 1 row, table modified Nov 30 21:17:44 UTC. | Version, registration time and dataset. |
| `mlops.training_datasets` | One per dataset version. `dataset_version`, `feature_version`, `snapshot_uri` STRING; `registered_at` TIMESTAMP; `observations`, `latest_week` INT64. | 1 row, table modified Nov 30 21:17:28 UTC. Latest dataset ID and row contents require a live lookup. | Optional lineage. |
| `mlops.training_runs` | `run_id`, `git_sha`, `dataset_version`, `status`, `artifact_uri`, `decision`, `reason` STRING; `started_at`, `finished_at` TIMESTAMP; `latest_week` INT64; `report` JSON. | 1 row in Dec 1 smoke; table modified Nov 30 21:17:44 UTC at preflight. Latest run contents require a live lookup. | Join by active version, which also serves as run ID. |
| `mlops.model_comparison` | A row per run, stage, cohort, algorithm, feature group and optional position. `observations`, `weeks` INT64; `mae`, `rmse`, `r2` FLOAT64. | View, output count unknown; freshness comes from training runs. | Overall historical benchmark with `position IS NULL`. |
| `mlops.player_week_predictions` | Saved snapshot table. Player and game keys, season/week, position, version, coverage and feature group; timestamps, horizon, PPR and ARRAY<STRING> `missing_features`. | 0 before rollout; 451 inserted on Dec 1, observed via history at 21:29:03.571936 UTC. | Prefer history and outcomes views. |
| `mlops.prediction_history` | Normalized saved player/game/horizon snapshot, with legacy null horizons mapped to `1h`. `predicted_ppr`, `actual_ppr`, `prediction_error` FLOAT64; `prediction_timestamp`, `prediction_cutoff`, `as_of_timestamp`, `kickoff_ts_utc` TIMESTAMP. | 451 `7d`, zero `24h`, zero `1h` at Dec 1 smoke. 14 games, 1 model version, 0 duplicates and 0 invalid timestamps. | Raw historic snapshots; suitable for API/assistant or forecast-only table. |
| `mlops.prediction_outcomes` | History plus dynamically resolved actual PPR and signed error, joined to observed outcomes by player/game when labels are available. | Current count of scored snapshots now that games have passed is unknown. | Use for saved forecasts with actuals. |
| `mlops.prediction_batch_runs` | `game_id`, `prediction_horizon` STRING; `as_of_timestamp`, `completed_at` TIMESTAMP; `prediction_count`, `attempt_count` INT64. | 14 game/horizon rows, 451 forecasts, 0 empty attempts, recorded Dec 1 21:29:06 UTC. | Operations only. |
| `mart.ml_observed_player_games` | Player/game key, season/week, team/position, `kickoff_ts_utc`, `label_available_at`, `fantasy_points_ppr` and stat totals. | View, count and current label watermark unknown. Nov 30 view metadata is not a label watermark. | Use outcomes view for forecasts. |
| `mart.ml_player_week_features` | Historical feature rows with labels and point-in-time provenance. | 3,352 rows in pre-rollout metadata, table modified Nov 30 21:14:29 UTC. Rebuilt Dec 1; post-build count unknown. | Use freshness and comparison views. |
| `mlops.training_data_freshness` | One aggregate with `latest_estimated_label_availability`, `labeled_player_games`, `full_coverage_rows`. | Current watermark and counts unknown. | Coverage card and feature watermark. |
| `mart.ml_game_prediction_windows` / `mlops.due_prediction_horizons` | Current game/window by real BigQuery time, due view also tracks retry timing and successful ledgers. | Dec 1 post-batch due count was 0 across all horizons. Current eligibility is unknown. | Operations only. |

Missing 24h and 1h snapshots in the Dec 1 evidence are consistent with the observed seven-day batch and the lack of subsequent execution evidence. A game only enters those windows later. Today, establish which games entered each window, whether they had eligible player rows while the window was open, and whether a job attempted that game/horizon before declaring a pipeline failure. A current empty due view cannot diagnose a past missed window on its own.

The archived example `2026_13_KC_LA` kicked off December 3 at 8:15 p.m. ET. Its 1h window ran from 7:15–8:15 p.m. ET, outside the archived Astro wake hours. Its 24h window overlapped the December 3 morning wake hours. This supports a schedule-coverage risk for 1h and leaves the reason for any missing 24h run open. Check the active bundle first, then correlate Cloud Run executions, real candidate availability, and the batch ledger. If a job ran for a due window, its logs distinguish no candidates, inference errors and a failed commit. Current production evidence is required before attributing a missing snapshot to a particular failure.

### Model performance

December 1 verified the active `weekly-ppr` version `c7c5724f7dd60171d84754c5f230e8abb1837b34c1101c420edcee9e7f39b25d`, feature version `ppr-pregame-v1`. All 451 snapshots and the API smoke used that version via the stats route. Training registry table modification on Nov 30 is evidence of registry freshness. Query run timestamps and the dataset ID to establish the actual training date and dataset version.

The local `artifacts/first-live/report.json` is an evaluation on a real-data export. It records a stats-only rolling-mean artifact, 3,037 observations for fitting, and a 280-player-game week 11 holdout. It has no version hash linking it to the production registry, so treat these as offline results until an authorized lookup confirms the deployed report.

| Offline holdout | MAE (PPR) | RMSE (PPR) | R² | Improvement |
| --- | ---: | ---: | ---: | ---: |
| Rolling-mean model | 4.6156 | 6.5174 | 0.2562 | 0.00% vs rolling baseline |
| Rolling baseline | 4.6156 | 6.5174 | 0.2562 | — |

The local report records the documented empty-deployment initialization rule. A candidate must reduce MAE by at least 1% without increasing RMSE against the appropriate comparators. If the initial candidate fails the gate, the rolling baseline can initialize an empty deployment. Existing active models have the independent holdout and incumbent safeguards in `ml/train.py`.

### News experiment

PR #37 uses paired expanding-week validation and bootstraps paired per-player absolute-error differences. It has separate selection and holdout stages. The experiment treats publication as availability, while serving requires retained observed ingestion as of cutoff. Per the team brief, news lowered MAE across the three tested models, Random Forest improved 1.3% overall with a 95% MAE difference interval of −0.10 to −0.02 PPR, and holdout MAE improved 3.4%. The reported 0.4% selection improvement versus the rolling baseline is below the 1% gate. These are team-reported values pending requery of the experiment tables. The experiment gate also checks RMSE and compares the best covered news and stats models across both stages. No promotion is justified from the reported evidence. Use the [experiment SQL](phase2-streamlit-integration.md#news-experiment) to verify raw MAEs, intervals and comparisons.

## Test results

| Command and environment | Pass / fail / skip | Findings |
| --- | ---: | --- |
| `python -m pytest -q -rs` in Python 3.12 ML environment | 24 / 0 / 5 | Includes FastAPI tests, live cutoff checks, all horizons, point-in-time guards, historical replay, and empty-window behavior. Cosmos was run separately. Four BigQuery tests require an explicit fixture project. |
| `NFL_TEST_BQ_PROJECT=ba882-team03-kalshi python -m pytest -q --tb=short tests/test_prediction_bigquery.py` | 0 / 4 / 0 | Each test stopped during client construction with `DefaultCredentialsError`; no BigQuery statement ran. These tests only use synthetic read-only queries or session-temporary fixtures. |
| `python -m airflow db migrate`, then `python -m pytest -q -rs --tb=short tests/test_airflow_dags.py` in isolated Airflow 3.3.0 / Cosmos 1.16.0 | 1 / 0 / 0 on retest | The archived virtual environment was incomplete. In the rebuilt environment the first run could not resolve dbt Hub. Retested with network access and a fresh local Airflow metadata database. The DAG import and stats-only asset publication checks passed. |
| `python -m pytest -q tests/test_dashboard_ml.py` with dashboard requirements | 5 / 0 / 0 | Verified active-run backtest selection, forecast version/horizon/actual rendering independently of the model registry, empty states, preview behavior, and paired experiment metrics by stage. |
| Local dashboard SQL lineage fixtures and BigQuery-dialect parse | 3 lineage scenarios passed | An in-memory fixture verified baseline initialization, promoted-run metrics and dataset mismatch handling with a later retained run present. The parser accepted all 19 dashboard and audit statements checked. Live BigQuery execution is pending. |
| `dbt parse --project-dir "$DBT_PROJECT" --no-partial-parse` and `dbt ls --project-dir "$DBT_PROJECT" --resource-type test unit_test --output name` | Parse/list succeeded | dbt Core 1.12.7 and BigQuery adapter 1.12.3 discovered 18 models, 65 data tests and 2 unit tests. Neither command executes the tests. |
| `dbt debug --connection --project-dir "$DBT_PROJECT" --profiles-dir airflow/include/dbt` | Connection check failed | The configured project, region and schema matched the rollout. The adapter reported a connection cleanup error. The BigQuery client directly confirmed ADC was absent. |
| `dbt test --project-dir "$DBT_PROJECT" --profiles-dir airflow/include/dbt`, Dec 1 archived results | 67 / 0 / 0 | Passed horizon accepted-values, `assert_ml_live_point_in_time`, `assert_ml_point_in_time`, `game_prediction_horizons_use_exact_time_boundaries`, and `player_features_use_only_eligible_prior_games`, plus the other data tests. Current shared dbt tests are blocked by ADC. |

The Dec 1 batch and API smoke are separate production evidence. The source tests for retry/atomicity and legacy migration are among the four BigQuery checks blocked today. The historical migration and batch happened, and the production concurrency and retries were not induced in this audit.

## Read-only verification and next actions

Use an authorized BU session with existing IAM. Browser sign-in enables the BigQuery console. For Python and dbt from a local terminal, use the [Google Cloud CLI](https://docs.cloud.google.com/sdk/docs/install) and run `gcloud auth application-default login` with the BU account. Cloud Shell already has ADC when signed in. The read-only Cloud Run commands use the CLI's signed-in account, which is configured separately from local ADC. Run `gcloud auth login` only if the CLI has no usable signed-in account. Confirm the project below before querying. [Google ADC setup](https://docs.cloud.google.com/docs/authentication/set-up-adc-local-dev-environment)

```bash
PROJECT=ba882-team03-kalshi
REGION=us-central1
gcloud projects describe "$PROJECT" --format='value(projectId,lifecycleState)'
bq --project_id="$PROJECT" --location="$REGION" ls
gcloud run services list --project "$PROJECT" --region "$REGION"
gcloud run jobs list --project "$PROJECT" --region "$REGION"
gcloud scheduler jobs list --project "$PROJECT" --location "$REGION"
for job in nfl-ml-train nfl-ml-batch; do
  gcloud run jobs executions list --job "$job" --project "$PROJECT" --region "$REGION" --limit 10
done
API_URL="$(gcloud run services describe nfl-ml-api --project "$PROJECT" --region "$REGION" --format='value(status.url)')"
set +x
for path in health demo; do
  printf 'header = "Authorization: Bearer %s"\n' "$(gcloud auth print-identity-token)" |
    curl --config - --fail-with-body "$API_URL/$path"
done
```

Inspect service traffic and the deployed digest in Cloud Run. For a genuine current player/game pair from `mart.ml_player_week_inference`, `POST /predict` with body `{"player_games":[{"player_id":"<player_id>","game_id":"<game_id>"}]}` and check the returned horizon, cutoff, and version. `GET /predictions/<game_id>/<player_id>` for a saved game should return history after kickoff. The API predicts without persisting. Use the artifact URI from the active registry join with `gcloud storage objects describe "$ARTIFACT_URI"` and reconcile with the authenticated health result.

For fresh schemas and warehouse data, run the queries in [phase2-production-audit.sql](phase2-production-audit.sql) in BigQuery Studio one at a time, dry-run cost first, or use `bq show --format=prettyjson "$PROJECT:mlops.prediction_history"` and matching table paths. Production-view data tests can run with ADC. In the checked-in profile, run the three selected horizon/data tests using:

```bash
DBT_PROJECT=airflow/dags/dbt/fantasy_dbt
export DBT_PROFILES_DIR=airflow/include/dbt
dbt test --project-dir "$DBT_PROJECT" --select \
  assert_ml_point_in_time assert_ml_live_point_in_time \
  accepted_values_ml_player_week_inference_prediction_horizon__7d__24h__1h
```

For dbt unit fixtures, add a dev target to a separate profile using the same project and location with an authorized isolated dataset. The schema macro routes all dev models to that dataset. Check the manifest to confirm the target relations are isolated. Run `dbt run --target dev --select '+ml_player_game_candidates' '+ml_game_prediction_windows' --empty` and then `dbt test --target dev --select 'test_type:unit'`, with the same project and separate profiles directory passed to both. The source data references the team's raw dataset. Run the fixture pytest suite with `NFL_TEST_BQ_PROJECT` set to an authorized project after ADC setup.

### Approval-gated production operations

1. Inspect [Astro](https://cloud.astronomer.io/cmfsg3ptr1s2o01qfgzu68zg2/deployments/cmv1bncof43rc01pl7d09378a). Compare the deployed bundle, import errors, pause states, recent runs, and wake schedule. With Astro CLI, use `astro deployment inspect cmv1bncof43rc01pl7d09378a --output json`. Check the effective `run.jobs.run` access on both Cloud Run jobs for `nfl-481@ba882-team03-kalshi.iam.gserviceaccount.com`, BigQuery Job User, and read access to the due view and its underlying datasets. Use an IAM administrator's Policy Troubleshooter for inherited access. If coverage gaps remain, bring the actual kickoff pattern and wake-hours cost to the team.
2. If the existing Astro bundle is behind and IAM is confirmed, use the following commands after approval. Run from the reviewed release checkout. This deploys the existing Astro project and may restart workers. In Airflow, verify import health and review pause states. Unpause `nfl_dbt_build`, `nfl_ml_training`, `nfl_weekly_stats`, then `nfl_ml_batch` if needed. Trigger weekly stats once only if the team approves a full chain smoke. Follow assets to dbt and training and match the Cloud Run execution to logs and the warehouse. Observe natural due windows for all three horizons.

   ```bash
   export ASTRO_DEPLOYMENT_ID=cmv1bncof43rc01pl7d09378a
   docker info >/dev/null
   (cd airflow && astro deploy "$ASTRO_DEPLOYMENT_ID" --dag-bundle-name nfl-fantasy \
      --parse --wait --wait-time 15m --description "NFL ML rollout $(git rev-parse HEAD)")
   # Optional scheduled smoke outside the regular wake window, after approval:
   astro deployment wake-up "$ASTRO_DEPLOYMENT_ID" --for 2h
   ```

3. Check schema and API revisions before requesting further rollout. The Dec 1 release already applied `python -m ml.warehouse` and updated the ML service and jobs. If the live schema or digest has drifted, produce a scoped diff and request approval for the additive migration or an image update on the existing resources. For a natural due window, if Astro remains offline and the team approves a one-off run, use `gcloud run jobs execute nfl-ml-batch --project "$PROJECT" --region "$REGION" --wait` to write eligible snapshots and ledger entries. Avoid manual retraining as a rollout prerequisite. The production model promotion threshold remains 1%.
4. Coordinate follow-up dashboard changes with PR #38's owner. Once those changes are reviewed and deployment is approved, follow the existing Cloud Run README with an authorized dashboard service account and an agreed viewer access policy. Smoke the active metrics, all saved forecast horizons available, actuals, backtest artifact, experiment pane, classification and Gemini from the deployed URL.

**Rollback.** Capture the live revision, job image/args, Astro bundle, and runtime identities before any change. For the December 1 ML API rollout, the recorded prior revision was `nfl-ml-api-00001-frh`; with approval it can be restored via `gcloud run services update-traffic nfl-ml-api --project "$PROJECT" --region "$REGION" --to-revisions nfl-ml-api-00001-frh=100`. The recorded prior job image was `$REGION-docker.pkg.dev/$PROJECT/nfl-ml/pipeline:c4c3c89fe88f009b6dd350ddafd853cde31d0acb`. Use `gcloud run jobs update <job> --project "$PROJECT" --region "$REGION" --image "$OLD_IMAGE"` and restore the training job's matching `NFL_GIT_SHA` with `--update-env-vars`. Before reverting Astro, pause the new DAGs and use its deployment history or redeploy the prior recorded bundle commit with the same deployment configuration. Retain the additive columns, immutable artifacts and saved history.

## Final presentation readiness

Show the dated December 1 rollout evidence, including the API revision and smoke, 451 saved production seven-day forecasts, 14 games, the stats route, and the model version. The local real-data backtest is suitable for a separately labeled offline evaluation. Display the experiment only under its own heading and label the quoted values as team-reported until Allen's tables are checked. Keep current production MAE/RMSE/R², 24h/1h coverage, scored snapshots, current Astro automation and the deployed Streamlit demo marked pending live sign-off.

## Team handoff

> Allen and Kang Ni, the December 1 rollout records confirm the BigQuery migration, all 67 dbt checks, the Cloud Run rollout, and 451 genuine preliminary seven-day forecasts across 14 games. PR #38 is on main. The ML page should use the active registry and its training run for model metrics, `mlops.model_comparison` for backtests, and `mlops.prediction_outcomes` for saved predictions and actuals. The integration document has the query changes and empty states.
>
> Allen, please confirm the published experiment schemas and exact selection/holdout values. We'll display those under News Experiment. Kang Ni, the branch now uses the active model's run for metrics and shows the model version on each forecast. Please dry-run the queries with the dashboard service account. We still need authorized live checks for current 24h/1h coverage, the active artifact, and the Astro bundle and schedule. The December 1 evidence is suitable for a dated rollout demo while those checks are open.
