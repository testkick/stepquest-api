"""Per-table access rules. These replace Supabase row-level security.

owner:      column that must equal the caller's user id (Supabase JWT `sub`).
device:     column holding the anonymous device id, or None. Tables with a
            device column accept anonymous (logged-out) callers, scoped to the
            X-Device-Id header, matching how the app backed up guest data.
public_read: extra SQL condition that makes rows readable by anyone.
ops:        operations the app is allowed to run on the table.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class TablePolicy:
    owner: str
    device: str | None = None
    public_read: str | None = None
    ops: frozenset = field(default_factory=lambda: frozenset({"select", "insert", "update", "upsert", "delete"}))


ALL = frozenset({"select", "insert", "update", "upsert", "delete"})

POLICIES: dict[str, TablePolicy] = {
    "profiles": TablePolicy(owner="id", ops=frozenset({"select", "update", "upsert"})),
    "player_profiles": TablePolicy(owner="id", ops=frozenset({"select", "update", "upsert", "insert"})),
    "missions": TablePolicy(owner="user_id", device="device_id"),
    "quest_logs": TablePolicy(owner="user_id"),
    "quest_history": TablePolicy(owner="user_id", ops=frozenset({"select", "insert"})),
    "daily_activity": TablePolicy(owner="user_id", ops=frozenset({"select"})),
    # Public "Discovery Stream" removed in app 1.0.1: entries are private to their owner.
    "explorer_journal_entries": TablePolicy(owner="user_id"),
    "journal_encouragements": TablePolicy(owner="from_user_id", ops=frozenset({"select", "insert", "delete"})),
    "scan_history": TablePolicy(owner="user_id", device="device_id", ops=frozenset({"select", "insert", "delete"})),
    "health_metrics": TablePolicy(owner="user_id", device="device_id", ops=frozenset({"select", "insert", "upsert"})),
    "quest_searches": TablePolicy(owner="user_id", device="device_id", ops=frozenset({"insert"})),
    "quest_generated": TablePolicy(owner="user_id", device="device_id", ops=frozenset({"insert"})),
}
