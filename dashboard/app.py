"""Run from the repository root with `python -m streamlit run dashboard/app.py`."""

import logging
import sys
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dashboard import data, pages


st.set_page_config(page_title="NFL News & Fantasy", page_icon="🏈", layout="wide")

with st.sidebar:
    st.markdown("### NFL News & Fantasy")
    st.caption("BA882 · Team 03")

navigation = st.navigation([
    st.Page(pages.pipeline, title="Pipeline Overview", icon=":material/bar_chart:", default=True),
    st.Page(pages.machine_learning, title="ML Performance", icon=":material/insights:", url_path="ml"),
    st.Page(pages.classification, title="Headline Classification", icon=":material/label:", url_path="headlines"),
    st.Page(pages.assistant, title="AI Assistant", icon=":material/chat:", url_path="assistant"),
])

if navigation.url_path == "assistant":
    if data.ASSISTANT_DEMO:
        st.warning("Preview mode · sample players and example replies. Gemini is off.")
elif navigation.url_path == "headlines":
    if data.CLASSIFICATION_DEMO:
        st.warning("Preview mode · example headlines and labels.")
elif data.DEMO:
    st.warning("Preview mode · illustrative data. This page does not query BigQuery.")

try:
    navigation.run()
except Exception:
    logging.getLogger(__name__).exception("Dashboard page failed")
    st.error("This page could not load its data. Try refreshing, or ask the team to check the service logs.")
