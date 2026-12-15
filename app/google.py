"""Server-side Google Maps Platform calls with caching, rate limits and a
usage ledger. The API key lives only on the server.

Cost notes (list price per 1,000, after monthly free usage):
  Places API (New) Nearby Search, Enterprise fields (rating/openNow) ~ $35
  Geocoding                                                          ~ $5
  Directions (legacy)                                                ~ $5
"""

import asyncio
import logging
import os
import time
from collections import OrderedDict, deque

import httpx

from . import db

log = logging.getLogger("stepquest.google")

API_KEY = os.environ.get("GOOGLE_MAPS_SERVER_KEY", "")
CACHE_TTL = int(os.environ.get("GOOGLE_CACHE_TTL_SECONDS", "900"))  # short, temporary cache

PLACES_FIELDS = ",".join([
    "places.id", "places.displayName", "places.formattedAddress", "places.shortFormattedAddress",
    "places.location", "places.types", "places.rating", "places.userRatingCount",
    "places.currentOpeningHours.openNow", "places.priceLevel", "places.businessStatus",
])

# Types the app may ask for (Places API (New) Table A types only).
ALLOWED_TYPES = {
    "cafe", "coffee_shop", "bakery", "park", "restaurant", "book_store", "florist",
    "home_goods_store", "store", "art_gallery", "museum", "tourist_attraction",
    "cemetery", "church", "gift_shop", "ice_cream_shop", "tea_house", "dessert_shop",
}
# Generic / storefront-less categories the app filters out anyway; excluding
# them up front means the 20 results Google returns are more useful.
EXCLUDED_TYPES = [
    "gas_station", "convenience_store", "grocery_store", "supermarket", "pharmacy", "bank", "atm",
    "car_dealer", "car_rental", "car_wash", "parking", "department_store", "post_office", "dentist",
    "doctor", "insurance_agency", "real_estate_agency", "lawyer", "laundry", "funeral_home",
    "moving_company", "storage", "plumber", "electrician", "locksmith", "painter",
    "roofing_contractor", "car_repair", "veterinary_care", "travel_agency", "accounting",
]
SAFE_FALLBACK_TYPES = {"cafe", "bakery", "park", "restaurant", "book_store", "florist", "art_gallery", "museum", "tourist_attraction"}

PRICE_LEVELS = {
    "PRICE_LEVEL_FREE": 0, "PRICE_LEVEL_INEXPENSIVE": 1, "PRICE_LEVEL_MODERATE": 2,
    "PRICE_LEVEL_EXPENSIVE": 3, "PRICE_LEVEL_VERY_EXPENSIVE": 4,
}

_http: httpx.AsyncClient | None = None


def http() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=10)
    return _http


class GoogleError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Tiny TTL cache + per-caller rate limiter (single-instance service)
# ---------------------------------------------------------------------------

class TTLCache:
    def __init__(self, max_items: int = 5000):
        self.items: OrderedDict = OrderedDict()
        self.max_items = max_items

    def get(self, key):
        hit = self.items.get(key)
        if not hit:
            return None
        value, expires = hit
        if expires < time.time():
            self.items.pop(key, None)
            return None
        self.items.move_to_end(key)
        return value

    def set(self, key, value, ttl: int):
        self.items[key] = (value, time.time() + ttl)
        self.items.move_to_end(key)
        while len(self.items) > self.max_items:
            self.items.popitem(last=False)


_cache = TTLCache()
_inflight: dict = {}
_windows: dict[str, deque] = {}

LIMITS = {  # requests per caller per hour
    "places": int(os.environ.get("LIMIT_PLACES_PER_HOUR", "45")),
    "geocode": int(os.environ.get("LIMIT_GEOCODE_PER_HOUR", "60")),
    "directions": int(os.environ.get("LIMIT_DIRECTIONS_PER_HOUR", "120")),
}


def check_rate(kind: str, caller_key: str) -> None:
    window = _windows.setdefault(f"{kind}:{caller_key}", deque())
    now = time.time()
    while window and window[0] < now - 3600:
        window.popleft()
    if len(window) >= LIMITS[kind]:
        raise GoogleError("rate limited", 429)
    window.append(now)


async def _cached(key, kind: str, caller_key: str, fetcher):
    hit = _cache.get(key)
    if hit is not None:
        asyncio.create_task(_ledger(kind, True, caller_key, "cache"))
        return hit
    # Collapse identical concurrent requests into one Google call.
    if key in _inflight:
        return await _inflight[key]
    check_rate(kind, caller_key)
    fut = asyncio.get_running_loop().create_future()
    _inflight[key] = fut
    try:
        value = await fetcher()
        if not (isinstance(value, dict) and value.get("success") is False):
            _cache.set(key, value, CACHE_TTL)  # never cache failures
        fut.set_result(value)
        return value
    except Exception as e:
        fut.set_exception(e)
        fut.exception()  # mark retrieved
        raise
    finally:
        _inflight.pop(key, None)


async def _ledger(sku: str, cache_hit: bool, caller: str, status: str) -> None:
    try:
        async with db.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO google_api_calls (sku, cache_hit, caller, status) VALUES (%s, %s, %s, %s)",
                (sku, cache_hit, caller[:80], status),
            )
    except Exception as e:  # ledger must never break a request
        log.warning("ledger write failed: %s", e)


def _require_key():
    if not API_KEY:
        raise GoogleError("GOOGLE_MAPS_SERVER_KEY not configured", 503)


# ---------------------------------------------------------------------------
# Places API (New) - Nearby Search
# ---------------------------------------------------------------------------

def _to_poi(p: dict) -> dict | None:
    loc = p.get("location") or {}
    lat, lng = loc.get("latitude"), loc.get("longitude")
    if lat is None or lng is None or (abs(lat) < 1e-5 and abs(lng) < 1e-5):
        return None
    if p.get("businessStatus") not in (None, "OPERATIONAL"):
        return None
    open_now = (p.get("currentOpeningHours") or {}).get("openNow")
    return {
        "name": (p.get("displayName") or {}).get("text", ""),
        "address": p.get("shortFormattedAddress") or p.get("formattedAddress") or "",
        "vicinity": p.get("shortFormattedAddress") or p.get("formattedAddress") or "",
        "latitude": lat,
        "longitude": lng,
        "placeId": p.get("id"),
        "types": p.get("types") or [],
        "rating": p.get("rating"),
        "userRatingsTotal": p.get("userRatingCount"),
        "isOpenNow": open_now,
        "priceLevel": PRICE_LEVELS.get(p.get("priceLevel")),
    }


async def nearby(lat: float, lng: float, radius: float, types: list[str], max_results: int, caller_key: str, rank: str = "popularity") -> list[dict]:
    _require_key()
    types = sorted({t for t in types if t in ALLOWED_TYPES}) or ["tourist_attraction"]
    radius = max(100.0, min(float(radius), 6000.0))
    max_results = max(1, min(int(max_results), 20))
    rank = "DISTANCE" if rank == "distance" else "POPULARITY"
    key = ("nearby", round(lat, 3), round(lng, 3), int(radius), tuple(types), max_results, rank)

    async def fetch():
        return await _search_nearby(lat, lng, radius, types, max_results, caller_key, rank=rank)

    return await _cached(key, "places", caller_key, fetch)


async def _search_nearby(lat, lng, radius, types, max_results, caller_key, fallback=False, rank="POPULARITY") -> list[dict]:
    body = {
        "includedTypes": types,
        "maxResultCount": max_results,
        "rankPreference": rank,
        "locationRestriction": {"circle": {"center": {"latitude": lat, "longitude": lng}, "radius": radius}},
    }
    if not fallback:
        body["excludedTypes"] = EXCLUDED_TYPES
    r = await http().post(
        "https://places.googleapis.com/v1/places:searchNearby",
        json=body,
        headers={"X-Goog-Api-Key": API_KEY, "X-Goog-FieldMask": PLACES_FIELDS},
    )
    asyncio.create_task(_ledger("places_nearby_enterprise", False, caller_key, str(r.status_code)))
    if r.status_code == 400 and not fallback:
        # An unsupported type name invalidates the whole request; retry once
        # with a conservative list so the scan still works.
        log.warning("Places 400, retrying with safe types: %s", r.text[:300])
        safe = sorted(set(types) & SAFE_FALLBACK_TYPES) or ["tourist_attraction"]
        return await _search_nearby(lat, lng, radius, safe, max_results, caller_key, fallback=True, rank=rank)
    if r.status_code != 200:
        raise GoogleError(f"places error {r.status_code}: {r.text[:200]}")
    pois = [_to_poi(p) for p in r.json().get("places", [])]
    # Equivalent of the old opennow=true: drop places Google says are closed.
    return [p for p in pois if p and p["isOpenNow"] is not False]


# ---------------------------------------------------------------------------
# Geocoding API - reverse geocode
# ---------------------------------------------------------------------------

async def reverse_geocode(lat: float, lng: float, caller_key: str) -> dict:
    _require_key()
    key = ("geocode", round(lat, 4), round(lng, 4))

    async def fetch():
        r = await http().get(
            "https://maps.googleapis.com/maps/api/geocode/json",
            params={"latlng": f"{lat},{lng}", "key": API_KEY},
        )
        data = r.json()
        asyncio.create_task(_ledger("geocoding", False, caller_key, data.get("status", str(r.status_code))))
        if data.get("status") != "OK" or not data.get("results"):
            return {"success": False, "error": data.get("error_message") or data.get("status", "error")}
        result = data["results"][0]
        comps: dict[str, str] = {}
        for c in result.get("address_components", []):
            for t in c.get("types", []):
                comps[t] = c.get("long_name")
        types = result.get("types") or []
        return {
            "success": True,
            "formattedAddress": result.get("formatted_address"),
            "neighborhood": comps.get("neighborhood") or comps.get("sublocality"),
            "street": comps.get("route"),
            "city": comps.get("locality") or comps.get("administrative_area_level_2"),
            "region": comps.get("administrative_area_level_1"),
            "landmark": comps.get("establishment") if "point_of_interest" in types else None,
            "postalCode": comps.get("postal_code"),
            "placeId": result.get("place_id"),
            "types": types,
        }

    return await _cached(key, "geocode", caller_key, fetch)


# ---------------------------------------------------------------------------
# Directions API - walking route
# ---------------------------------------------------------------------------

async def walking_directions(o_lat, o_lng, d_lat, d_lng, caller_key: str) -> dict:
    _require_key()
    key = ("route", round(o_lat, 4), round(o_lng, 4), round(d_lat, 5), round(d_lng, 5))

    async def fetch():
        r = await http().get(
            "https://maps.googleapis.com/maps/api/directions/json",
            params={"origin": f"{o_lat},{o_lng}", "destination": f"{d_lat},{d_lng}", "mode": "walking", "key": API_KEY},
        )
        data = r.json()
        asyncio.create_task(_ledger("directions", False, caller_key, data.get("status", str(r.status_code))))
        if data.get("status") != "OK" or not data.get("routes"):
            return {"success": False, "error": data.get("error_message") or data.get("status", "error")}
        route = data["routes"][0]
        leg = route["legs"][0]
        return {
            "success": True,
            "polyline": (route.get("overview_polyline") or {}).get("points"),
            "distance": (leg.get("distance") or {}).get("value"),
            "duration": (leg.get("duration") or {}).get("value"),
        }

    return await _cached(key, "directions", caller_key, fetch)
