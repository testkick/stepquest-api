"""StepQuest API: data store (replacing Supabase's database) and the only
place that talks to Google Maps Platform."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from . import db, google
from .auth import AuthError, delete_clerk_user, user_id_from_token

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("stepquest")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init_db()
    yield
    await db.close_db()


app = FastAPI(title="StepQuest API", lifespan=lifespan)


# ---------------------------------------------------------------------------
# Caller resolution
# ---------------------------------------------------------------------------

async def resolve_caller(authorization: str | None, device_id: str | None) -> db.Caller:
    user_id = None
    if authorization and authorization.lower().startswith("bearer "):
        try:
            user_id = await user_id_from_token(authorization[7:].strip())
        except AuthError as e:
            raise HTTPException(401, str(e))
        await db.ensure_user_rows(user_id)
    device = (device_id or "").strip()[:128] or None
    return db.Caller(user_id, device)


def require_identity(caller: db.Caller) -> None:
    if not caller.user_id and not caller.device_id:
        raise HTTPException(401, "authentication or X-Device-Id required")


@app.exception_handler(db.QueryError)
async def query_error_handler(_: Request, e: db.QueryError):
    return JSONResponse({"data": None, "error": {"code": e.code, "message": e.message}}, status_code=e.status)


@app.exception_handler(google.GoogleError)
async def google_error_handler(_: Request, e: google.GoogleError):
    return JSONResponse({"success": False, "error": str(e)}, status_code=e.status)


# ---------------------------------------------------------------------------
# Health + remote config (minimum app version for forced updates)
# ---------------------------------------------------------------------------

@app.get("/health")
async def health():
    await db.fetch("SELECT 1")
    return {"ok": True}


APP_ADS_TXT_DEFAULT = "google.com, pub-6132197283655690, DIRECT, f08c47fec0942fa0"


@app.get("/app-ads.txt", response_class=PlainTextResponse)
async def app_ads_txt():
    """IAB app-ads.txt for AdMob. Served at the domain listed as the App Store Marketing URL."""
    return os.environ.get("APP_ADS_TXT", APP_ADS_TXT_DEFAULT).replace("\\n", "\n") + "\n"


@app.get("/v1/config")
async def config():
    return {
        "minVersion": os.environ.get("APP_MIN_VERSION", "0.0.0"),
        "latestVersion": os.environ.get("APP_LATEST_VERSION", "0.0.0"),
        "storeUrl": os.environ.get("APP_STORE_URL", ""),
        "updateMessage": os.environ.get(
            "APP_UPDATE_MESSAGE", "A new version of StepQuest is available. Please update to keep exploring."
        ),
    }


# ---------------------------------------------------------------------------
# Data API (supabase-js compatible subset, see app/lib/db.ts)
# ---------------------------------------------------------------------------

class DbQuery(BaseModel):
    table: str
    op: str
    columns: str | None = None
    filters: list[dict[str, Any]] = Field(default_factory=list)
    order: list[dict[str, Any]] = Field(default_factory=list)
    limit: int | None = None
    values: Any = None
    onConflict: str | None = None
    ignoreDuplicates: bool = False
    returning: bool | None = None
    count: str | None = None
    head: bool = False


@app.post("/v1/db")
async def db_query(
    q: DbQuery,
    authorization: str | None = Header(None),
    x_device_id: str | None = Header(None),
):
    caller = await resolve_caller(authorization, x_device_id)
    query = q.model_dump()
    if query["returning"] is None:
        query["returning"] = q.op == "select"
    result = await db.run_query(query, caller)
    result.setdefault("error", None)
    return result


# ---------------------------------------------------------------------------
# RPCs (former Postgres functions called via supabase.rpc)
# ---------------------------------------------------------------------------

PERMISSION_COLUMNS = {
    "location": "location_permission_granted",
    "motion": "motion_permission_granted",
    "notification": "notification_permission_granted",
    "health": "health_permission_granted",
    "background_location": "background_location_granted",
}


@app.post("/v1/rpc/{name}")
async def rpc(
    name: str,
    params: dict[str, Any],
    authorization: str | None = Header(None),
    x_device_id: str | None = Header(None),
):
    caller = await resolve_caller(authorization, x_device_id)
    uid = caller.user_id

    if name == "backfill_idfa":
        device, idfa = params.get("p_device_id") or caller.device_id, params.get("p_idfa")
        if not device or not idfa:
            return {"data": {"success": False, "error": "device_id and idfa are required"}, "error": None}
        counts = {}
        for table, label in (("missions", "missions_updated"), ("scan_history", "scans_updated"), ("health_metrics", "health_updated")):
            rows = await db.fetch(
                f"UPDATE {table} SET idfa = %s WHERE device_id = %s AND (idfa IS NULL OR idfa = '') RETURNING 1",
                (idfa, device),
            )
            counts[label] = len(rows)
        return {"data": {"success": True, "device_id": device, **counts}, "error": None}

    if not uid:
        raise HTTPException(401, "authentication required")

    if name == "upsert_daily_activity":
        await db.fetch(
            "SELECT upsert_daily_activity(%s::text, %s::date, %s::int, %s::int, %s::float8, %s::int)",
            (uid, params.get("p_date"), int(params.get("p_quests") or 0), int(round(params.get("p_steps") or 0)),
             float(params.get("p_distance") or 0), int(round(params.get("p_xp") or 0))),
        )
        return {"data": None, "error": None}

    if name == "calculate_streak":
        rows = await db.fetch("SELECT calculate_streak(%s::text) AS n", (uid,))
        return {"data": rows[0]["n"], "error": None}

    if name == "sync_permission_state":
        col = PERMISSION_COLUMNS.get(params.get("p_permission_type"))
        if not col:
            return {"data": None, "error": {"code": "22023", "message": "unknown permission type"}}
        await db.fetch(
            f"UPDATE player_profiles SET {col} = %s, permissions_synced_at = NOW() WHERE id = %s",
            (bool(params.get("p_granted")), uid),
        )
        return {"data": None, "error": None}

    if name == "claim_anonymous_data":
        device = params.get("p_device_id") or caller.device_id
        if not device:
            return {"data": {"success": False, "error": "device_id required"}, "error": None}
        claimed = {}
        for table in ("scan_history", "missions", "health_metrics", "quest_searches", "quest_generated"):
            rows = await db.fetch(
                f"UPDATE {table} SET user_id = %s WHERE device_id = %s AND user_id IS NULL RETURNING 1",
                (uid, device),
            )
            claimed[table] = len(rows)
        return {
            "data": {
                "success": True,
                "scans_claimed": claimed["scan_history"],
                "missions_claimed": claimed["missions"],
                "device_id": device,
                "user_id": uid,
            },
            "error": None,
        }

    raise HTTPException(404, f"unknown rpc {name}")


# ---------------------------------------------------------------------------
# Account deletion (App Store requirement). Removes every row tied to the
# user, then deletes the Clerk user so the login is gone too.
# ---------------------------------------------------------------------------

@app.post("/v1/account/delete")
async def delete_account(authorization: str | None = Header(None), x_device_id: str | None = Header(None)):
    caller = await resolve_caller(authorization, x_device_id)
    if not caller.user_id:
        raise HTTPException(401, "authentication required")
    uid = caller.user_id
    deleted = {}
    async with db.pool.connection() as conn:
        async with conn.transaction():
            for table, col in (
                ("journal_encouragements", "from_user_id"), ("explorer_journal_entries", "user_id"),
                ("quest_logs", "user_id"), ("missions", "user_id"), ("scan_history", "user_id"),
                ("health_metrics", "user_id"), ("quest_searches", "user_id"), ("quest_generated", "user_id"),
                ("daily_activity", "user_id"), ("quest_history", "user_id"),
                ("player_profiles", "id"), ("profiles", "id"),
            ):
                cur = await conn.execute(f"DELETE FROM {table} WHERE {col} = %s", (uid,))
                deleted[table] = cur.rowcount
    db._ensured_users.discard(uid)
    try:
        await delete_clerk_user(uid)
    except AuthError as e:
        log.error("data deleted but Clerk user deletion failed for %s: %s", uid, e)
        raise HTTPException(502, "Your data was deleted but the login could not be removed. Please try again.")
    return {"success": True, "deleted": deleted}


# ---------------------------------------------------------------------------
# Google proxy
# ---------------------------------------------------------------------------

class NearbyReq(BaseModel):
    latitude: float
    longitude: float
    radius: float = 2000
    types: list[str]
    maxResults: int = 20
    rank: str = "popularity"  # or "distance"


class LatLng(BaseModel):
    latitude: float
    longitude: float


class RouteReq(BaseModel):
    origin: LatLng
    destination: LatLng


@app.post("/v1/places/nearby")
async def places_nearby(req: NearbyReq, authorization: str | None = Header(None), x_device_id: str | None = Header(None)):
    caller = await resolve_caller(authorization, x_device_id)
    require_identity(caller)
    pois = await google.nearby(req.latitude, req.longitude, req.radius, req.types, req.maxResults, caller.key, req.rank)
    return {"success": True, "pois": pois}


@app.post("/v1/geocode/reverse")
async def geocode_reverse(req: LatLng, authorization: str | None = Header(None), x_device_id: str | None = Header(None)):
    caller = await resolve_caller(authorization, x_device_id)
    require_identity(caller)
    return await google.reverse_geocode(req.latitude, req.longitude, caller.key)


@app.post("/v1/directions/walking")
async def directions_walking(req: RouteReq, authorization: str | None = Header(None), x_device_id: str | None = Header(None)):
    caller = await resolve_caller(authorization, x_device_id)
    require_identity(caller)
    return await google.walking_directions(
        req.origin.latitude, req.origin.longitude, req.destination.latitude, req.destination.longitude, caller.key
    )


# ---------------------------------------------------------------------------
# Cost visibility: GET /v1/admin/google-usage?days=7  (X-Admin-Token header)
# ---------------------------------------------------------------------------

@app.get("/v1/admin/google-usage")
async def google_usage(days: int = 7, x_admin_token: str | None = Header(None)):
    token = os.environ.get("ADMIN_TOKEN")
    if not token or x_admin_token != token:
        raise HTTPException(403, "forbidden")
    rows = await db.fetch(
        """SELECT date_trunc('day', created_at)::date AS day, sku,
                  count(*) FILTER (WHERE NOT cache_hit) AS billed_calls,
                  count(*) FILTER (WHERE cache_hit) AS cache_hits
           FROM google_api_calls WHERE created_at > NOW() - (%s || ' days')::interval
           GROUP BY 1, 2 ORDER BY 1 DESC, 2""",
        (str(max(1, min(days, 90))),),
    )
    return {"rows": rows}
