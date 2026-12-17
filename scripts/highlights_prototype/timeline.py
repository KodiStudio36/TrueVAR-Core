"""Scoreboard script for the test video
"Majstrovstvá Slovenskej republiky 2026 Kyorugi Court 2_23804_24240.mp4".

Read off the stream's own scoreboard overlay in the video (score boxes sampled
at 5 fps around every change, the clock at 1 fps). Times are seconds of video.

Match 248, Seniors Men -74kg, final: D. KULIA (blue) vs K. LEGEMZA (red).
The clip starts at the end of the break before round 2 (round 1: 21-25, red).
Red wins round 2 21-16 and with it the fight 0-2.

Every entry is (video_time_s, action, args). Actions map onto
scripts/scoreboard_emulator Emulator methods (Gen3 packet sequences), plus the
clock, which the sender ticks itself while it is running.
"""

MATCH_248 = {
    "id": "248", "phase": "Final", "category": "M -74kg", "division": "Seniors",
    "blue": "DANIEL KULIA", "blue_c": "SVK", "red": "KAROL LEGEMZA", "red_c": "SVK",
    "round_time": 120,
}

# Round 1 is not in the video, only its result.
ROUND_1 = {"blue": 21, "red": 25, "winner": "red"}

# Clock: (stopped_at, resumed_at) — the clock holds still in between.
CLOCK_STOPS = [
    (21.0, 24.5), (31.0, 36.5), (45.0, 46.5), (51.0, 53.5), (57.0, 61.5),
    (67.0, 69.5), (73.0, 151.5),           # head kick, then the IVR
    (157.0, 160.5), (172.0, 176.5), (183.0, 187.5), (194.0, 203.5),
    (210.0, 214.5), (220.0, 227.5), (239.0, 244.5), (251.0, 254.5),
]

TIMELINE = [
    (0.3, "load", MATCH_248),
    (0.6, "round1_result", ROUND_1),
    (1.0, "start_round", {"round": 2}),

    (4.6, "score", {"corner": "red", "tech": "trunk"}),
    (11.8, "score", {"corner": "red", "tech": "trunk"}),
    (72.8, "score", {"corner": "blue", "tech": "head"}),      # HEAD 1 (same burst as the red trunk)
    (72.8, "score", {"corner": "red", "tech": "trunk"}),
    (81.6, "gamjeom", {"corner": "red"}),
    (93.9, "ivr_request", {"corner": "red"}),                 # video replay requested
    (147.4, "ivr_accept", {"corner": "red", "gamjeom": "blue"}),
    (154.6, "score", {"corner": "red", "tech": "trunk"}),
    (163.8, "score", {"corner": "red", "tech": "trunk"}),
    (179.8, "score", {"corner": "red", "tech": "trunk"}),
    (192.8, "score", {"corner": "blue", "tech": "head"}),     # HEAD 2
    (202.0, "gamjeom", {"corner": "blue"}),
    (207.3, "score", {"corner": "blue", "tech": "head"}),     # HEAD 3
    (207.4, "score", {"corner": "red", "tech": "trunk"}),
    (208.6, "score", {"corner": "blue", "tech": "head"}),     # HEAD 4 (1.3 s after HEAD 3: one clip)
    (225.3, "gamjeom", {"corner": "blue"}),
    (233.0, "score", {"corner": "red", "tech": "trunk"}),
    (237.0, "score", {"corner": "blue", "tech": "head"}),     # HEAD 5
    (245.8, "score", {"corner": "red", "tech": "trunk"}),

    (256.6, "end_round", {"winner": "red"}),
    (268.0, "win", {"corner": "red", "decision": "PTF"}),

    # Next fights are only called up in the video (no scoring) — they show
    # that clips stay grouped per match.
    (313.0, "load", {"id": "148", "phase": "Final", "category": "M -63kg", "division": "Seniors",
                     "blue": "BLUE 148", "blue_c": "SVK", "red": "RED 148", "red_c": "SVK",
                     "round_time": 120}),
    (359.0, "load", {"id": "145", "phase": "Final", "category": "W -57kg", "division": "Seniors",
                     "blue": "BLUE 145", "blue_c": "SVK", "red": "RED 145", "red_c": "SVK",
                     "round_time": 120}),
]

ROUND_END_T = 256.6
