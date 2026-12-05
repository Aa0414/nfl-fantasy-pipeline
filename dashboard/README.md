# NFL News & Fantasy dashboard

The Streamlit app reads the Team 03 warehouse. The four pages cover headline and fantasy performance, historical model evaluation and saved forecasts, headline classification, and a player question assistant.

See [Team handoff](STATUS.md) for current progress and remaining work.

## Run locally

Use Python 3.12 to match the deployment image. Run these commands from the repository root after activating a virtual environment:

```bash
python -m pip install -r dashboard/requirements.txt
gcloud auth application-default login
python -m streamlit run dashboard/app.py
```

The default app reads project `ba882-team03-kalshi` in `us-central1`. For a UI preview without credentials, set `NFL_DASHBOARD_DEMO=1` before starting Streamlit. Preview data and assistant responses are illustrative and clearly marked. Leave that variable unset for a live deployment.

To try the real Gemini assistant while the reporting pages use sample data, set
`NFL_DASHBOARD_DEMO=1`, `NFL_ASSISTANT_LIVE=1`, and `NFL_ASSISTANT_USE_FORECASTS=0` before starting Streamlit.
The assistant uses BigQuery for recent games and headlines and Vertex AI for answers. Disabling forecasts skips the
MLOps forecast query. When enabled, an unavailable forecast view still allows the assistant to use the other sources.

Set `NFL_CLASSIFICATION_LIVE=1` to use the real classification table in the same mixed preview. This page displays
labels already generated in BigQuery. It joins `mart.fact_headline.headline_key` to
`ai.headline_labels.headline_id` and keeps unmatched headlines in the coverage denominator.

## Verify the live app

| Page | Data | Quick check |
| --- | --- | --- |
| Pipeline Overview | `mart.fact_headline`, `bridge_headline_player`, `dim_player`, `fact_player_week` | Change collection dates and source, then switch season/week and position. |
| ML Performance | `mlops.training_runs`, deployment registry, `model_comparison`, `prediction_outcomes`, GCS training report | Compare holdout errors, then filter saved forecasts by horizon. Actual scores stay blank until available. |
| Headline Classification | `mart.fact_headline` joined to `ai.headline_labels` | Try a category and the Unclassified filter. Review actual coverage before interpreting the mix of events. |
| AI Assistant | Linked headlines and optional labels, `staging.stg_player_week`, `mlops.prediction_history`, Vertex AI | Ask a question for one player with a forecast and one without one. Open a source link. |

## Deploy to Cloud Run

Use a dedicated runtime service account. Give it BigQuery Job User in the project and Data Viewer on the queried datasets (`mart`, `mlops`, `staging`, and `ai`, including any underlying tables required by views), Vertex AI User for Gemini, and read access to the GCS training reports. Build from the repository root. The example uses the existing `nfl-ml` Artifact Registry repository and a separate image and Cloud Run service.

```bash
PROJECT=ba882-team03-kalshi
REGION=us-central1
SERVICE=nfl-streamlit
STREAMLIT_SA="YOUR_DASHBOARD_SERVICE_ACCOUNT"
IMAGE="$REGION-docker.pkg.dev/$PROJECT/nfl-ml/dashboard:$(date -u +%Y%m%d-%H%M%S)"

gcloud builds submit --project "$PROJECT" --config dashboard/cloudbuild.yaml \
  --substitutions "_IMAGE=$IMAGE" .

gcloud run deploy "$SERVICE" --project "$PROJECT" --region "$REGION" \
  --image "$IMAGE" --service-account "$STREAMLIT_SA" \
  --no-allow-unauthenticated --port 8080 --memory 1Gi \
  --min-instances 0 --max-instances 1 --timeout 900
```

Cloud Run supplies credentials to the container through the configured service identity. Override `NFL_PROJECT`, `NFL_BQ_LOCATION`, `NFL_ARTIFACT_BUCKET`, `NFL_LABELS_TABLE`, or `NFL_LLM_MODEL` only when the environment differs from the checked-in defaults. `NFL_ASSISTANT_REQUESTS_PER_HOUR` defaults to 60 calls per application instance and resets when the instance restarts.

### Set the viewer access

- **BU accounts.** Enable [Identity-Aware Proxy on the Cloud Run service](https://docs.cloud.google.com/run/docs/securing/identity-aware-proxy-cloud-run). In the IAP policy, grant the `IAP-secured Web App User` role to the BU Workspace domain if allowed. The OAuth client and IAM configuration depend on whether the project is in the BU organization. Verify access from an authorized BU account and verify that another account is denied.
- **Anyone with the link.** If BU-only access cannot be configured in time and project policy permits public hosting, choose [Allow public access](https://docs.cloud.google.com/run/docs/authenticating/public) for this Streamlit service. Test the resulting URL in a signed-out browser and exercise all four pages. The service account continues to handle the app's backend requests.

Use the Cloud Run URL for the submission.
