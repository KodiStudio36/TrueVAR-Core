from pydantic import BaseModel, Field


class AVCalibrationSettings(BaseModel):
    enabled: bool = Field(default=True, description="Accept calibration requests from TrueVAR PE for this court")
    reapply_on_start: bool = Field(
        default=True,
        description="Set the calibrated audio offset on OBS's audio inputs every time OBS starts")
    max_delay_s: float = Field(
        default=4.0, ge=1, le=10,
        description="Longest picture delay expected: the recording runs this long after the phone's pattern")
    played_timeout_s: float = Field(default=60.0, ge=10, le=300,
                                    description="Give up when the phone hasn't finished the pattern by then")
