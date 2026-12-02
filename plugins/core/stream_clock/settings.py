from pydantic import BaseModel, Field


class StreamClockSettings(BaseModel):
    """Where in this court's YouTube video we are — see plugin.py."""

    enabled: bool = Field(True, description="Mark performances with their YouTube video position.")
    api_url: str = Field(
        "https://truevar.eu/api/youtube",
        description="Base URL of the API's YouTube routes (…/stream-position, …/stream-sync).",
    )
    internal_secret: str = Field(
        "",
        description="X-Internal-Secret for the API. Empty = the one the Cloud Function calls use.",
    )
    sync_interval_minutes: int = Field(
        12, ge=5, le=30,
        description="How often the court reports how much video OBS has sent (also sent on every stream start / stop / reconnect).",
    )
    obs_poll_seconds: float = Field(
        2.0, ge=0.5, le=10.0,
        description="How often OBS is asked locally how much video it has sent (no network, no YouTube quota).",
    )
