# Streamlit team handoff

Checked December 5, 2026. The dashboard now displays the headline labels already in BigQuery and includes the team's Gemini assistant. The classification code or job that produces the labels still needs to be added to the shared repository.

| Page | What works | What remains |
| --- | --- | --- |
| Pipeline Overview | Date and source filters, headline volume, player matches, ingestion time, and weekly PPR versus a recent baseline work in preview. | Check the same views against production BigQuery using the Cloud Run service account. |
| ML Performance | The preview has an active-model summary, backtest plots, and saved forecasts by horizon. | Validate production ML data and obtain the final Google News experiment results for the presentation. Keep those results separate from the production model's metrics. |
| Headline Classification | Verified with live `mart.fact_headline` and `ai.headline_labels` data. The page displays category and direction, includes unclassified articles in coverage, and links to sources. | Add the classification job or script, document how labels are refreshed, and confirm the output contract. |
| AI Assistant | Verified a real Gemini answer from BigQuery game stats and headlines with a clickable citation. Saved ML forecasts can be turned off. | Run one question with the Cloud Run identity before the class demo. |

## Before submission

1. Deploy the dashboard as its own Cloud Run service with BigQuery, GCS, and Vertex AI access scoped to what the app reads or calls.
2. Verify all four pages from the deployed URL. Start with BU-only access if available. If project policy prevents configuring it in time, use the approved public-link fallback and verify from a signed-out browser.
3. Share the deployed URL and repository link. Record the classification job's scheduling and dependencies in the pipeline appendix once confirmed.

See the [dashboard README](README.md) to run the app locally or deploy it.
