"""
games stored apart that look like the same game sent by different people, and why they weren't combined. read-only.

    python3 tools/unlinked_games.py [database.db] [--all]

uses the same rules as the server (matching.py). lists pairs of separate games, sent by different accounts, started
within 14 hours of each other (pc clocks on a wrong time zone) with at least half the smaller player list in common,
most alike first (20 unless --all). "the rules combine these" means the server would now: the first restart after
updating does it once, or use Combine on the website. "kept apart" says what's missing or what rules it out; combine
the ones that really are the same game on the website (open the game > Combine).
"""
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import matching  # noqa: E402

args = [a for a in sys.argv[1:] if not a.startswith("--")]
path = args[0] if args else "database.db"
con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
con.row_factory = sqlite3.Row

games = []
for r in con.execute("SELECT id, started_at, ended_at, server, map, mode, mode_name, private, data FROM game "
                     "WHERE duplicate_of IS NULL AND started_at IS NOT NULL ORDER BY started_at"):
    group = (r["id"], r["id"])
    try:
        data = json.loads(r["data"] or "{}")
    except ValueError:
        data = {}
    info = matching.copy_info(
        id=r["id"], started_at=r["started_at"], ended_at=r["ended_at"], server=r["server"], map=r["map"], mode=r["mode"],
        data=data,
        names=[x[0] for x in con.execute("SELECT DISTINCT username FROM game_player WHERE game IN "
                                         "(SELECT id FROM game WHERE id = ? OR duplicate_of = ?)", group)],
        senders=[x[0] for x in con.execute("SELECT DISTINCT submitted_by FROM game WHERE id = ? OR duplicate_of = ?", group)])
    games.append((dict(r), info))

pairs = []
for i, (ra, a) in enumerate(games):
    for rb, b in games[i + 1:]:
        gap = (b["start"] - a["start"]).total_seconds()
        if gap > matching.FAR_WINDOW:
            break
        if a["senders"] & b["senders"]:
            continue
        shared, small = len(a["names"] & b["names"]), min(len(a["names"]), len(b["names"]))
        if shared < 2 or shared < 0.5 * small:
            continue
        same, why, _ = matching.same_game(a, b)
        pairs.append((same, shared / max(small, 1), shared, gap, ra, a, rb, b, why))

pairs.sort(key=lambda p: (not p[0], -p[1], -p[2], p[3]))
shown = pairs if "--all" in sys.argv else pairs[:20]
combine = sum(1 for p in pairs if p[0])
print(f"{len(pairs)} pairs of separate games sent by different people with half their players in common, within 14 hours: "
      f"{combine} the rules combine, {len(pairs) - combine} kept apart"
      + ("" if len(shown) == len(pairs) else f" (showing {len(shown)}; --all for every one)"))
for same, _, shared, gap, ra, a, rb, b, why in shown:
    print()
    for r, g in ((ra, a), (rb, b)):
        print(f"  {r['id']}  {r['started_at']}  {r['mode_name'] or '?'} on {r['map'] or '?'}  server {r['server'] or '-'}"
              f"  {len(g['names'])} players  {len(g['anchors'])} finals/beds  sent by {', '.join(sorted(g['senders']))}"
              f"{'  PRIVATE' if r['private'] else ''}")
    print(f"  -> {shared} players in common, {gap / 60:.1f} min apart. "
          + (f"the rules combine these ({why})" if same else f"kept apart: {why}"))
