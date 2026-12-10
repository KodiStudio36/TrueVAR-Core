from pydantic import BaseModel, Field


class ScoreboardListenerSettings(BaseModel):
    bind_host: str = Field(default="0.0.0.0", description="UDP bind address")
    bind_port: int = Field(default=9998, description="UDP port the scoreboard sends to (TkStrike Gen2/Gen3, FOP)")
    bonus_window_s: float = Field(
        default=20.0, ge=1, le=120,
        description="A score-only rise this soon after a kick is that kick's turning bonus")
    settle_ms: int = Field(
        default=80, ge=20, le=500,
        description="Packets closer together than this are read as one scoreboard update")
    start_fight_on_sensor_test: bool = Field(
        default=False,
        description="Old Gen3 behaviour: the sensor test (hwt) before round 1 counts as the fight start")
