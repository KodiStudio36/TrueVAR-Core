"""Scoreboard script for the test video
"Majstrovstvá Slovenskej republiky 2026 Kyorugi Court 1_24278_24780.mp4".

Read off the stream's own scoreboard overlay in the video: technique labels
found at 10 fps (their first frame = the score), the score boxes checked at
2-5 fps, the clock read every second. Times are seconds of video.

Match 147, Seniors Men -87kg, final: K. HONCHAROV (blue) vs I. VALENTIN (red).
The whole fight is in the video:
    round 1   0:01-1:18  blue 18 : red 2, ends at 1:23 on the clock (gap)
    break     1:18-2:25
    round 2   2:25-6:37  blue 20 : red 16 at 0:00 (red 18 after the
              corrections the officials made once the clock had run out)
    winner    7:23       blue 2-0

The clock stood still in CLOCK_STOPS (a held value for 3+ seconds). Long
stops: 0:17-0:46 (video replay: blue's trunk becomes turning), 3:53-4:18
(video replay: blue's head kick becomes turning), 4:36-5:05 and 5:42-5:55
(no change on the board).
"""

MATCH_147 = {
    "id": "147", "phase": "Final", "category": "M -87kg", "division": "Seniors",
    "blue": "KYRYLO HONCHAROV", "blue_c": "SVK", "red": "IGOR VALENTIN", "red_c": "SVK",
    "round_time": 120,
}

BREAK_S = 66                # round 1 ends at 78.0, round 2 starts at 145.0

# (stopped_at, resumed_at), video seconds
CLOCK_STOPS = [
    # round 1
    (5.5, 8.5), (10.5, 13.5), (17.5, 46.5), (65.5, 68.5),
    # round 2
    (158.5, 162.5), (176.5, 181.5), (193.5, 198.5), (204.5, 212.5), (223.5, 226.5),
    (233.5, 258.5), (264.5, 266.5), (269.5, 272.5), (276.5, 305.5), (316.5, 319.5),
    (324.5, 326.5), (332.5, 337.5), (342.5, 355.5), (357.5, 365.5), (367.5, 374.5),
    (382.5, 387.5), (389.5, 393.5),
]

TIMELINE = [
    (0.3, "load", MATCH_147),
    (1.0, "start_round", {"round": 1}),
    (14.5, "score", {"corner": "blue", "tech": "trunk"}),
    (16.6, "score", {"corner": "red", "tech": "trunk"}),
    (16.8, "score", {"corner": "blue", "tech": "trunk"}),
    (19.0, "ivr_request", {"corner": "blue"}),
    (34.0, "ivr_turn", {"corner": "blue", "kick": "trunk"}),       # the 16.8 trunk becomes turning
    (58.5, "score", {"corner": "blue", "tech": "head"}),
    (62.8, "score", {"corner": "blue", "tech": "turn_trunk", "bonus_delay": 0.6}),
    (70.9, "score", {"corner": "blue", "tech": "head"}),
    (77.5, "score", {"corner": "blue", "tech": "trunk"}),
    (78.0, "end_round", {"winner": "blue"}),                       # 18:2, gap

    (145.0, "start_round", {"round": 2}),
    (170.5, "score", {"corner": "red", "tech": "trunk"}),
    (179.3, "gamjeom", {"corner": "red"}),                          # 1:34, 5 s stop
    (185.0, "score", {"corner": "red", "tech": "trunk"}),
    (185.5, "score", {"corner": "blue", "tech": "trunk"}),
    (220.5, "score", {"corner": "blue", "tech": "trunk"}),
    (233.2, "score", {"corner": "blue", "tech": "head"}),
    (236.0, "ivr_request", {"corner": "blue"}),
    (251.4, "ivr_turn", {"corner": "blue", "kick": "head"}),        # the 233.2 head kick becomes turning
    (263.7, "score", {"corner": "blue", "tech": "punch"}),
    (275.9, "score", {"corner": "red", "tech": "trunk"}),
    (311.6, "score", {"corner": "blue", "tech": "trunk"}),
    (313.4, "score", {"corner": "blue", "tech": "trunk"}),
    (314.4, "score", {"corner": "blue", "tech": "trunk"}),
    (321.4, "score", {"corner": "red", "tech": "trunk"}),
    (340.3, "score", {"corner": "blue", "tech": "trunk"}),
    (363.6, "gamjeom", {"corner": "blue"}),                         # 0:15, 8 s stop
    (371.6, "gamjeom", {"corner": "blue"}),                         # 0:13, 7 s stop
    (378.9, "score", {"corner": "red", "tech": "trunk"}),
    (381.7, "score", {"corner": "red", "tech": "trunk"}),
    (382.1, "score", {"corner": "red", "tech": "trunk"}),
    # 0:00 at 397 — the officials then correct the board (clock stopped)
    (401.0, "gamjeom", {"corner": "blue"}),
    (409.5, "gamjeom", {"corner": "blue", "delta": -1}),
    (411.0, "gamjeom", {"corner": "blue"}),
    (411.5, "score", {"corner": "red", "tech": "plus1"}),           # operator's +1
    (443.0, "end_round", {"winner": "blue"}),                       # 20:18
    (443.5, "win", {"corner": "blue", "decision": "PTF"}),
]

END_T = 502.0
