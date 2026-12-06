"""Classify NFL headlines with Gemini (Vertex AI) using structured JSON output.

Labels come from the headline text only (no stats, no outcomes), so they cannot leak
future information; the feature builders still apply the publish-time window.
"""
import os
import time
from concurrent.futures import ThreadPoolExecutor

from news_ai.labels import PROMPT_VERSION, LabelBatch

PROJECT = os.environ.get("NFL_PROJECT", "ba882-team03-kalshi")
LLM_MODEL = os.environ.get("NFL_LLM_MODEL", "gemini-3.5-flash")
LLM_LOCATION = os.environ.get("NFL_LLM_LOCATION", "global")
# Thinking tokens are billed as output. Labelling short headlines needs little reasoning, so
# "minimal" or "low" cuts cost; empty = the model's default.
THINKING_LEVEL = os.environ.get("NFL_LLM_THINKING", "")
BATCH_SIZE = 25
WORKERS = 8
RETRIES = 4

SYSTEM_PROMPT = """You label NFL news headlines for a fantasy football (PPR) model.
For every numbered headline return one label object with the same idx.

event_type (main news in the headline):
- injury: new/worse injury, injury designation (questionable, doubtful, out, IR), missed or limited practice
- injury_return: cleared, activated from IR, returns to practice, expected to play after injury
- role_change: named starter, benched, depth chart move, more/less snaps, targets or carries
- transaction: trade, signing, release, waiver claim, practice squad move, contract extension
- suspension
- coaching_scheme: coach or coordinator hired/fired, play-caller change, scheme change
- performance: praise, hype, criticism, stat lines, records, "breakout", "struggles"
- off_field: legal trouble, personal matters, holdouts, community news
- noise: rankings, start/sit lists, sleepers, waiver lists, picks, odds, mock drafts, power rankings,
  game previews and recaps with no specific player news, generic team news

direction: effect on the player's fantasy points in his NEXT game.
  positive = more expected points (returns, promotions, more work), negative = fewer (injury,
  benched, suspended, traded to a worse role), neutral = unclear or no effect. Noise is neutral.

severity: how big the effect is.
  none = no real effect (always for noise); minor = questionable, limited practice, small role change;
  moderate = will likely miss a game, doubtful, out this week, clear starter/benching;
  major = injured reserve, out for multiple weeks or the season, season-long role change, trade, suspension of 2+ games.

players: every NFL player the headline is about, with his own event_type/direction/severity
(e.g. "X out, Y to start": X injury/negative, Y role_change/positive). Use the full common roster name,
not nicknames ("Hollywood Brown" -> "Marquise Brown"). Leave players empty if no player is named.
Use only the headline text. Do not guess facts that are not in it."""


def _client():
    from google import genai
    return genai.Client(vertexai=True, project=PROJECT, location=LLM_LOCATION)


def _prompt(titles):
    return "Headlines:\n" + "\n".join(f"[{i}] {t}" for i, t in enumerate(titles))


def classify_batch(titles, client=None, model=LLM_MODEL, thinking=THINKING_LEVEL):
    """Label up to BATCH_SIZE titles with one LLM call. Returns a list aligned with `titles`
    (None where the model skipped a headline)."""
    from google.genai import types

    client = client or _client()
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT, temperature=0.0,
        response_mime_type="application/json", response_schema=LabelBatch,
        thinking_config=types.ThinkingConfig(thinking_level=thinking.upper()) if thinking else None,
    )
    for attempt in range(RETRIES):
        try:
            resp = client.models.generate_content(model=model, contents=_prompt(titles), config=config)
            batch = resp.parsed if isinstance(resp.parsed, LabelBatch) else LabelBatch.model_validate_json(resp.text)
            break
        except Exception as error:  # quota errors, transient 5xx, malformed JSON
            if attempt == RETRIES - 1:
                raise
            wait = 5 * 2 ** attempt
            print(f"  LLM call failed ({type(error).__name__}: {error}); retrying in {wait}s")
            time.sleep(wait)
    out = [None] * len(titles)
    for label in batch.labels:
        if 0 <= label.idx < len(titles) and out[label.idx] is None:
            out[label.idx] = label
    return out


def to_row(headline_id, source_table, title, label, model=LLM_MODEL):
    """One BigQuery row for ai.headline_labels."""
    noise = label.event_type == "noise"
    return {
        "headline_id": headline_id,
        "source_table": source_table,
        "title": title,
        "event_type": label.event_type,
        "direction": "neutral" if noise else label.direction,
        "severity": "none" if noise else label.severity,
        "players": [p.model_dump() for p in label.players],
        "model": model,
        "prompt_version": PROMPT_VERSION,
    }


def classify(headlines, client=None, model=LLM_MODEL, batch_size=BATCH_SIZE, workers=WORKERS,
             thinking=THINKING_LEVEL):
    """headlines: list of dicts with headline_id, source_table, title.
    Yields BigQuery rows batch by batch, so callers can save progress as they go."""
    client = client or _client()
    chunks = [headlines[i:i + batch_size] for i in range(0, len(headlines), batch_size)]

    def run(chunk):
        labels = classify_batch([h["title"] for h in chunk], client, model, thinking)
        return [to_row(h["headline_id"], h["source_table"], h["title"], lab, model)
                for h, lab in zip(chunk, labels) if lab is not None]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        yield from pool.map(run, chunks)
