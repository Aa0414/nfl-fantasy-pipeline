import logging
from datetime import datetime, timezone
from typing import Annotated, Literal, Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, computed_field, model_validator

from ml.batch import artifact, predictions, upcoming
from ml.config import FEATURE_VERSION
from ml.warehouse import active_deployment, client, ops, query

LOGGER = logging.getLogger(__name__)
app = FastAPI(title="NFL Fantasy PPR Predictions", version="1.1")
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


class PlayerGame(BaseModel):
    model_config = ConfigDict(extra="forbid")
    player_id: Identifier
    game_id: Identifier


class PredictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    player_games: list[PlayerGame] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def unique_keys(self):
        keys = {(item.player_id, item.game_id) for item in self.player_games}
        if len(keys) != len(self.player_games):
            raise ValueError("Each player-game may appear once")
        return self


class GamePrediction(PlayerGame):
    model_config = ConfigDict(extra="ignore")
    season: int
    week: int
    predicted_ppr: float
    prediction_cutoff: datetime
    prediction_timestamp: datetime
    as_of_timestamp: datetime
    kickoff_ts_utc: datetime
    prediction_horizon: Literal["7d", "24h", "1h"]
    source: Literal["live", "stored_snapshot", "historical_replay"] = "live"
    model_version: str
    feature_group: Literal["stats", "news"]
    news_coverage: Literal["full", "partial", "none"]
    position: Optional[str]

    @computed_field
    @property
    def preliminary(self) -> bool:
        return self.prediction_horizon != "1h"


@app.get("/health")
def health():
    try:
        deployment = active_deployment(client())
        if deployment is None:
            raise HTTPException(503, "No active model")
        if artifact(deployment.artifact_uri)["feature_version"] != FEATURE_VERSION:
            raise RuntimeError("Active artifact is incompatible with the serving feature version")
    except HTTPException:
        raise
    except Exception as error:
        LOGGER.exception("Active model unavailable")
        raise HTTPException(503, "Active model unavailable") from error
    return {"status": "ok", "model_version": deployment.model_version}


@app.post("/predict", response_model=list[GamePrediction])
def predict(request: PredictRequest):
    requested = [item.model_dump() for item in request.player_games]
    try:
        bq = client()
        deployment = active_deployment(bq)
        if deployment is None:
            raise HTTPException(503, "No active model")
        frame = upcoming(bq, requested)
        if frame.empty or len(frame) != len(requested):
            available = set(zip(frame.player_id, frame.game_id)) if not frame.empty else set()
            raise HTTPException(404, {
                "message": "Player-game is unavailable in the seven-day pregame window",
                "player_games": [
                    item for item in requested if (item["player_id"], item["game_id"]) not in available
                ],
            })
        output = predictions(frame, deployment)
        if frame.kickoff_ts_utc.min() <= datetime.now(timezone.utc):
            raise HTTPException(409, "A requested game reached kickoff during prediction")
        by_key = {(item["player_id"], item["game_id"]): item for item in output}
        return [by_key[item.player_id, item.game_id] for item in request.player_games]
    except HTTPException:
        raise
    except Exception as error:
        LOGGER.exception("Prediction dependencies unavailable")
        raise HTTPException(503, "Prediction dependencies unavailable") from error


def saved_predictions(player_id=None, game_id=None, *, past_only=False):
    try:
        bq = client()
        where = "where player_id = @player_id and game_id = @game_id"
        params = {"player_id": player_id, "game_id": game_id}
        if player_id is None:
            where = "where kickoff_ts_utc <= current_timestamp()" if past_only else ""
            params = {}
        return [dict(row) for row in query(bq, f"""
            select * except (actual_ppr, prediction_error, missing_features)
            from {ops('prediction_history')}
            {where}
            order by prediction_timestamp desc, game_id, player_id
            limit {3 if player_id is not None else 20}
        """, **params)]
    except Exception as error:
        LOGGER.exception("Prediction history unavailable")
        raise HTTPException(503, "Prediction history unavailable") from error


@app.get("/predictions/{game_id}/{player_id}", response_model=list[GamePrediction])
def history(game_id: Identifier, player_id: Identifier):
    rows = saved_predictions(player_id, game_id)
    if not rows:
        raise HTTPException(404, "No stored predictions for this player-game")
    return [{**row, "source": "stored_snapshot"} for row in rows]


@app.get("/demo", response_model=list[GamePrediction])
def demo():
    """Replay original forecasts, preferring games that have started without scoring with today's model or data."""
    rows = saved_predictions(past_only=True)
    if rows:
        return [{**row, "source": "historical_replay"} for row in rows]
    rows = saved_predictions()
    if not rows:
        raise HTTPException(404, "No stored prediction snapshots are available for demo yet")
    return [{**row, "source": "stored_snapshot"} for row in rows]
