"""Streamlit page for the AI fantasy assistant.

Run on its own:      streamlit run assistant/app.py
In the team dashboard: copy this file into the dashboard's pages/ folder.
"""
import datetime as dt
import sys
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # repo root, so `assistant` imports

from assistant.ask import answer, list_players

st.set_page_config(page_title="AI Fantasy Assistant", page_icon="🏈")
st.title("🏈 AI Fantasy Assistant")
st.caption("Answers come from our model's forecast, the player's recent games and the last 7 days "
           "of headlines in BigQuery. It's an estimate, not a guarantee.")


@st.cache_data(ttl=3600)
def players():
    return list_players()


rows = players()
labels = {f"{r['full_name']} ({r['position']}, {r['team']})": r["player_id"] for r in rows}
choice = st.selectbox("Player", list(labels), index=None, placeholder="Type a name...")

question = st.text_input("Your question", "Should I start him this week?")

with st.expander("Replay a past date (for demos)"):
    use_past = st.checkbox("Answer as of a past date instead of now")
    day = st.date_input("Date (ET)", dt.date.today(), disabled=not use_past)
    hour = st.slider("Hour (ET)", 0, 23, 12, disabled=not use_past)

if st.button("Ask", type="primary", disabled=not choice):
    as_of = None
    if use_past:
        et = dt.timezone(dt.timedelta(hours=-5))
        as_of = dt.datetime.combine(day, dt.time(hour), et).astimezone(dt.timezone.utc)
    with st.spinner("Pulling data and asking the model..."):
        try:
            result = answer(labels[choice], question, as_of)
        except Exception as e:  # show a readable error during the demo instead of a stack trace
            st.error(f"Something went wrong: {e}")
            st.stop()

    st.markdown(result["answer"])

    fc = result["context"]["forecast"]
    if fc:
        st.metric("Model forecast (PPR)", f"{fc['predicted_ppr']:.1f}",
                  help=f"{fc['prediction_horizon']} forecast, week {fc['week']}")

    if result["headlines_cited"]:
        st.subheader("Sources")
        for h in result["headlines_cited"]:
            st.markdown(f"- [{h['title']}]({h['link']}) · {h['source']} · {h['published_at_utc']:%b %d}")

    with st.expander("Data the AI was given"):
        st.code(result["prompt"], language=None)
