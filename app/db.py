"""Postgres access: pool, schema bootstrap, and the guarded query executor
that stands in for Supabase's PostgREST for the app's existing queries."""

import datetime as dt
import decimal
import logging
import os
import uuid
from pathlib import Path
from typing import Any

from psycopg import errors as pg_errors, sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from .policies import POLICIES, TablePolicy

log = logging.getLogger("stepquest.db")

pool: AsyncConnectionPool | None = None
COLUMNS: dict[str, dict[str, str]] = {}  # table -> {column: udt_name}
PRIMARY_KEYS: dict[str, list[str]] = {}
_ensured_users: set[str] = set()

CAST = {
    "uuid": "uuid", "text": "text", "varchar": "text", "int4": "int4", "int8": "int8",
    "int2": "int2", "float8": "float8", "float4": "float4", "numeric": "numeric",
    "bool": "bool", "timestamptz": "timestamptz", "timestamp": "timestamp", "date": "date",
    "jsonb": "jsonb", "json": "json",
}


class QueryError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    return url


async def init_db() -> None:
    global pool
    pool = AsyncConnectionPool(database_url(), min_size=1, max_size=int(os.environ.get("DB_POOL_MAX", "10")), open=False)
    await pool.open()
    schema = (Path(__file__).parent / "schema.sql").read_text()
    async with pool.connection() as conn:
        await conn.execute(schema)
        await load_columns(conn)
    log.info("schema ready: %d tables", len(COLUMNS))


async def close_db() -> None:
    if pool:
        await pool.close()


async def load_columns(conn) -> None:
    COLUMNS.clear()
    PRIMARY_KEYS.clear()
    cur = await conn.execute(
        "SELECT table_name, column_name, udt_name FROM information_schema.columns WHERE table_schema = 'public'"
    )
    for table, col, udt in await cur.fetchall():
        COLUMNS.setdefault(table, {})[col] = udt
    cur = await conn.execute(
        """SELECT tc.table_name, kcu.column_name FROM information_schema.table_constraints tc
           JOIN information_schema.key_column_usage kcu
             ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema
           WHERE tc.table_schema = 'public' AND tc.constraint_type = 'PRIMARY KEY'
           ORDER BY kcu.ordinal_position"""
    )
    for table, col in await cur.fetchall():
        PRIMARY_KEYS.setdefault(table, []).append(col)


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------

def to_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: to_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [to_json(v) for v in value]
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def _placeholder(table: str, col: str, value: Any, params: list) -> sql.Composable:
    udt = COLUMNS[table][col]
    if udt in ("jsonb", "json"):
        params.append(None if value is None else Jsonb(value))
        return sql.SQL("%s::jsonb")
    params.append(value)
    return sql.SQL("%s::" + CAST.get(udt, "text"))


# ---------------------------------------------------------------------------
# Caller context
# ---------------------------------------------------------------------------

class Caller:
    def __init__(self, user_id: str | None, device_id: str | None):
        self.user_id = user_id
        self.device_id = device_id

    @property
    def key(self) -> str:
        return self.user_id or f"dev:{self.device_id or 'unknown'}"


async def ensure_user_rows(user_id: str) -> None:
    """Replaces Supabase's on-signup trigger: make sure the profile rows exist."""
    if user_id in _ensured_users:
        return
    async with pool.connection() as conn:
        await conn.execute("INSERT INTO profiles (id) VALUES (%s) ON CONFLICT (id) DO NOTHING", (user_id,))
        await conn.execute(
            "INSERT INTO player_profiles (id, username) VALUES (%s, %s) ON CONFLICT (id) DO NOTHING",
            (user_id, f"Explorer{user_id[-6:]}"),
        )
    _ensured_users.add(user_id)


# ---------------------------------------------------------------------------
# Guarded query executor
# ---------------------------------------------------------------------------

FILTER_OPS = {"eq": "=", "neq": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}


def _check_col(table: str, col: str) -> str:
    if col not in COLUMNS[table]:
        raise QueryError("42703", f"column {table}.{col} does not exist")
    return col


def _scope(table: str, pol: TablePolicy, caller: Caller, op: str, params: list, qualify: bool = False) -> sql.Composable:
    """Ownership condition ANDed onto every read/write (the RLS replacement)."""
    parts: list[sql.Composable] = []
    ident = (lambda c: sql.Identifier(table, c)) if qualify else (lambda c: sql.Identifier(c))
    owner = ident(pol.owner)
    if caller.user_id:
        parts.append(sql.SQL("{} = %s::" + CAST.get(COLUMNS[table][pol.owner], "text")).format(owner))
        params.append(caller.user_id)
    if pol.device and caller.device_id:
        dev = ident(pol.device)
        if op == "select":
            parts.append(sql.SQL("{} = %s").format(dev))
        else:  # writes on device rows only while still unclaimed
            parts.append(sql.SQL("({} = %s AND {} IS NULL)").format(dev, owner))
        params.append(caller.device_id)
    if op == "select" and pol.public_read:
        parts.append(sql.SQL(pol.public_read))  # trusted constant from policies.py
    if not parts:
        raise QueryError("401", "authentication required", 401)
    return sql.SQL("(") + sql.SQL(" OR ").join(parts) + sql.SQL(")")


def _where(table: str, filters: list[dict], params: list) -> list[sql.Composable]:
    clauses = []
    for f in filters or []:
        col = _check_col(table, f["column"])
        op, value = f["op"], f.get("value")
        ident = sql.Identifier(col)
        if op in FILTER_OPS:
            clauses.append(sql.SQL("{} " + FILTER_OPS[op] + " ").format(ident) + _placeholder(table, col, value, params))
        elif op == "in":
            udt = CAST.get(COLUMNS[table][col], "text")
            params.append(list(value or []))
            clauses.append(sql.SQL("{} = ANY(%s::" + udt + "[])").format(ident))
        elif op == "is":
            word = {None: "NULL", True: "TRUE", False: "FALSE"}.get(value)
            if word is None:
                raise QueryError("22023", f"invalid IS value: {value!r}")
            clauses.append(sql.SQL("{} IS " + word).format(ident))
        else:
            raise QueryError("22023", f"unsupported filter op: {op}")
    return clauses


def _clean_row(table: str, row: dict) -> dict:
    cols = COLUMNS[table]
    unknown = [k for k in row if k not in cols]
    if unknown:
        log.warning("dropping unknown columns on %s: %s", table, unknown)
    return {k: v for k, v in row.items() if k in cols}


def _stamp_owner(pol: TablePolicy, caller: Caller, row: dict) -> dict:
    row = dict(row)
    if caller.user_id:
        row[pol.owner] = caller.user_id
    else:
        if not pol.device:
            raise QueryError("401", "authentication required", 401)
        if not caller.device_id:
            raise QueryError("401", "device id required", 401)
        row[pol.owner] = None
    if pol.device and caller.device_id:
        row[pol.device] = caller.device_id
    return row


def _returning(table: str, columns: str | None) -> sql.Composable:
    if not columns or columns.strip() == "*":
        return sql.SQL("*")
    return sql.SQL(", ").join(sql.Identifier(_check_col(table, c.strip())) for c in columns.split(",") if c.strip())


async def run_query(q: dict, caller: Caller) -> dict:
    table = q.get("table")
    op = q.get("op")
    pol = POLICIES.get(table)
    if not pol or table not in COLUMNS:
        raise QueryError("42P01", f"table {table} is not available", 404)
    if op not in pol.ops:
        raise QueryError("42501", f"{op} not allowed on {table}", 403)

    params: list = []
    filters = q.get("filters") or []
    columns = q.get("columns")
    want_rows = q.get("returning", op == "select")

    if op == "select":
        where = _where(table, filters, params)
        where.append(_scope(table, pol, caller, "select", params))
        cond = sql.SQL(" AND ").join(where)
        if q.get("count") == "exact" and q.get("head"):
            stmt = sql.SQL("SELECT count(*) AS n FROM {} WHERE ").format(sql.Identifier(table)) + cond
            rows = await _fetch(stmt, params)
            return {"data": None, "count": rows[0]["n"]}
        stmt = sql.SQL("SELECT {} FROM {} WHERE ").format(_returning(table, columns), sql.Identifier(table)) + cond
        for o in q.get("order") or []:
            stmt += sql.SQL(" ORDER BY " if o is q["order"][0] else ", ") + sql.Identifier(_check_col(table, o["column"]))
            stmt += sql.SQL(" ASC" if o.get("ascending", True) else " DESC")
        if q.get("limit") is not None:
            stmt += sql.SQL(" LIMIT {}").format(sql.Literal(int(q["limit"])))
        rows = await _fetch(stmt, params)
        result = {"data": rows}
        if q.get("count") == "exact":
            result["count"] = len(rows)
        return result

    if op in ("insert", "upsert"):
        values = q.get("values")
        rows_in = values if isinstance(values, list) else [values]
        out: list[dict] = []
        for raw in rows_in:
            row = _stamp_owner(pol, caller, _clean_row(table, raw or {}))
            cols = list(row.keys())
            p: list = []
            placeholders = [_placeholder(table, c, row[c], p) for c in cols]
            stmt = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, cols)), sql.SQL(", ").join(placeholders)
            )
            if op == "upsert":
                conflict = [c.strip() for c in (q.get("onConflict") or ",".join(PRIMARY_KEYS[table])).split(",")]
                for c in conflict:
                    _check_col(table, c)
                stmt += sql.SQL(" ON CONFLICT ({}) ").format(sql.SQL(", ").join(map(sql.Identifier, conflict)))
                updatable = [c for c in cols if c not in conflict]
                if q.get("ignoreDuplicates") or not updatable:
                    stmt += sql.SQL("DO NOTHING")
                else:
                    stmt += sql.SQL("DO UPDATE SET {} WHERE ").format(
                        sql.SQL(", ").join(sql.SQL("{0} = EXCLUDED.{0}").format(sql.Identifier(c)) for c in updatable)
                    )
                    # Never let an upsert take over somebody else's row.
                    scope_params: list = []
                    stmt += _scope(table, pol, caller, "write", scope_params, qualify=True)
                    p.extend(scope_params)
            stmt += sql.SQL(" RETURNING ") + _returning(table, columns)
            out.extend(await _fetch(stmt, p))
        return {"data": out if want_rows else None}

    if op == "update":
        values = _clean_row(table, q.get("values") or {})
        if caller.user_id and values.get(pol.owner) not in (None, caller.user_id):
            raise QueryError("42501", "cannot reassign row owner", 403)
        values.pop(pol.owner, None)
        if pol.device:
            values.pop(pol.device, None)  # device tag is set on insert only
        if not values:
            return {"data": [] if want_rows else None}
        sets = [sql.SQL("{} = ").format(sql.Identifier(c)) + _placeholder(table, c, v, params) for c, v in values.items()]
        where = _where(table, filters, params)
        where.append(_scope(table, pol, caller, "write", params))
        stmt = sql.SQL("UPDATE {} SET {} WHERE ").format(sql.Identifier(table), sql.SQL(", ").join(sets))
        stmt += sql.SQL(" AND ").join(where) + sql.SQL(" RETURNING ") + _returning(table, columns)
        rows = await _fetch(stmt, params)
        return {"data": rows if want_rows else None}

    if op == "delete":
        if not filters:
            raise QueryError("21000", "DELETE requires a filter")
        where = _where(table, filters, params)
        where.append(_scope(table, pol, caller, "write", params))
        stmt = sql.SQL("DELETE FROM {} WHERE ").format(sql.Identifier(table)) + sql.SQL(" AND ").join(where)
        stmt += sql.SQL(" RETURNING ") + _returning(table, columns)
        rows = await _fetch(stmt, params)
        return {"data": rows if want_rows else None}

    raise QueryError("22023", f"unsupported op {op}")


async def _fetch(stmt: sql.Composable, params: list) -> list[dict]:
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(stmt, params)
                rows = await cur.fetchall() if cur.description else []
                return [to_json(r) for r in rows]
    except pg_errors.Error as e:
        raise QueryError(e.sqlstate or "XX000", str(e).split("\n")[0], 400) from e


async def fetch(query: str, params: tuple | list = ()) -> list[dict]:
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(query, params)
            return [to_json(r) for r in await cur.fetchall()] if cur.description else []
