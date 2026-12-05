"""why the copies of games several people sent disagree: run on the server, in the folder with database.db
   python3 tools/why_disagree.py [database.db]"""
import json, sqlite3, sys
from collections import Counter

con = sqlite3.connect(sys.argv[1] if len(sys.argv) > 1 else "database.db")
con.row_factory = sqlite3.Row
COUNTED = ("FINAL_KILL", "KILL", "DEATH", "BED_BROKEN")
FIELDS = (("final_kills", "FK"), ("final_deaths", "FD"), ("kills", "K"), ("deaths", "D"), ("beds_broken", "beds"))

def copy_of(r):
    ev = json.loads(r["data"] or "{}").get("events") or []
    players = {p["username"].lower(): dict(p) for p in con.execute("SELECT * FROM game_player WHERE game = ?", (r["id"],))}
    return {"id": r["id"], "user": r["submitted_by"], "name": r["submitter_name"], "events": ev, "players": players,
            "complete": any(e.get("type") == "GAME_END" for e in ev), "end": r["end_reason"], "count": r["player_count"]}

roots = [r[0] for r in con.execute("SELECT id FROM game WHERE duplicate_of IS NULL AND id IN (SELECT duplicate_of FROM game)")]
fields, only_events, why, examples = Counter(), Counter(), Counter(), []
disagree = 0
for root in roots:
    copies = [copy_of(r) for r in con.execute("SELECT * FROM game WHERE id = ? OR duplicate_of = ? ORDER BY rowid", (root, root))]
    a, b = copies[0], copies[1]
    diffs = []
    for key in set(a["players"]) & set(b["players"]):
        pa, pb = a["players"][key], b["players"][key]
        for col, label in FIELDS:
            if (pa[col] or 0) != (pb[col] or 0):
                diffs.append((pa["username"], label, pa[col], pb[col]))
        if pa["team"] and pb["team"] and pa["team"] != pb["team"]:
            diffs.append((pa["username"], "team", pa["team"], pb["team"]))
        if pa["won"] is not None and pb["won"] is not None and bool(pa["won"]) != bool(pb["won"]):
            diffs.append((pa["username"], "won", pa["won"], pb["won"]))
    if not diffs:
        continue
    disagree += 1
    for d in diffs:
        fields[d[1]] += 1
    # the counted lines only one of the two copies has
    sig = lambda e: (e.get("type"), (e.get("player") or "").lower(), (e.get("by") or "").lower())
    ca = Counter(sig(e) for e in a["events"] if e.get("type") in COUNTED)
    cb = Counter(sig(e) for e in b["events"] if e.get("type") in COUNTED)
    only_a, only_b = ca - cb, cb - ca
    for (ty, pl, by), n in list(only_a.items()) + list(only_b.items()):
        only_events[ty] += n
    # same line recorded differently: a KILL in one copy is a DEATH (no killer) in the other
    kill_vs_death = sum(1 for (ty, pl, by) in only_a if ty == "DEATH" and any(t2 == "KILL" and p2 == pl for t2, p2, _ in only_b)) + \
                    sum(1 for (ty, pl, by) in only_b if ty == "DEATH" and any(t2 == "KILL" and p2 == pl for t2, p2, _ in only_a))
    missing = (set(a["players"]) ^ set(b["players"]))
    if not a["complete"] or not b["complete"]:
        why["one copy has no game end (left / disconnected before the end)"] += 1
    if kill_vs_death:
        why["a kill whose killer one copy did not recognise (it counted a plain death instead)"] += 1
    if missing:
        why["the copies have different player lists"] += 1
    if not only_a and not only_b:
        why["same timeline, different counts (edited by hand, or counts not from the timeline)"] += 1
    elif only_a and only_b:
        why["each copy has lines the other doesn't"] += 1
    else:
        why["one copy has extra lines"] += 1
    if len(examples) < 6:
        examples.append((root, a, b, diffs, only_a, only_b, missing))

print(f"games several people sent: {len(roots)} | where the copies disagree: {disagree}\n")
print("what differs:", dict(fields.most_common()))
print("counted lines only one copy has, by type:", dict(only_events.most_common()))
print("\nlikely reasons (a game can have several):")
for k, v in why.most_common():
    print(f"  {v:4}  {k}")
for root, a, b, diffs, only_a, only_b, missing in examples:
    print(f"\n=== game {root}: {a['user']} ({a['name']}, {a['count']} players, ended: {a['end']}, game end seen: {a['complete']})"
          f" vs {b['user']} ({b['name']}, {b['count']} players, ended: {b['end']}, game end seen: {b['complete']})")
    for name, label, va, vb in diffs[:8]:
        print(f"  {name} {label}: {va} vs {vb}")
    fmt = lambda c: ", ".join(f"{ty} {pl or '?'}{' by ' + by if by else ''}{' x' + str(n) if n > 1 else ''}" for (ty, pl, by), n in list(c.items())[:8])
    if only_a: print(f"  only in {a['user']}'s: {fmt(only_a)}")
    if only_b: print(f"  only in {b['user']}'s: {fmt(only_b)}")
    if missing: print(f"  players only one copy has: {', '.join(sorted(missing))[:200]}")
