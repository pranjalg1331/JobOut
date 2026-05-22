"""Pretty-print every interesting table in jfc.db.

Run from anywhere:
    python backend/scripts/inspect_db.py
    python backend/scripts/inspect_db.py --db /path/to/jfc.db

No external dependencies — just sqlite3 from the stdlib.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path


def fmt_table(rows, columns, max_col_width: int = 60) -> str:
    if not rows:
        return "  (no rows)"
    # Compute per-column width
    widths = [len(c) for c in columns]
    for row in rows:
        for i, c in enumerate(columns):
            v = "" if row[c] is None else str(row[c])
            if len(v) > max_col_width:
                v = v[: max_col_width - 1] + "…"
            widths[i] = max(widths[i], len(v))
    sep = "  ".join("-" * w for w in widths)
    header = "  ".join(c.ljust(widths[i]) for i, c in enumerate(columns))
    out = [header, sep]
    for row in rows:
        vals = []
        for i, c in enumerate(columns):
            v = "" if row[c] is None else str(row[c])
            if len(v) > max_col_width:
                v = v[: max_col_width - 1] + "…"
            vals.append(v.ljust(widths[i]))
        out.append("  ".join(vals))
    return "\n".join(out)


def section(title: str) -> None:
    print()
    print(f"=== {title} " + "=" * (74 - len(title)))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--db",
        default=str(Path(__file__).resolve().parents[1] / "jfc.db"),
        help="Path to jfc.db (default: backend/jfc.db)",
    )
    args = ap.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"DB file not found: {db_path}")
        print("Tip: start jfc-serve once so the schema is created.")
        return 1

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    # -- Counts at a glance ------------------------------------------------
    section("Summary")
    for table in ("devices", "users", "auth_sessions", "events"):
        try:
            n = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        except sqlite3.OperationalError:
            n = "(table missing)"
        print(f"  {table:<16} {n}")

    # -- Users -------------------------------------------------------------
    section("Users")
    try:
        rows = conn.execute(
            "SELECT id, email, name, tier, monthly_count, period_start, "
            "created_at FROM users ORDER BY id"
        ).fetchall()
        print(
            fmt_table(
                rows,
                ["id", "email", "name", "tier", "monthly_count", "period_start", "created_at"],
            )
        )
    except sqlite3.OperationalError as e:
        print(f"  ({e})")

    # -- Devices -----------------------------------------------------------
    section("Devices (free-tier counters + user link)")
    try:
        rows = conn.execute(
            "SELECT uuid, first_seen, last_seen, analyses_used, user_id "
            "FROM devices ORDER BY last_seen DESC"
        ).fetchall()
        print(
            fmt_table(
                rows,
                ["uuid", "first_seen", "last_seen", "analyses_used", "user_id"],
            )
        )
    except sqlite3.OperationalError as e:
        print(f"  ({e})")

    # -- Sessions ----------------------------------------------------------
    section("Active sessions (revoked = 0, not expired)")
    try:
        rows = conn.execute(
            "SELECT substr(token,1,12)||'…' AS token, user_id, created_at, "
            "expires_at, last_used_at "
            "FROM auth_sessions "
            "WHERE revoked = 0 AND expires_at > datetime('now') "
            "ORDER BY last_used_at DESC"
        ).fetchall()
        print(
            fmt_table(
                rows,
                ["token", "user_id", "created_at", "expires_at", "last_used_at"],
            )
        )
    except sqlite3.OperationalError as e:
        print(f"  ({e})")

    # -- Recent events -----------------------------------------------------
    section("Last 20 events")
    try:
        rows = conn.execute(
            "SELECT id, occurred_at, kind, user_id, "
            "substr(device_uuid,1,8)||'…' AS device, metadata "
            "FROM events ORDER BY id DESC LIMIT 20"
        ).fetchall()
        # Pretty-print metadata briefly
        formatted = []
        for r in rows:
            d = dict(r)
            if d["metadata"]:
                try:
                    d["metadata"] = json.dumps(json.loads(d["metadata"]))
                except Exception:
                    pass
            formatted.append(d)
        print(
            fmt_table(
                formatted,
                ["id", "occurred_at", "kind", "user_id", "device", "metadata"],
                max_col_width=70,
            )
        )
    except sqlite3.OperationalError as e:
        print(f"  ({e})")

    # -- Aggregates -------------------------------------------------------
    section("Aggregates")
    try:
        n_actors = conn.execute(
            "SELECT COUNT(DISTINCT COALESCE(user_id, device_uuid)) AS n "
            "FROM events"
        ).fetchone()["n"]
        print(f"  Unique actors ever seen      : {n_actors}")
        n_analyze = conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE kind = 'analyze'"
        ).fetchone()["n"]
        print(f"  Total analyses               : {n_analyze}")
        n_extract = conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE kind = 'extract'"
        ).fetchone()["n"]
        print(f"  Total extracts               : {n_extract}")
        n_consume = conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE kind = 'quota.consume'"
        ).fetchone()["n"]
        print(f"  Total quota.consume events   : {n_consume}")
        n_devices = conn.execute(
            "SELECT COUNT(*) AS n FROM devices WHERE user_id IS NOT NULL"
        ).fetchone()["n"]
        print(f"  Devices linked to a user     : {n_devices}")
    except sqlite3.OperationalError as e:
        print(f"  ({e})")

    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
