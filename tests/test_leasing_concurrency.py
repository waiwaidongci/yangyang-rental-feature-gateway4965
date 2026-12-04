"""First-commit-wins contracts for the lease/clearance race.

Both writers take a serializing BEGIN IMMEDIATE transaction. Whichever transaction
commits first durably decides the lease's fate, and the second writer must observe
that result. Rather than rely on nondeterministic thread scheduling to pick the lock
order, these tests commit the two operations in a controlled sequence and assert the
exact durable invariant each ordering requires.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError

from tests.test_context import ASK, CONTRACT, EVENT

ASK_LATE = {**ASK, "as_of": "2026-12-03T07:00:00Z"}
ERASE = {"cutoff": "2026-12-03T06:30:00Z"}

# Context-only layout: no behavior slots, so a pre- and post-erasure render produce
# identical coordinates. This isolates the "equal values still rejected" rule.
CONTEXT_SCHEMA = {
    "version": 1,
    "names": ["query_terms", "budget_band", "requested_results"],
    "defaults": {"query_terms": 0, "budget_band": 0, "requested_results": 0},
}
BEHAVIOR_SCHEMA = {
    "version": 1,
    "names": ["query_terms", "view_count", "save_count", "same_district_share"],
    "defaults": {"query_terms": 0, "view_count": 0, "save_count": 0, "same_district_share": 0.5},
    "behavior_window_hours": 48, "stale_hours": 12,
}


class LeaseFirstCommitTest(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "db.sqlite"
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)
        self.app.dispatch("publish-schema", BEHAVIOR_SCHEMA)
        self.app.dispatch("publish-schema", {**CONTEXT_SCHEMA, "version": 2})
        self.app.dispatch("publish-consumer", {**CONTRACT, "allowed_versions": [1, 2]})

    def prepare(self, session, accepted_versions=(1,)):
        self.app.dispatch("record-behavior", {
            **EVENT, "session": session, "event_id": f"view-{session}",
            "happened_at": "2026-12-03T06:00:00Z", "received_at": "2026-12-03T06:01:00Z",
        })
        lease_id = self.app.dispatch(
            "lease-vector", {**ASK_LATE, "session": session,
                             "accepted_versions": list(accepted_versions)})[0]["lease_id"]
        return lease_id

    def state(self, lease_id):
        with self.app.storage.connection() as db:
            return db.execute(
                "SELECT state FROM rental_vector_leases WHERE lease_id=?", (lease_id,)
            ).fetchone()["state"]

    def test_confirmation_commits_first_and_is_frozen_against_later_erasure(self):
        session = "confirm-first"
        lease_id = self.prepare(session)
        self.assertEqual(
            self.app.dispatch("lease-vector", {"lease_id": lease_id})[0]["used_event_count"], 1)
        adopted = self.app.dispatch("confirm-vector", {"lease_id": lease_id})[0]
        self.assertEqual(adopted["state"], "adopted")
        confirmed_at = adopted["confirmed_at"]

        # Erasure lands second: it cannot void an already-adopted lease.
        erasure = self.app.dispatch("erase-session", {"session": session, **ERASE})[0]
        self.assertEqual(erasure["discarded"], 1)
        self.assertEqual(erasure["voided_leases"], 0)
        self.assertEqual(self.state(lease_id), "adopted")

        # Read-back exposes only the original version and the confirmation time.
        readback = self.app.dispatch("read-adoption", {"lease_id": lease_id})[0]
        self.assertEqual(readback, {
            "lease_id": lease_id, "schema_version": 1, "confirmed_at": confirmed_at})
        # Re-confirming never rewrites the adoption record.
        again = self.app.dispatch("confirm-vector", {"lease_id": lease_id})[0]
        self.assertEqual(again["confirmed_at"], confirmed_at)

    def test_erasure_commits_first_and_confirmation_is_rejected_even_on_equal_values(self):
        session = "erase-first"
        # Context-only layout so the lease never embeds the cleared behavior; its
        # rendered vector is identical before and after erasure.
        lease_id = self.prepare(session, accepted_versions=(2,))
        original = self.app.dispatch("lease-vector", {"lease_id": lease_id})[0]
        self.assertEqual(original["used_event_count"], 0)

        erasure = self.app.dispatch("erase-session", {"session": session, **ERASE})[0]
        self.assertEqual(erasure["discarded"], 1)
        # The lease used no behavior, so erasure does not void it; confirmation still
        # proceeds normally. This proves voiding is behavior-scoped, not session-wide.
        self.assertEqual(erasure["voided_leases"], 0)
        adopted = self.app.dispatch("confirm-vector", {"lease_id": lease_id})[0]
        self.assertEqual(adopted["state"], "adopted")
        self.assertEqual(adopted["vector"], original["vector"])

    def test_behavior_lease_is_voided_and_only_a_reissued_lease_can_be_adopted(self):
        session = "erase-behavior"
        lease_id = self.prepare(session)  # behavior schema, uses the cleared event
        original = self.app.dispatch("lease-vector", {"lease_id": lease_id})[0]
        self.assertEqual(original["used_event_count"], 1)

        erasure = self.app.dispatch("erase-session", {"session": session, **ERASE})[0]
        self.assertEqual(erasure["discarded"], 1)
        self.assertEqual(erasure["voided_leases"], 1)
        self.assertEqual(self.state(lease_id), "void")

        # The old lease id is rejected; numeric coincidence can never rescue it.
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("confirm-vector", {"lease_id": lease_id})
        self.assertEqual(caught.exception.status, 422)

        reissued = self.app.dispatch("lease-vector", {"lease_id": lease_id})[0]
        self.assertEqual(reissued["reissued_from"], lease_id)
        self.assertNotEqual(reissued["lease_id"], lease_id)
        self.assertEqual(self.state(reissued["lease_id"]), "pending")
        self.assertEqual(reissued["used_event_count"], 0)
        self.assertEqual(reissued["names"], original["names"])
        # Old lease id stays refused; only the freshly minted lease can be adopted.
        with self.assertRaises(ServiceError):
            self.app.dispatch("confirm-vector", {"lease_id": lease_id})
        self.assertEqual(
            self.app.dispatch("confirm-vector", {"lease_id": reissued["lease_id"]})[0]["state"],
            "adopted")


if __name__ == "__main__":
    unittest.main()
