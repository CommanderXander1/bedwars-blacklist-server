"""
whether two copies of a game, sent by different people, are the same game. pure functions, no database: app.py
and tools/unlinked_games.py both use them, so the site and the diagnostic always agree.

a pair is the same game only with proof, and never when something rules it out:

ruled out
    one account sent both, different maps or modes (when both are known), fewer than 2 players in common, started
    more than 14 hours apart (pc clocks off by more than that), or their timelines contradict: the same player's final
    kill or the same team's bed more than 10 seconds apart (once lined up), or by someone else (both copies name who
    did it), as often as at the same second. every copy of one game sees a line within a few seconds of the others,
    with the same name; a rematch with the same players has them at other times or by other people

proof (any one)
    timeline   at least 3 of the same final kills / broken beds at the same second into the game (within 5), most of
               the smaller copy's, and half its players in common. pc clocks don't matter: these count from the
               game's start
    small      every final kill / bed of the smaller copy (at least 2) at the same second, every one of its players in
               the other, and started within 15 minutes, or a whole number of quarter hours apart give or take 3
               minutes (a pc clock on the wrong time zone / summer time). a 1v1 or 2v2 has few lines
    server     the same server and started within 2 minutes (a server runs one game at a time)
    rejoined   a copy that started late (its sender rejoined after restarting the game) on the same server, starting
               while the other copy's game was on
    lobby      at least 6 players in common and 80% of the smaller list, and one more sign: a final kill / bed at the
               same second (started within 15 minutes, or a whole number of quarter hours apart give or take 3
               minutes); or the same server, started within 15 minutes; or, when the copies have no final kill / bed
               in common to compare, the same map and mode (both known) and started within 5 minutes

the same server only counts with the clocks agreeing: a server runs a new game every few minutes
"""
from datetime import datetime

SERVER_WINDOW = 120          # seconds: same server and started this close
NEAR_WINDOW = 15 * 60        # seconds: for proofs that rely on the clocks
FAR_WINDOW = 14 * 3600       # seconds: pc clocks off by up to this (wrong time zone) are still matched by timeline
SAME_SECOND = 5              # a line at most this far apart in two copies is the same moment
CONTRADICTION = 10           # the same final kill / bed further apart than this counts against the same game
CLOCK_STEP = 15 * 60         # pc clocks that are off are nearly always off by whole hours or quarter hours
CLOCK_SLACK = 180            # ... give or take this


def clock_off(gap: float) -> bool:
    """two start times more than 15 minutes apart by a whole number of quarter hours (a pc clock's time zone)"""
    return gap > NEAR_WINDOW and abs(gap - round(gap / CLOCK_STEP) * CLOCK_STEP) <= CLOCK_SLACK


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def anchors(events) -> dict:
    """
    the lines that happen once a game: each final kill by victim, each broken bed by team -> (seconds into it, who did
    it lowercased, or None when the copy didn't know)
    """
    out = {}
    for e in events or []:
        if not isinstance(e, dict) or e.get("filled_from"):
            continue
        t = _int(e.get("t"))
        if t is None:
            continue
        by = None if e.get("killer_from") else (str(e.get("by")).lower() if e.get("by") else None)
        if e.get("type") == "FINAL_KILL" and e.get("player"):
            out.setdefault(("final", str(e["player"]).lower()), (t, by))
        elif e.get("type") == "BED_BROKEN" and e.get("team"):
            out.setdefault(("bed", str(e["team"]).lower()), (t, by))
    return out


def joined_late(data: dict) -> bool:
    """a copy whose times count from when its sender joined, not the game's start, and not lined up yet"""
    return "aligned_by" not in data and any(isinstance(m, dict) and m.get("from") is None and m.get("to") == 0
                                            for m in data.get("missed") or [])


def copy_info(*, id, started_at, server=None, map=None, mode=None, names=(), data=None, senders=(), ended_at=None):
    """what same_game needs about one copy (or a group of copies: the senders of all of them)"""
    data = data or {}
    parse = lambda s: datetime.strptime(s, "%Y-%m-%d %H:%M:%S") if s else None
    return {"id": id, "start": parse(started_at), "end": parse(ended_at), "server": (server or "").lower() or None,
            "map": (map or "").lower() or None, "mode": (mode or "").lower() or None,
            "names": {str(n).lower() for n in names if n}, "anchors": anchors(data.get("events")),
            "late": joined_late(data), "senders": set(senders)}


def timeline_fit(a: dict, b: dict) -> tuple[int, int, int, int]:
    """(lines both have, lines at the same moment, lines that contradict, b's offset from a in seconds)"""
    common = [k for k in a["anchors"] if k in b["anchors"]]
    if not common:
        return 0, 0, 0, 0
    diffs = sorted(b["anchors"][k][0] - a["anchors"][k][0] for k in common)
    offset = diffs[len(diffs) // 2] if (a["late"] or b["late"]) else 0
    same = bad = 0
    for k in common:
        (ta, by_a), (tb, by_b) = a["anchors"][k], b["anchors"][k]
        d = abs(tb - ta - offset)
        if by_a and by_b and by_a != by_b:
            bad += 1  # both copies saw who broke that bed / got that final, and it's someone else: another game
        elif d <= SAME_SECOND:
            same += 1
        elif d > CONTRADICTION:
            bad += 1
    return len(common), same, bad, offset


def same_game(a: dict, b: dict) -> tuple[bool, str, tuple]:
    """(same game?, why, strength to pick the best of several matches) for two copy_info()s"""
    if a["senders"] & b["senders"]:
        return False, f"{', '.join(sorted(a['senders'] & b['senders']))} sent both", ()
    if a["map"] and b["map"] and a["map"] != b["map"]:
        return False, "different maps", ()
    if a["mode"] and b["mode"] and a["mode"] != b["mode"]:
        return False, "different modes", ()
    if not a["start"] or not b["start"]:
        return False, "no start time", ()
    gap = abs((a["start"] - b["start"]).total_seconds())
    if gap > FAR_WINDOW:
        return False, f"started {gap / 3600:.0f}h apart", ()
    shared = len(a["names"] & b["names"])
    small = min(len(a["names"]), len(b["names"]))
    if shared < 2:
        return False, f"{shared} players in common", ()
    common, same, bad, _ = timeline_fit(a, b)
    if bad and bad >= same:
        return False, f"timelines contradict ({bad} of {common} final kills / beds at other times)", ()
    fewest = min(len(a["anchors"]), len(b["anchors"]))
    strength = (same, shared, -gap)
    if same >= 3 and same >= 0.6 * fewest and shared >= 0.5 * small:
        return True, f"timeline: {same} final kills / beds at the same second", strength
    near = gap <= NEAR_WINDOW
    if same >= 2 and same == fewest and shared == small and (near or clock_off(gap)):
        return True, f"small game: all {same} final kills / beds at the same second, all players in common", strength
    if a["server"] and a["server"] == b["server"]:
        if gap <= SERVER_WINDOW:
            return True, "same server, started within 2 minutes", strength
        for late, other in ((a, b), (b, a)):
            if late["late"] and other["start"] <= late["start"] <= (other["end"] or other["start"]):
                return True, "same server, joined while the game was on", strength
    if shared >= 6 and shared >= 0.8 * small:
        lobby = f"same lobby: {shared} of {small} players in common"
        if same >= 1 and (near or clock_off(gap)):
            return True, f"{lobby}, {same} final kill / bed at the same second" + ("" if near else ", a pc clock off"), strength
        if a["server"] and a["server"] == b["server"] and near:
            return True, f"{lobby}, same server", strength
        if not common and gap <= 5 * 60 and a["map"] and a["map"] == b["map"] and a["mode"] and a["mode"] == b["mode"]:
            return True, f"{lobby}, same map and mode, started within 5 minutes", strength
    why = [f"{shared} of {small} players in common", f"{same} final kills / beds at the same second",
           f"{gap / 60:.0f} min apart"]
    if a["server"] and b["server"] and a["server"] != b["server"]:
        why.append("different servers")
    return False, "no proof (" + ", ".join(why) + ")", ()
