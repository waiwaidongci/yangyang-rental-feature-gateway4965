"""Two-phase feature vectors: lease before ranking, confirm before adoption.

A search request first *leases* the feature vector it will sort on. The lease is a
pending, point-in-time snapshot naming the schema, the rendered vector and the
behavior events that fed it. The caller confirms the lease only after ranking.

Clearance and confirmation race on the same write transaction, so the first
commit wins. A session erasure that touches a lease's behavior voids every still
pending lease that used those events; already adopted leases are frozen. Retrying
the original request re-evaluates the remaining behavior at the original
observation point against the current protocol and mints a fresh lease.
"""

import json
import uuid
from datetime import datetime, timezone

from . import context, events, gateway, registry
from .aggregation import BEHAVIOR, compute
from .context import Request, code


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS rental_vector_leases(
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            lease_id TEXT NOT NULL UNIQUE,
            session TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('pending','adopted','void')),
            schema_version INTEGER NOT NULL,
            request_payload TEXT NOT NULL,
            names TEXT NOT NULL,
            vector TEXT NOT NULL,
            defaulted TEXT NOT NULL,
            behavior_status TEXT NOT NULL,
            used_event_ids TEXT NOT NULL,
            leased_at TEXT NOT NULL,
            confirmed_at TEXT
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS rental_lease_session_state
        ON rental_vector_leases(session, state)
    """)


def now_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def used_event_ids(db, request, schema, contract):
    """Behavior events visible at the request's observation point for this schema."""
    if not BEHAVIOR.intersection(schema.names):
        return []
    if not request.behavior_enabled or not contract["behavior_enabled"]:
        return []
    signals = compute(db, request, schema)
    if signals.status != "ready":
        return []
    return [row["event_id"] for row in events.history(
        db, request.session, signals.window_start, request.as_of)]


def snapshot(db, request):
    """Negotiate against the current protocol and render the vector now."""
    data = request.wire()
    contract = context.read(db, data)
    schema, reason = registry.negotiate(db, request.accepted_versions, contract["allowed_versions"])
    resolution = gateway.compose(db, request, schema, contract, reason)
    events_used = used_event_ids(db, request, schema, contract)
    return {
        "schema": schema,
        "resolution": resolution,
        "used_event_ids": events_used,
    }


def render_lease(row):
    return {
        "lease_id": row["lease_id"],
        "state": row["state"],
        "session": row["session"],
        "schema_version": row["schema_version"],
        "names": json.loads(row["names"]),
        "vector": json.loads(row["vector"]),
        "defaulted": json.loads(row["defaulted"]),
        "behavior_status": row["behavior_status"],
        "used_event_count": len(json.loads(row["used_event_ids"])),
        "leased_at": row["leased_at"],
        "confirmed_at": row["confirmed_at"],
    }


def fetch_lease(db, lease_id):
    row = db.execute("SELECT * FROM rental_vector_leases WHERE lease_id=?", (lease_id,)).fetchone()
    if not row:
        raise ValueError("unknown vector lease")
    return row


def lease(db, data):
    """Lease a vector. Retrying a void lease reissues against current state."""
    existing = data.get("lease_id")
    if existing is not None:
        lease_id = code(existing, "lease_id")
        row = fetch_lease(db, lease_id)
        if row["state"] == "adopted":
            # Confirmation landed first: the retry never rewrites the adoption.
            return render_lease(row)
        if row["state"] == "void":
            raw_request = json.loads(row["request_payload"])
            request = Request.load(raw_request)
            fresh = snapshot(db, request)
            new_id = new_lease(db, request, raw_request, fresh)
            response = render_lease(fetch_lease(db, new_id))
            response["reissued_from"] = lease_id
            response["reissue_reason"] = "prior-lease-voided"
            return response
        return render_lease(row)

    request = Request.load(data)
    fresh = snapshot(db, request)
    new_id = new_lease(db, request, data, fresh)
    return render_lease(fetch_lease(db, new_id))


def new_lease(db, request, raw_request, fresh):
    lease_id = f"lease-{uuid.uuid4().hex}"
    resolution = fresh["resolution"]
    db.execute("""
        INSERT INTO rental_vector_leases
            (lease_id, session, state, schema_version, request_payload, names, vector, defaulted,
             behavior_status, used_event_ids, leased_at, confirmed_at)
        VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, NULL)
    """, (
        lease_id, request.session, resolution.schema.version,
        json.dumps(raw_request, sort_keys=True),
        json.dumps(list(resolution.schema.names)),
        json.dumps(list(resolution.values)),
        json.dumps(list(resolution.defaulted)),
        resolution.status,
        json.dumps(fresh["used_event_ids"], sort_keys=True),
        now_utc(),
    ))
    return lease_id


def confirm(db, data):
    """Adopt a pending lease; void leases are rejected even if values match."""
    lease_id = code(data.get("lease_id"), "lease_id")
    row = fetch_lease(db, lease_id)
    if row["state"] == "adopted":
        return render_lease(row)
    if row["state"] == "void":
        raise ValueError("lease was voided by session erasure; re-lease before confirming")
    confirmed_at = now_utc()
    db.execute(
        "UPDATE rental_vector_leases SET state='adopted', confirmed_at=? WHERE lease_id=? AND state='pending'",
        (confirmed_at, lease_id),
    )
    return render_lease(fetch_lease(db, lease_id))


def readback(db, data):
    """Read back an adoption: only the originally adopted version and confirmation time."""
    lease_id = code(data.get("lease_id"), "lease_id")
    row = fetch_lease(db, lease_id)
    if row["state"] != "adopted":
        raise ValueError("lease has no adopted vector to read back")
    return {
        "lease_id": lease_id,
        "schema_version": row["schema_version"],
        "confirmed_at": row["confirmed_at"],
    }


def invalidate(db, session, erased_event_ids):
    """Void pending leases whose behavior intersects the erased events.

    Runs inside the erasure transaction, so an already-adopted lease can never be
    touched and a lease confirmed in the same race is committed first or loses the
    write lock. Adopted leases are intentionally left untouched.
    """
    if not erased_event_ids:
        return 0
    removed = set(erased_event_ids)
    pending = db.execute(
        "SELECT lease_id, used_event_ids FROM rental_vector_leases WHERE session=? AND state='pending'",
        (session,),
    ).fetchall()
    voided = 0
    for row in pending:
        if removed.intersection(json.loads(row["used_event_ids"])):
            db.execute(
                "UPDATE rental_vector_leases SET state='void' WHERE lease_id=? AND state='pending'",
                (row["lease_id"],),
            )
            voided += 1
    return voided


def status(db, data):
    session = code(data.get("session"), "session")
    rows = db.execute(
        "SELECT lease_id,state,schema_version,leased_at,confirmed_at FROM rental_vector_leases "
        "WHERE session=? ORDER BY seq",
        (session,),
    ).fetchall()
    return {"session": session, "leases": [dict(row) for row in rows]}
