from service.domain import leasing, workflow

from tests.test_context import ASK, CONTRACT, EVENT, SCHEMA, Store


def lease_request(session="r157"):
    return {**ASK, "session": session}


class LeasingTest(Store):
    def lease(self, **extras):
        return workflow.ACTIONS["lease-vector"](self.db, {**lease_request(), **extras})

    def test_lease_then_confirm_adopts_snapshot_for_ranking(self):
        self.record()
        leased = self.lease()
        self.assertEqual(leased["state"], "pending")
        self.assertEqual(leased["vector"], [3, 1, 0, 1.0])
        self.assertEqual(leased["used_event_count"], 1)
        self.assertIsNone(leased["confirmed_at"])
        confirmed = workflow.ACTIONS["confirm-vector"](self.db, {"lease_id": leased["lease_id"]})
        self.assertEqual(confirmed["state"], "adopted")
        self.assertEqual(confirmed["vector"], leased["vector"])
        self.assertTrue(confirmed["confirmed_at"])
        readback = workflow.ACTIONS["read-adoption"](self.db, {"lease_id": leased["lease_id"]})
        self.assertEqual(readback, {
            "lease_id": leased["lease_id"],
            "schema_version": 1,
            "confirmed_at": confirmed["confirmed_at"],
        })

    def test_pending_lease_replay_returns_same_lease(self):
        self.record()
        first = self.lease()
        again = workflow.ACTIONS["lease-vector"](self.db, {"lease_id": first["lease_id"]})
        self.assertEqual(again["lease_id"], first["lease_id"])
        self.assertEqual(again["state"], "pending")

    def test_erasure_voids_pending_lease_that_used_cleared_behavior(self):
        self.record()
        leased = self.lease()
        result = workflow.ACTIONS["erase-session"](
            self.db, {"session": "r157", "cutoff": "2026-12-02T18:00:00Z"})
        self.assertEqual(result["voided_leases"], 1)
        with self.assertRaisesRegex(ValueError, "voided"):
            workflow.ACTIONS["confirm-vector"](self.db, {"lease_id": leased["lease_id"]})
        entry = leasing.fetch_lease(self.db, leased["lease_id"])
        self.assertEqual(entry["state"], "void")

    def test_void_lease_is_rejected_even_when_recomputed_values_match(self):
        # Context-only features make the reissued vector numerically identical, yet the
        # old lease must still be refused because it was produced from cleared behavior.
        self.record()
        leased = self.lease()
        workflow.ACTIONS["erase-session"](
            self.db, {"session": "r157", "cutoff": "2026-12-02T18:00:00Z"})
        reissued = workflow.ACTIONS["lease-vector"](self.db, {"lease_id": leased["lease_id"]})
        self.assertEqual(reissued["reissued_from"], leased["lease_id"])
        self.assertNotEqual(reissued["lease_id"], leased["lease_id"])
        self.assertEqual(reissued["state"], "pending")
        self.assertEqual(reissued["used_event_count"], 0)
        with self.assertRaisesRegex(ValueError, "voided"):
            workflow.ACTIONS["confirm-vector"](self.db, {"lease_id": leased["lease_id"]})

    def test_retry_reissues_with_remaining_behavior_under_current_protocol(self):
        # The original request already accepts v2; the current protocol steers the
        # reissue to v2 after it is published, while the observation point is unchanged.
        request = {**lease_request(), "accepted_versions": [2, 1]}
        self.record()
        self.record(event_id="save-157", kind="save",
                    happened_at="2026-12-02T16:20:00Z", received_at="2026-12-02T16:22:00Z")
        leased = workflow.ACTIONS["lease-vector"](self.db, request)
        self.assertEqual(leasing.fetch_lease(self.db, leased["lease_id"])["state"], "pending")
        from service.domain import registry
        registry.publish(self.db, {
            "version": 2, "names": ["query_terms", "view_count"],
            "defaults": {"query_terms": 0, "view_count": 0},
            "behavior_window_hours": 48, "stale_hours": 12,
        })
        workflow.ACTIONS["erase-session"](
            self.db, {"session": "r157", "cutoff": "2026-12-02T16:30:00Z"})
        reissued = workflow.ACTIONS["lease-vector"](self.db, {"lease_id": leased["lease_id"]})
        self.assertEqual(reissued["schema_version"], 2)
        self.assertEqual(reissued["names"], ["query_terms", "view_count"])
        self.assertEqual(reissued["vector"], [3, 0])

    def test_other_pending_lease_in_same_session_still_adoptable_without_cleared_behavior(self):
        leased = self.lease()  # cold-start lease: no behavior events used
        self.record()
        other = self.lease()
        self.assertEqual(other["used_event_count"], 1)
        result = workflow.ACTIONS["erase-session"](
            self.db, {"session": "r157", "cutoff": "2026-12-02T18:00:00Z"})
        self.assertEqual(result["voided_leases"], 1)
        adopted = workflow.ACTIONS["confirm-vector"](self.db, {"lease_id": leased["lease_id"]})
        self.assertEqual(adopted["state"], "adopted")
        with self.assertRaisesRegex(ValueError, "voided"):
            workflow.ACTIONS["confirm-vector"](self.db, {"lease_id": other["lease_id"]})

    def test_adopted_lease_survives_erasure_and_readback_never_changes(self):
        self.record()
        leased = self.lease()
        adopted = workflow.ACTIONS["confirm-vector"](self.db, {"lease_id": leased["lease_id"]})
        result = workflow.ACTIONS["erase-session"](
            self.db, {"session": "r157", "cutoff": "2026-12-02T18:00:00Z"})
        self.assertEqual(result["voided_leases"], 0)
        readback = workflow.ACTIONS["read-adoption"](self.db, {"lease_id": leased["lease_id"]})
        self.assertEqual(readback["confirmed_at"], adopted["confirmed_at"])
        self.assertEqual(readback["schema_version"], 1)
        # Retrying the adopted lease returns the same adoption rather than reissuing.
        retry = workflow.ACTIONS["lease-vector"](self.db, {"lease_id": leased["lease_id"]})
        self.assertEqual(retry["lease_id"], leased["lease_id"])
        self.assertEqual(retry["state"], "adopted")

    def test_confirm_retry_does_not_rewrite_adoption_record(self):
        self.record()
        leased = self.lease()
        first = workflow.ACTIONS["confirm-vector"](self.db, {"lease_id": leased["lease_id"]})
        second = workflow.ACTIONS["confirm-vector"](self.db, {"lease_id": leased["lease_id"]})
        self.assertEqual(second["lease_id"], first["lease_id"])
        self.assertEqual(second["confirmed_at"], first["confirmed_at"])

    def test_readback_requires_adoption(self):
        leased = self.lease()
        with self.assertRaisesRegex(ValueError, "no adopted vector"):
            workflow.ACTIONS["read-adoption"](self.db, {"lease_id": leased["lease_id"]})
        with self.assertRaisesRegex(ValueError, "unknown vector lease"):
            workflow.ACTIONS["read-adoption"](self.db, {"lease_id": "lease-missing"})

    def test_erasure_in_other_session_leaves_lease_intact(self):
        self.record()
        leased = self.lease()
        self.record(event_id="other-view", session="r158")
        workflow.ACTIONS["erase-session"](
            self.db, {"session": "r158", "cutoff": "2026-12-02T18:00:00Z"})
        self.assertEqual(leasing.fetch_lease(self.db, leased["lease_id"])["state"], "pending")
        self.assertEqual(
            workflow.ACTIONS["confirm-vector"](self.db, {"lease_id": leased["lease_id"]})["state"],
            "adopted")

    def test_lease_status_lists_lifecycle(self):
        first = self.lease()
        second = self.lease()
        workflow.ACTIONS["confirm-vector"](self.db, {"lease_id": first["lease_id"]})
        report = workflow.ACTIONS["lease-status"](self.db, {"session": "r157"})
        self.assertEqual([row["lease_id"] for row in report["leases"]],
                         [first["lease_id"], second["lease_id"]])
        self.assertEqual([row["state"] for row in report["leases"]], ["adopted", "pending"])
