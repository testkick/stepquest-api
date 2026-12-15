import asyncio, json, sys, os
sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.dirname(__import__("os").path.abspath(__file__))))
os.environ["GOOGLE_MAPS_SERVER_KEY"] = "k"
import httpx
from app import google, db

calls = []
def handler(req: httpx.Request):
    calls.append(req)
    if "places:searchNearby" in str(req.url):
        body = json.loads(req.content)
        if "excludedTypes" in body and "bad_type" in body["includedTypes"]:
            return httpx.Response(400, json={"error": "INVALID_ARGUMENT"})
        return httpx.Response(200, json={"places": [
            {"id": "p1", "displayName": {"text": "Bluebells Bakery"}, "shortFormattedAddress": "1 Main St", "location": {"latitude": 49.26, "longitude": -123.1}, "types": ["bakery"], "rating": 4.7, "userRatingCount": 80, "currentOpeningHours": {"openNow": True}, "priceLevel": "PRICE_LEVEL_MODERATE", "businessStatus": "OPERATIONAL"},
            {"id": "p2", "displayName": {"text": "Closed Cafe"}, "location": {"latitude": 49.26, "longitude": -123.1}, "currentOpeningHours": {"openNow": False}},
            {"id": "p3", "displayName": {"text": "Null Island"}, "location": {"latitude": 0, "longitude": 0}},
            {"id": "p4", "displayName": {"text": "Park"}, "location": {"latitude": 49.27, "longitude": -123.11}, "types": ["park"]},
        ]})
    if "geocode" in str(req.url):
        return httpx.Response(200, json={"status": "OK", "results": [{"formatted_address": "X", "place_id": "g", "types": ["street_address"], "address_components": [{"long_name": "Mount Pleasant", "types": ["neighborhood"]}, {"long_name": "Vancouver", "types": ["locality"]}]}]})
    if "directions" in str(req.url):
        return httpx.Response(200, json={"status": "OK", "routes": [{"overview_polyline": {"points": "abc"}, "legs": [{"distance": {"value": 900}, "duration": {"value": 700}}]}]})

async def noledger(*a, **k): pass
google._ledger = noledger
google._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

async def main():
    fails = 0
    def check(n, c, d=""):
        nonlocal fails
        print(("PASS " if c else "FAIL ") + n, "" if c else d); fails += (not c)
    pois = await google.nearby(49.26, -123.1, 1000, ["bakery", "cafe", "point_of_interest"], 20, "u1")
    check("filters closed/null-island, maps fields", [p["placeId"] for p in pois] == ["p1", "p4"] and pois[0]["priceLevel"] == 2 and pois[0]["userRatingsTotal"] == 80, pois)
    sent = json.loads(calls[-1].content)
    check("invalid legacy type dropped", "point_of_interest" not in sent["includedTypes"], sent)
    n = len(calls)
    await google.nearby(49.2601, -123.1001, 1000, ["cafe", "bakery"], 20, "u2")
    check("cache hit for nearby same cell", len(calls) == n)
    n = len(calls)
    await asyncio.gather(*[google.reverse_geocode(49.3, -123.2, "u1") for _ in range(3)])
    check("3 concurrent geocodes -> 1 call", len(calls) == n + 1, len(calls) - n)
    g = await google.reverse_geocode(49.3, -123.2, "u1")
    check("geocode parse", g["neighborhood"] == "Mount Pleasant" and g["city"] == "Vancouver", g)
    d1 = await google.walking_directions(49.26, -123.1, 49.27, -123.11, "u1")
    n = len(calls)
    d2 = await google.walking_directions(49.26001, -123.10001, 49.27, -123.11, "u1")
    check("route preview reused on start", len(calls) == n and d2["polyline"] == "abc")
    google.ALLOWED_TYPES.add("bad_type")
    pois = await google.nearby(48.0, -122.0, 1000, ["bad_type", "cafe"], 20, "u3")
    check("400 -> safe retry", len(pois) == 2 and "excludedTypes" not in json.loads(calls[-1].content), json.loads(calls[-1].content))
    google.LIMITS["places"] = 2
    try:
        for i in range(3):
            await google.nearby(40 + i, -100, 1000, ["cafe"], 20, "spammer")
        check("rate limit", False)
    except google.GoogleError as e:
        check("rate limit -> 429", e.status == 429)
    print("FAILURES:", fails); sys.exit(1 if fails else 0)
asyncio.run(main())
