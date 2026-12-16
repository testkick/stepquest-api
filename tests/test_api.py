"""End-to-end checks of the data API against a local Postgres, replaying the
query shapes the app uses, plus ownership isolation."""
import time, uuid, sys
import httpx, jwt

BASE = "http://localhost:8077"
A, B = "user_" + uuid.uuid4().hex[:24], "user_" + uuid.uuid4().hex[:24]
PRIV = open("/tmp/jwks/priv.pem").read()
DEV_A, DEV_B = "dev-" + uuid.uuid4().hex, "dev-" + uuid.uuid4().hex

def tok(uid):
    now = int(time.time())
    return jwt.encode({"sub": uid, "iss": "http://localhost:8099", "iat": now, "nbf": now, "exp": now + 60, "sid": "sess_1", "v": 2}, PRIV, algorithm="RS256", headers={"kid": "test-kid"})

def h(uid=None, dev=None):
    hd = {}
    if uid: hd["Authorization"] = f"Bearer {tok(uid)}"
    if dev: hd["X-Device-Id"] = dev
    return hd

fails = 0
def check(name, cond, detail=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name, "" if cond else detail)
    if not cond: fails += 1

c = httpx.Client(base_url=BASE)
def q(body, uid=None, dev=None):
    r = c.post("/v1/db", json=body, headers=h(uid, dev))
    return r.status_code, r.json()

# profiles auto-created; select maybeSingle-style
s, j = q({"table": "profiles", "op": "select", "columns": "*", "filters": [{"column": "id", "op": "eq", "value": A}]}, A, DEV_A)
check("profile auto-created", s == 200 and len(j["data"]) == 1, j)
s, j = q({"table": "profiles", "op": "update", "values": {"total_steps": 1200, "total_distance_km": 1.5, "updated_at": "2026-12-14T10:00:00Z", "last_scan_coords": {"latitude": 49.2, "longitude": -123.1}}, "filters": [{"column": "id", "op": "eq", "value": A}]}, A, DEV_A)
check("profile update", s == 200, j)
# B cannot read A's profile
s, j = q({"table": "profiles", "op": "select", "columns": "*", "filters": [{"column": "id", "op": "eq", "value": A}]}, B, DEV_B)
check("isolation: B can't read A profile", s == 200 and j["data"] == [], j)
# B cannot update A's profile
s, j = q({"table": "profiles", "op": "update", "values": {"total_steps": 1}, "filters": [{"column": "id", "op": "eq", "value": A}], "returning": True}, B, DEV_B)
check("isolation: B can't update A profile", j["data"] == [], j)

# player_profiles select specific cols + update onboarding
s, j = q({"table": "player_profiles", "op": "update", "values": {"operative_name": "Glen", "fitness_goals": ["walk"], "onboarding_completed": True, "last_active_at": "2026-12-14T10:00:00Z"}, "filters": [{"column": "id", "op": "eq", "value": A}]}, A)
check("player_profiles update", s == 200, j)
s, j = q({"table": "player_profiles", "op": "select", "columns": "operative_name, fitness_goals, onboarding_completed", "filters": [{"column": "id", "op": "eq", "value": A}]}, A)
check("player_profiles select cols", j["data"][0]["operative_name"] == "Glen" and j["data"][0]["fitness_goals"] == ["walk"], j)
# upsert with select().single()
s, j = q({"table": "player_profiles", "op": "upsert", "values": {"id": A, "username": "ExplorerX", "level": 1, "current_xp": 0, "total_xp": 0}, "onConflict": "id", "returning": True}, A)
check("player_profiles upsert returning", s == 200 and j["data"][0]["username"] == "ExplorerX", j)

# anonymous mission backup, then count/claim
mid = "m-" + uuid.uuid4().hex
mission = {"id": mid, "user_id": None, "title": "Bakery run", "vibe": "chill", "step_target": 2000, "steps_completed": 2100, "completed_at": "2026-12-14T11:00:00Z", "started_at": "2026-12-14T10:30:00Z", "duration_minutes": 30, "route_coordinates": [{"latitude": 49.2, "longitude": -123.1}], "device_id": DEV_A, "poi_rating": 4.6, "idfa": None, "bogus_col": 1}
s, j = q({"table": "missions", "op": "upsert", "values": mission, "onConflict": "id"}, None, DEV_A)
check("anon mission upsert", s == 200, j)
s, j = q({"table": "missions", "op": "select", "columns": "*", "count": "exact", "head": True, "filters": [{"column": "device_id", "op": "eq", "value": DEV_A}, {"column": "user_id", "op": "is", "value": None}]}, None, DEV_A)
check("anon count head", j.get("count") == 1, j)
s, j = q({"table": "missions", "op": "select", "columns": "title", "filters": [{"column": "device_id", "op": "eq", "value": DEV_A}], "count": "exact", "head": True}, None, DEV_B)
check("isolation: other device can't see anon missions", j.get("count") == 0, j)
s, j = q({"table": "missions", "op": "upsert", "values": {**mission, "title": "hijack"}, "onConflict": "id", "returning": True}, B, DEV_B)
check("isolation: B upsert can't hijack anon mission", j["data"] == [], j)
r = c.post("/v1/rpc/claim_anonymous_data", json={"p_user_id": A, "p_device_id": DEV_A}, headers=h(A, DEV_A)).json()
check("claim_anonymous_data", r["data"]["missions_claimed"] == 1, r)
s, j = q({"table": "missions", "op": "select", "columns": "*", "filters": [{"column": "user_id", "op": "eq", "value": A}], "order": [{"column": "completed_at", "ascending": False}]}, A, DEV_A)
check("missions by user, ordered", len(j["data"]) == 1 and j["data"][0]["poi_rating"] == 4.6 and j["data"][0]["title"] == "Bakery run", j)

# quest logs lifecycle
for n in (1, 2):
    s, j = q({"table": "quest_logs", "op": "insert", "values": {"user_id": A, "quest_id": "q1", "segment_number": n, "steps_in_segment": 100, "distance_in_segment": 80.5, "xp_earned_in_segment": 5, "latitude": 49.2, "longitude": -123.1, "status": "active", "metadata": {}}}, A)
check("quest_logs insert", s == 200, j)
s, j = q({"table": "quest_logs", "op": "update", "values": {"status": "interrupted"}, "filters": [{"column": "user_id", "op": "eq", "value": A}, {"column": "quest_id", "op": "eq", "value": "q1"}, {"column": "status", "op": "eq", "value": "active"}], "returning": True}, A)
check("quest_logs bulk update", len(j["data"]) == 2, j)
s, j = q({"table": "quest_logs", "op": "select", "columns": "quest_id, segment_number, logged_at, metadata", "filters": [{"column": "user_id", "op": "eq", "value": A}, {"column": "status", "op": "eq", "value": "interrupted"}], "order": [{"column": "logged_at", "ascending": False}], "limit": 10}, A)
check("quest_logs select limit", len(j["data"]) == 2, j)
s, j = q({"table": "quest_logs", "op": "insert", "values": {"quest_id": "x", "status": "active"}}, None, DEV_A)
check("anon can't write quest_logs", s == 401, j)

# quest history + trigger + rpc
s, j = q({"table": "quest_history", "op": "insert", "values": {"user_id": A, "quest_id": "q1", "title": "T", "description": "D", "vibe": "chill", "duration_minutes": 30, "distance": 1500.0, "steps": 2100, "xp_earned": 50, "level_before": 1, "level_after": 1, "route_geojson": {"type": "LineString", "coordinates": []}, "start_location": {"lat": 1, "lng": 2}, "end_location": {"lat": 1, "lng": 2}, "is_new_discovery": False, "mission_briefing": None, "completion_story": None}, "returning": True}, A)
check("quest_history insert returning", s == 200 and len(j["data"]) == 1, j)
r = c.post("/v1/rpc/upsert_daily_activity", json={"p_user_id": A, "p_date": "2026-12-14", "p_quests": 1, "p_steps": 2100, "p_distance": 1500.4, "p_xp": 50}, headers=h(A)).json()
check("upsert_daily_activity", r["error"] is None, r)
r = c.post("/v1/rpc/calculate_streak", json={"p_user_id": A}, headers=h(A)).json()
check("calculate_streak returns int", isinstance(r["data"], int), r)
s, j = q({"table": "player_profiles", "op": "select", "columns": "total_steps, total_distance, level, total_xp, current_xp, quests_completed", "filters": [{"column": "id", "op": "eq", "value": A}]}, A)
check("stats trigger fired", j["data"][0]["quests_completed"] == 1 and j["data"][0]["total_xp"] == 50, j)
r = c.post("/v1/rpc/sync_permission_state", json={"p_user_id": A, "p_permission_type": "background_location", "p_granted": True}, headers=h(A)).json()
check("sync_permission_state", r["error"] is None, r)

# journal: private-only entries, seals, counts, delete
s, j = q({"table": "explorer_journal_entries", "op": "insert", "values": {"user_id": A, "title": "Walk", "body_text": "Nice", "step_count": 100, "is_published": False, "ai_generated": True}, "returning": True}, A)
eid = j["data"][0]["id"]
check("journal insert select single", s == 200 and eid, j)
s, j = q({"table": "explorer_journal_entries", "op": "select", "columns": "*", "filters": [{"column": "is_published", "op": "eq", "value": True}], "order": [{"column": "created_at", "ascending": False}], "limit": 20}, B)
check("unpublished hidden from B", all(e["id"] != eid for e in j["data"]), j)
q({"table": "explorer_journal_entries", "op": "update", "values": {"is_published": True}, "filters": [{"column": "id", "op": "eq", "value": eid}]}, A)
s, j = q({"table": "explorer_journal_entries", "op": "select", "columns": "*", "filters": [{"column": "is_published", "op": "eq", "value": True}], "limit": 20}, B)
check("published entry still private to A (Discovery Stream removed)", all(e["id"] != eid for e in j["data"]), j)
s, j = q({"table": "explorer_journal_entries", "op": "update", "values": {"title": "defaced"}, "filters": [{"column": "id", "op": "eq", "value": eid}], "returning": True}, B)
check("B can't edit A's published entry", j["data"] == [], j)
s, j = q({"table": "journal_encouragements", "op": "insert", "values": {"journal_entry_id": eid, "from_user_id": B, "seal_type": "wax"}}, B)
check("seal insert", s == 200, j)
s, j = q({"table": "journal_encouragements", "op": "insert", "values": {"journal_entry_id": eid, "from_user_id": B, "seal_type": "wax"}}, B)
check("duplicate seal -> 23505", j.get("error", {}).get("code") == "23505", j)
s, j = q({"table": "journal_encouragements", "op": "select", "columns": "journal_entry_id", "filters": [{"column": "from_user_id", "op": "eq", "value": B}, {"column": "journal_entry_id", "op": "in", "value": [eid]}]}, B)
check("seal in() lookup", len(j["data"]) == 1, j)
s, j = q({"table": "explorer_journal_entries", "op": "select", "columns": "encouragement_count", "filters": [{"column": "id", "op": "eq", "value": eid}]}, A)
check("encouragement_count trigger", j["data"][0]["encouragement_count"] == 1, j)
s, j = q({"table": "journal_encouragements", "op": "delete", "filters": [{"column": "journal_entry_id", "op": "eq", "value": eid}, {"column": "from_user_id", "op": "eq", "value": B}]}, B)
check("seal delete", s == 200, j)
s, j = q({"table": "explorer_journal_entries", "op": "delete", "filters": [{"column": "id", "op": "eq", "value": eid}], "returning": True}, B)
check("B can't delete A's entry", j["data"] == [], j)

# telemetry
s, j = q({"table": "scan_history", "op": "insert", "values": {"user_id": None, "device_id": DEV_B, "latitude": 49.2, "longitude": -123.1, "location_context": "Mount Pleasant", "accuracy": 5, "scanned_at": "2026-12-14T10:00:00Z"}, "returning": True, "columns": "id"}, None, DEV_B)
check("anon scan insert select id", s == 200 and j["data"][0]["id"], j)
q({"table": "health_metrics", "op": "upsert", "values": {"user_id": None, "device_id": DEV_B, "steps": 5000, "distance_km": 3.2, "calories": 200, "metric_date": "2026-12-14", "synced_at": "2026-12-14T10:00:00Z", "idfa": None}, "onConflict": "device_id,metric_date"}, None, DEV_B)
s, j = q({"table": "health_metrics", "op": "upsert", "values": {"user_id": None, "device_id": DEV_B, "steps": 6000, "distance_km": 4, "calories": 250, "metric_date": "2026-12-14"}, "onConflict": "device_id,metric_date"}, None, DEV_B)
check("health upsert on conflict", s == 200, j)
s, j = q({"table": "health_metrics", "op": "select", "columns": "metric_date, steps", "filters": [{"column": "metric_date", "op": "gte", "value": "2026-12-01"}, {"column": "device_id", "op": "eq", "value": DEV_B}], "order": [{"column": "metric_date", "ascending": False}]}, None, DEV_B)
check("health select gte", len(j["data"]) == 1 and j["data"][0]["steps"] == 6000, j)
for t, v in (("quest_searches", {"user_id": None, "device_id": DEV_B, "search_latitude": 1.0, "search_longitude": 2.0}), ("quest_generated", {"user_id": A, "device_id": DEV_A, "quest_title": "x", "step_target": 100})):
    s, j = q({"table": t, "op": "insert", "values": v}, A if t == "quest_generated" else None, DEV_A if t == "quest_generated" else DEV_B)
    check(f"{t} insert", s == 200, j)
s, j = q({"table": "quest_searches", "op": "select", "columns": "*"}, A)
check("quest_searches not readable", s == 403, j)

# single() semantics are client-side; bad column surfaced
s, j = q({"table": "profiles", "op": "select", "columns": "nope", "filters": []}, A)
check("unknown select column -> 42703", j["error"]["code"] == "42703", j)
s, j = q({"table": "missions", "op": "delete", "filters": []}, A)
check("unfiltered delete refused", s == 400, j)
s = c.post("/v1/db", json={"table": "profiles", "op": "select"}, headers={"Authorization": "Bearer garbage"}).status_code
check("bad token 401", s == 401)

# google proxy guarded
s = c.post("/v1/places/nearby", json={"latitude": 49.2, "longitude": -123.1, "types": ["cafe"]}).status_code
check("places requires identity", s == 401)
r = c.get("/v1/admin/google-usage", headers={"X-Admin-Token": "adm"})
check("usage endpoint", r.status_code == 200, r.text)

# wrong issuer / expired tokens rejected
now = int(time.time())
bad_iss = jwt.encode({"sub": A, "iss": "https://evil.example", "iat": now, "exp": now + 60}, PRIV, algorithm="RS256", headers={"kid": "test-kid"})
check("wrong issuer rejected", c.post("/v1/db", json={"table": "profiles", "op": "select"}, headers={"Authorization": "Bearer " + bad_iss}).status_code == 401)
expired = jwt.encode({"sub": A, "iss": "http://localhost:8099", "iat": now - 600, "exp": now - 300}, PRIV, algorithm="RS256", headers={"kid": "test-kid"})
check("expired token rejected", c.post("/v1/db", json={"table": "profiles", "op": "select"}, headers={"Authorization": "Bearer " + expired}).status_code == 401)
from cryptography.hazmat.primitives.asymmetric import rsa
other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
forged = jwt.encode({"sub": A, "iss": "http://localhost:8099", "iat": now, "exp": now + 60}, other, algorithm="RS256", headers={"kid": "test-kid"})
check("forged signature rejected", c.post("/v1/db", json={"table": "profiles", "op": "select"}, headers={"Authorization": "Bearer " + forged}).status_code == 401)

# account deletion removes all of A's rows (Clerk call fails here: no secret key -> 502 after data deletion)
r = c.post("/v1/account/delete", headers=h(A, DEV_A))
s2, j2 = q({"table": "missions", "op": "select", "columns": "id", "filters": [{"column": "user_id", "op": "eq", "value": A}]}, A, DEV_A)
check("account delete wipes data", r.status_code == 502 and j2["data"] == [], (r.status_code, r.text, j2))

print("FAILURES:", fails)
sys.exit(1 if fails else 0)
