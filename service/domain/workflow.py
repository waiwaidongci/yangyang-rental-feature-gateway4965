"""Route actions for the rental search feature gateway."""

from . import aggregation, context, events, gateway, leasing, registry


def configure(db):
    context.configure(db)
    events.configure(db)
    registry.configure(db)
    leasing.configure(db)


ACTIONS = {
    "publish-consumer": context.publish,
    "read-consumer": context.read,
    "consumer-history": context.history,
    "inspect-context": context.inspect,
    "record-behavior": events.record,
    "retract-behavior": events.retract,
    "erase-session": events.erase,
    "session-status": events.status,
    "arrival-lags": events.arrivals,
    "listing-history": events.listing_history,
    "publish-schema": registry.publish,
    "inspect-schema": registry.inspect,
    "retire-schema": registry.retire,
    "schema-status": registry.status,
    "compare-schemas": registry.compare,
    "check-compatibility": registry.compatibility,
    "summarize-session": aggregation.summarize,
    "online-vector": gateway.online,
    "compare-vectors": gateway.compare,
    "batch-vectors": gateway.batch,
    "verify-vector": gateway.verify,
    "vector-readiness": gateway.readiness,
    "lease-vector": leasing.lease,
    "confirm-vector": leasing.confirm,
    "read-adoption": leasing.readback,
    "lease-status": leasing.status,
}

# Writes that must keep their domain semantics across retries; generic idempotency
# receipts would otherwise freeze a lease/confirmation before the rules re-run.
REPLAY_ACTIONS = tuple(name for name in ACTIONS if name not in {
    "lease-vector", "confirm-vector", "read-adoption", "lease-status"
})
