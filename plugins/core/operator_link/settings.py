from pydantic import BaseModel, Field


class OperatorLinkSettings(BaseModel):
    share_cameras: bool = Field(
        default=True, description="Tell TrueVAR PE the cameras' RTSP addresses (the phone watches them directly)")
    preview_url_template: str = Field(
        default="",
        description="RTSP URL for the phone, {ip} = camera IP — e.g. a lower-resolution sub-stream "
                    "rtsp://admin:TaekwondoVAR@{ip}:554/Streaming/Channels/102. Empty = the stream the core uses")
