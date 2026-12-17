from typing import Literal

from pydantic import BaseModel, Field


class HighlightsSettings(BaseModel):
    enabled: bool = Field(
        default=True,
        description="Cut the best moments from the stream and play them in the breaks and after the fight")

    # --- playback ---
    slow_motion: bool = Field(default=True, description="Play the highlights in slow motion")
    slow_motion_quality: Literal["smooth", "fast"] = Field(
        default="fast",
        description="smooth: motion-interpolated frames (≈40 s CPU per clip, in the background); "
                    "fast: blended frames (a second per clip)")
    slow_factor: float = Field(default=0.4, ge=0.2, le=0.8, description="Slow-motion speed (0.4 = 40 %)")
    return_before_break_end_s: float = Field(
        default=2.0, ge=0, le=15,
        description="Seconds before the break ends to play the stinger back to the fight")
    fill_break: bool = Field(
        default=True,
        description="Fill the whole break: fillers as long as they fit, then the round's best clip once more")
    gap_after_stats_s: float = Field(
        default=1.0, ge=0, le=5, description="Pause after the round / fight stats hide, before the replay")
    min_clip_time_s: float = Field(
        default=3.0, ge=1, le=10,
        description="Do not start the highlights when less time than this is left in the break")
    break_length_s: float = Field(
        default=60.0, ge=10, le=300,
        description="Break length used until the scoreboard sends the break clock")

    # --- cutting ---
    capture_punches: bool = Field(
        default=True, description="Cut punches the judges score while the clock runs (not ones added later)")
    capture_trunks: bool = Field(
        default=True, description="Cut plain body kicks while the round has too few highlights (fillers)")
    capture_decisions: bool = Field(
        default=True, description="Cut the referee showing the round winner (filler, real speed)")
    min_highlights_per_round: int = Field(
        default=4, ge=0, le=20,
        description="Body kicks are cut only while the round has fewer kick / punch clips than this")
    max_trunks_per_round: int = Field(default=2, ge=0, le=10, description="At most this many body-kick clips a round")
    min_reel_s: float = Field(
        default=20.0, ge=0, le=120,
        description="Fillers (body kicks, then round decisions) are added until a reel is this long")
    paused_grace_s: float = Field(
        default=1.0, ge=0, le=5,
        description="A score arriving later than this after the clock stopped was added by the operator: no clip")
    capture_gamjeoms: bool = Field(
        default=True,
        description="Cut clear gam-jeoms (short stop, fight goes on right away) as fillers, real speed")
    gamjeom_max_stop_s: float = Field(
        default=10.0, ge=2, le=20,
        description="Gam-jeom clip only when the clock stood still at most this long in all")
    gamjeom_resume_s: float = Field(
        default=5.0, ge=1, le=15,
        description="…and the clock started again at most this long after the gam-jeom")
    gamjeom_pre_s: float = Field(default=4.0, ge=1, le=10,
                                 description="Gam-jeom clip: seconds before the clock stopped (the foul); "
                                             "then it cuts to the referee giving it")
    decision_pre_s: float = Field(default=1.0, ge=0, le=10,
                                  description="Round decision clip: seconds before the round winner is known")
    decision_post_s: float = Field(default=5.0, ge=1, le=15,
                                   description="Round decision clip: seconds after (the referee's signal)")
    pre_roll_s: float = Field(default=6.0, ge=2, le=12, description="Seconds of video kept before the score")
    post_roll_s: float = Field(default=2.0, ge=0.5, le=6, description="Seconds of video kept after the score")
    merge_gap_s: float = Field(default=2.0, ge=0, le=10, description="Kicks closer than this share one clip")
    video_delay_s: float = Field(
        default=-1.0, ge=-1, le=10,
        description="How late the camera is on air compared to the scoreboard. "
                    "-1 = automatic (sum of the Render Delay filters on the overlay browser source)")
    replay_buffer_s: int = Field(default=30, ge=15, le=120, description="OBS replay buffer length")

    # --- OBS ---
    obs_scene_highlights: str = Field(default="Highlights Scene",
                                      description="Scene with the highlight player (created automatically)")
    obs_scene_main: str = Field(default="Main Scene",
                                description="Fight view: clips are cut only while it is on air")
    obs_player_source: str = Field(default="Highlights Player", description="Media source that plays the clips")
    obs_overlay_source: str = Field(default="Highlights Overlay", description="Browser source with the clip badge")
    overlay_url: str = Field(default="http://127.0.0.1:8000/overlay/highlights.html",
                             description="Page of the highlights badge")
    obs_shared_sources: list[str] = Field(
        default=["Audio - Tool", "Background", "Wattermark"],
        description="Existing sources added to the highlights scene (same place as in the main scene)")
    obs_overlay_delay_source: str = Field(
        default="TrueVAR Webserver",
        description="Overlay browser source whose Render Delay filters tell the camera delay")

    # --- storage ---
    clips_dir: str = Field(default="data/highlights", description="Working folder (emptied at every start)")
    keep_previous_fights: int = Field(
        default=0, ge=0, le=50,
        description="Clips of this many earlier fights are kept when a new fight is loaded (0 = delete them)")
