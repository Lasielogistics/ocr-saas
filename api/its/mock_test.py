"""Mock-mode checks for the ITS service. Run inside the tms-its-api container:

    docker exec -e ITS_DEDUPE_SECONDS=0 -e ITS_MOCK_GATE_CONTAINERS=<a container on a load> tms-its-api python mock_test.py

Uses TSTU* containers and removes what it wrote.
"""
import datetime as dt
import json
import os
import sys
import time

sys.path.insert(0, "/app")
import client, db, gate, mock, watchlist  # noqa: E402

assert client.MOCK, "refusing to run outside mock mode"
failures = []


def ok(name, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + name + (f"  [{detail}]" if detail else ""), flush=True)
    if not cond:
        failures.append(name)


def cleanup():
    def run(cur):
        cur.execute("DELETE FROM its_watch_events WHERE container_num LIKE 'TSTU%'")
        cur.execute("DELETE FROM its_watchlist WHERE container_num LIKE 'TSTU%'")
        cur.execute("DELETE FROM its_api_requests WHERE path <> '/Account/Login' AND response::text LIKE '%TSTU%'")
    db.run(run)


cleanup()

# ── request chunking ──
chunks = list(client._chunks([f"TSTU{i:07d}" for i in range(120)]))
ok("refNums chunks stay within 500 bytes", all(len(",".join(c)) <= 500 for c in chunks) and sum(map(len, chunks)) == 120,
   f"{len(chunks)} chunks, longest {max(len(','.join(c)) for c in chunks)} bytes")

# ── 10 calls per 10 seconds ──
client._recent.clear()
start = time.time()
for _ in range(12):
    client._throttle()
ok("12 calls take over 10 seconds (10 per 10 s window)", time.time() - start >= 10, f"{time.time() - start:.1f}s")

# ── identical request within the window is served from the cache ──
client.DEDUPE_SECONDS = 630
first = client.request("POST", "/Import/ContainerAvailability", body={"refType": "CN", "refNums": "TSTU0000116"})
calls_before = db.run(client._usage)["calls"]
second = client.request("POST", "/Import/ContainerAvailability", body={"refType": "CN", "refNums": "TSTU0000116"})
ok("identical request is not sent twice within 10 minutes",
   not first["cached"] and second["cached"] and db.run(client._usage)["calls"] == calls_before and second["data"] == first["data"])
client.DEDUPE_SECONDS = 0

# ── token reuse ──
calls_before = db.run(client._usage)["calls"]
client._token()
ok("saved token is reused, no new login", db.run(client._usage)["calls"] == calls_before)

# ── login gap ──
start = time.time()
client._token(force=True)
client._token(force=True)
ok("two forced logins are at least 30 seconds apart", time.time() - start >= 30, f"{time.time() - start:.1f}s")

# ── watchlist stories ──
names = ["TSTU0000010", "TSTU0000022", "TSTU0000034", "TSTU0000046", "TSTU0000058", "TSTU0000069"]
watchlist.add({"containers": names, "note": "mock test"})
kinds = {}
for step in range(3):
    result = watchlist.check()
    listing = watchlist.list_all()
    for e in listing["events"]:
        if e["container"].startswith("TSTU"):
            kinds.setdefault(e["container"], set()).add(e["kind"])
    print(f"   check {step + 1}: {result}", flush=True)
by = {w["container"]: w for w in watchlist.list_all()["watches"]}
for e in reversed([e for e in watchlist.list_all()["events"] if e["container"].startswith("TSTU")]):
    print(f"   {e['container']}  {e['level']:<9} {e['kind']:<15} {e['message']}  {e['delivery']}")
ok("story 0: customs hold, then released and available, then delivered",
   {"hold_added", "hold_released", "available", "delivered"} <= kinds.get("TSTU0000010", set()), sorted(kinds.get("TSTU0000010", [])))
ok("story 0: delivered container is marked and dropped from polling", by["TSTU0000010"]["status"] == "delivered")
ok("story 2: LFD within a day, demurrage, delivered",
   {"lfd_soon", "demurrage", "delivered"} <= kinds.get("TSTU0000022", set()), sorted(kinds.get("TSTU0000022", [])))
ok("story 4: freight hold and UNABLE TO LOCATE, then released",
   {"hold_added", "spot_problem", "hold_released", "available"} <= kinds.get("TSTU0000034", set()), sorted(kinds.get("TSTU0000034", [])))
ok("story 6: dwell LFD alert raised exactly once",
   sum(1 for e in watchlist.list_all()["events"] if e["container"] == "TSTU0000046" and e["kind"] == "dwell_lfd_soon") == 1)
ok("story 8: unknown container reports no record", by["TSTU0000058"]["error"] == "ITS has no record of this container" and not by["TSTU0000058"]["checked"])
ok("story 9: exam hold added then released", {"hold_added", "hold_released"} <= kinds.get("TSTU0000069", set()), sorted(kinds.get("TSTU0000069", [])))
polled = db.run(lambda cur: (cur.execute("SELECT count(*) AS n FROM its_watchlist WHERE delivered_at IS NULL AND container_num LIKE 'TSTU%%'"), cur.fetchone())[1])["n"]
ok("delivered containers are no longer polled", polled == 4, f"{polled} of 6 still polled")

one = watchlist.container("TSTU0000069")
ok("GET /containers/{n} answers from the watchlist", one["watched"] and "holds" in one and len(one["events"]) >= 2)
lookup = watchlist.container("TSTU0000077")
ok("GET /containers/{n} looks up an unwatched container", not lookup["watched"] and lookup["status"] == "available", lookup["status"])
try:
    watchlist.container("TSTU0000088")
    ok("unknown unwatched container is a 404", False)
except LookupError:
    ok("unknown unwatched container is a 404", True)

# ── gate ──
day = gate.shift_date()
db.run(lambda cur: cur.execute("DELETE FROM its_gate_transactions WHERE mock AND shift_date = %s", (day,)))
for _ in range(5):
    gate.poll(day)
g = gate.day(day)
for v in g["visits"]:
    print("   visit", v["driverLicense"], v["inAt"], "->", v["exitAt"], "turn", v["turnMinutes"], [m["function"] + " " + str(m["container"]) for m in v["moves"]])
dual = next(v for v in g["visits"] if v["driverLicense"] == "D7301460")
ok("gate: 4 transactions stored once each", len(g["transactions"]) == 4)
ok("gate: dual (empty in + full out) is one visit", len(dual["moves"]) == 2)
ok("gate: turn time is first IN-GATE to EXIT", dual["turnMinutes"] == 54, dual["turnMinutes"])
ok("gate: every position kept", [p["position"] for p in g["transactions"][0]["positions"]] == ["IN-GATE", "IN-YARD", "OUT-GATE", "EXIT"])
trouble = next(v for v in g["visits"] if v["driverLicense"] == "B5550123")
ok("gate: trouble visit still in terminal, no turn time", trouble["trouble"] and trouble["inTerminal"] and trouble["turnMinutes"] is None)
matched = [t for t in g["transactions"] if t["load"]]
if os.getenv("ITS_MOCK_GATE_CONTAINERS"):
    ok("gate: move matched to a dispatch load by container", bool(matched), json.dumps(matched[0]["load"]) if matched else "")

# ── 429 handling, last because it starts a back-off ──
before = db.run(client._usage)["rate_limited"]
try:
    client.container_availability(["TEST4290000"])
    ok("429 raises", False)
except client.ItsRateLimited:
    ok("429 is counted and raises", db.run(client._usage)["rate_limited"] == before + 1)
try:
    client.container_availability(["TSTU0000091"])
    ok("calls are held during back-off", False)
except client.ItsRateLimited as e:
    ok("calls are held during back-off", "Backing off" in str(e), str(e))
client._backoff_until = 0
db.run(lambda cur: cur.execute("UPDATE its_api_usage SET rate_limited = 20 WHERE mock AND day = %s", (client._today(),)))
try:
    client.container_availability(["TSTU0000092"])
    ok("20 rate-limit replies stop calls for the day", False)
except client.ItsRateLimited as e:
    ok("20 rate-limit replies stop calls for the day", "stopped until tomorrow" in str(e) and client.status()["paused"], str(e))
db.run(lambda cur: cur.execute("UPDATE its_api_usage SET rate_limited = %s, last_429_at = NULL WHERE mock AND day = %s", (before, client._today())))

cleanup()
db.run(lambda cur: cur.execute("DELETE FROM its_gate_transactions WHERE mock AND shift_date = %s", (day,)))
print("\n" + ("ALL PASSED" if not failures else f"{len(failures)} FAILED: {failures}"))
sys.exit(1 if failures else 0)
