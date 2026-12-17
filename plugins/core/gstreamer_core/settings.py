from pydantic import BaseModel, Field
from typing import List


def camera_rtsp_url(ip: str) -> str:
    """RTSP URL of a camera entry: a full URL (e.g. a test stream
    "rtsp://127.0.0.1:8554/cam1") is used as-is, a bare IP gets the
    TrueVAR camera credentials."""
    return ip if ip.startswith("rtsp://") else f"rtsp://admin:TaekwondoVAR@{ip}:554"

class CameraSettings(BaseModel):
    is_scoreboard: bool = Field(default=True, description="Enable the USB Scoreboard camera")
    scoreboard_device: int = Field(default=0, description="Video device index (/dev/videoX)")
    debug: bool = Field(default=False, description="Use videotestsrc instead of real cameras")
    network_ip: str = Field(default="192.168.177.1/24", description="IP Network")
    camera_ips: List[str] = Field(
        default=["192.168.177.11", "192.168.177.12", "192.168.177.13"], 
        description="List of specific IP addresses for the cameras"
    )
    enable_external_screen: bool = Field(default=False, description="Enable xvimagesink branch")
    shm_base_dir: str = Field(default="/tmp", description="Directory for shared memory sockets")