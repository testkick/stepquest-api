# StepQuest API

FastAPI service on Railway. It replaces Supabase's database and keeps the Google Maps key off the phone.

- **Data:** `POST /v1/db` runs the app's existing queries (a supabase-js-compatible subset) against Railway Postgres. Ownership rules in `app/policies.py` replace Supabase row-level security.
- **Login:** Clerk session tokens, verified against Clerk's public keys (`app/auth.py`).
- **Google:** `/v1/places/nearby` (Places API (New)), `/v1/geocode/reverse`, `/v1/directions/walking`. All three have short caching, per-caller rate limits and a usage log.
- **Account deletion:** `POST /v1/account/delete` removes all of the user's rows and then the Clerk user.
- **Cost check:** `GET /v1/admin/google-usage?days=7` with header `X-Admin-Token` returns billed calls versus cache hits per day and SKU.

The schema is created on boot (`app/schema.sql`, idempotent).

## Environment variables

| Variable | Value |
|---|---|
| `DATABASE_URL` | `${{Postgres.DATABASE_URL}}` |
| `CLERK_PUBLISHABLE_KEY` | `pk_live_…` (the token issuer is derived from it) |
| `CLERK_SECRET_KEY` | `sk_live_…` (used only to delete users) |
| `GOOGLE_MAPS_SERVER_KEY` | New Google key restricted to Places API (New), Geocoding API, Directions API |
| `ADMIN_TOKEN` | Any long random string |
| `GOOGLE_CACHE_TTL_SECONDS` | Optional, default `900`. Set `0` to turn off the shared cache |
| `LIMIT_PLACES_PER_HOUR` / `LIMIT_GEOCODE_PER_HOUR` / `LIMIT_DIRECTIONS_PER_HOUR` | Optional, defaults 45 / 60 / 120 per user or device |
| `CLERK_ISSUER` | Optional override of the issuer URL |

## Local run

```
pip install -r requirements.txt
DATABASE_URL=postgresql://... CLERK_PUBLISHABLE_KEY=pk_test_... uvicorn app.main:app --reload
```
