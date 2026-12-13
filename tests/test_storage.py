import sqlite3
import tempfile
import unittest
from pathlib import Path

from github_bridge.models import Event, Observation
from github_bridge.settings import Settings, SettingsStore
from github_bridge.storage import Store


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "bridge.sqlite3"
        self.store = Store(self.path)
        self.repo = {"id": 1, "full_name": "owner/demo", "private": False}
        self.target = "platform:FriendMessage:1"
        self.store.discover("owner", [self.repo])

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def event(self, key="commit:abc", **kw):
        return Event(
            key,
            "owner/demo",
            "commit",
            "提交",
            "详情",
            "https://github.com/owner/demo",
            "2026-11-16T00:00:00Z",
            **kw,
        )

    def test_baseline_snapshot_and_dedup_persist_after_restart(self):
        self.store.record("owner", self.target, self.repo, Observation({"head": "old"}))
        self.assertEqual(self.store.queue("owner", self.target, 5), [])
        observation = Observation({"head": "new"}, [self.event()])
        self.assertEqual(
            self.store.record("owner", self.target, self.repo, observation), 1
        )
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(
            self.store.record("owner", self.target, self.repo, observation), 0
        )
        self.assertEqual(self.store.snapshot("owner", 1)["head"], "new")
        self.assertEqual(len(self.store.queue("owner", self.target, 5)), 1)

    def test_outbox_and_snapshot_are_atomic(self):
        self.store.record("owner", self.target, self.repo, Observation({"head": "old"}))
        with self.assertRaises(TypeError):
            self.store.record(
                "owner",
                self.target,
                self.repo,
                Observation({"invalid": object()}, [self.event()]),
            )
        self.assertEqual(self.store.snapshot("owner", 1), {"head": "old"})
        self.assertEqual(self.store.queue("owner", self.target, 5), [])

    def test_only_current_target_and_owner_can_send(self):
        self.store.record(
            "owner", self.target, self.repo, Observation({}, [self.event()])
        )
        self.assertEqual(self.store.queue("other", self.target, 5), [])
        self.assertEqual(self.store.queue("owner", "platform:FriendMessage:2", 5), [])

    def test_batch_status_updates_are_atomic_and_deduplicate_ids(self):
        self.store.record(
            "owner",
            self.target,
            self.repo,
            Observation({}, [self.event("one"), self.event("two")]),
        )
        ids = [row["id"] for row in self.store.queue("owner", self.target, 5)]
        self.assertEqual(self.store.mark_sending_many([ids[0], ids[1], ids[0]]), 2)
        self.assertEqual(self.store.mark_sent_many(ids), 2)
        events = self.store.events("owner", "sent")
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["sent_at"], events[1]["sent_at"])

    def test_batch_update_rolls_back_on_trigger_failure(self):
        self.store.record(
            "owner",
            self.target,
            self.repo,
            Observation({}, [self.event("one"), self.event("two")]),
        )
        ids = [row["id"] for row in self.store.queue("owner", self.target, 5)]
        self.store.db.execute(
            f"""
            CREATE TRIGGER fail_second_sending BEFORE UPDATE OF status ON events
            WHEN NEW.id={ids[1]} AND NEW.status='sending'
            BEGIN SELECT RAISE(ABORT, 'injected batch failure'); END
            """
        )
        self.store.db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.mark_sending_many(ids)
        statuses = [event["status"] for event in self.store.events("owner")]
        self.assertEqual(statuses, ["pending", "pending"])
        self.assertEqual(
            [event["attempts"] for event in self.store.events("owner")], [0, 0]
        )

    def test_batch_failed_uses_each_attempt_count_and_unknown_requires_manual_retry(
        self,
    ):
        self.store.record(
            "owner",
            self.target,
            self.repo,
            Observation({}, [self.event("one"), self.event("two")]),
        )
        ids = [row["id"] for row in self.store.queue("owner", self.target, 5)]
        self.store.mark_sending_many(ids)
        self.assertEqual(self.store.mark_failed_many(ids, "offline"), 2)
        with self.assertRaises(ValueError):
            self.store.mark_sending_many([ids[0], 0])
        self.store.retry("owner", self.target)
        self.store.mark_sending_many(ids)
        self.assertEqual(self.store.mark_unknown_many(ids, "unknown"), 2)
        self.assertEqual(self.store.queue("owner", self.target, 5), [])
        self.assertEqual(self.store.retry("owner", self.target), 2)

    def test_failure_backoff_manual_retry_and_interrupted_delivery(self):
        self.store.record(
            "owner", self.target, self.repo, Observation({}, [self.event()])
        )
        event_id = self.store.queue("owner", self.target, 5)[0]["id"]
        self.store.mark_sending(event_id)
        self.store.mark_failed(event_id, "offline")
        self.assertEqual(self.store.queue("owner", self.target, 5), [])
        self.assertEqual(self.store.retry("owner", self.target), 1)
        self.store.mark_sending(event_id)
        self.assertEqual(self.store.recover_interrupted(), 1)
        self.assertEqual(self.store.queue("owner", self.target, 5), [])
        self.store.retry("owner", self.target, event_id)
        self.store.mark_sending(event_id)
        self.store.mark_sent(event_id)
        self.assertEqual(self.store.retry("owner", self.target), 0)
        self.assertEqual(self.store.counts("owner")["sent"], 1)

    def test_legacy_alias_suppresses_future_duplicates(self):
        self.store.import_records("owner", self.target, ["owner/demo:abc"], [])
        event = self.event(legacy_keys=("owner/demo:abc",))
        self.assertEqual(
            self.store.record(
                "owner", self.target, self.repo, Observation({}, [event])
            ),
            0,
        )

    def test_reset_baseline_keeps_outbox_and_is_owner_scoped(self):
        self.store.record(
            "owner",
            self.target,
            self.repo,
            Observation({"head": "old"}, [self.event()]),
        )
        self.assertFalse(self.store.reset_snapshot("other", "owner/demo"))
        self.assertTrue(self.store.reset_snapshot("owner", "owner/demo"))
        self.assertIsNone(self.store.snapshot("owner", 1))
        self.assertEqual(len(self.store.queue("owner", self.target, 5)), 1)

    def test_counts_only_active_repos_without_loading_payloads(self):
        self.store.discover("other", [{"id": 1, "full_name": "other/demo"}])
        self.store.discover("owner", [{"id": 2, "full_name": "owner/new"}])
        # 统计只需要 owner 和 active，不必读取或解析仓库详情。
        with self.store.db:
            self.store.db.execute("UPDATE repositories SET payload='invalid'")
        self.assertEqual(self.store.counts("owner")["repositories"], 1)
        self.assertEqual(self.store.counts("other")["repositories"], 1)
        self.assertEqual(self.store.counts("missing")["repositories"], 0)

    def test_expired_poll_cannot_renew_or_claim_queued_events(self):
        self.store.record(
            "owner", self.target, self.repo, Observation({}, [self.event()])
        )
        event_id = self.store.queue("owner", self.target, 1)[0]["id"]
        self.assertTrue(self.store.acquire("old", ttl=0))
        with self.assertRaisesRegex(RuntimeError, "轮询锁"):
            self.store.renew("old", 180)
        with self.assertRaisesRegex(RuntimeError, "轮询锁"):
            self.store.mark_sending(event_id)
        self.assertFalse(self.store.db.in_transaction)
        self.assertEqual(self.store.queue("owner", self.target, 1)[0]["attempts"], 0)

    def test_cross_instance_lease(self):
        other = Store(self.path)
        try:
            self.assertTrue(self.store.acquire("a"))
            self.assertFalse(other.acquire("b"))
            self.store.release("a")
            self.assertTrue(other.acquire("b"))
        finally:
            other.close()

    def test_rename_preserves_snapshot_and_absent_repos_are_inactive(self):
        self.store.record("owner", self.target, self.repo, Observation({"head": "abc"}))
        self.store.discover("owner", [{"id": 1, "full_name": "owner/new"}])
        self.assertEqual(self.store.snapshot("owner", 1)["head"], "abc")
        self.assertEqual(self.store.repositories("owner")[0]["full_name"], "owner/new")
        self.store.discover("owner", [])
        self.assertEqual(self.store.repositories("owner"), [])


class SettingsTests(unittest.TestCase):
    def test_target_can_only_be_private_and_bool_is_not_integer(self):
        with self.assertRaises(ValueError):
            Settings(target_umo="platform:GroupMessage:123").validate()
        with self.assertRaises(ValueError):
            Settings(max_push_per_cycle=True).validate()

    def test_repo_allowlist_is_owner_scoped(self):
        settings = Settings(
            github_owner="test-owner", issue_repositories="demo-app,plugin-*"
        )
        self.assertTrue(settings.allows_issue("test-owner/demo-app"))
        self.assertTrue(settings.allows_issue("test-owner/plugin-example"))
        self.assertFalse(settings.allows_issue("evil/demo-app"))
        self.assertFalse(settings.allows_issue("test-owner/other-repo"))

    def test_token_is_write_only_and_enable_requires_explicit_private_target(self):
        with tempfile.TemporaryDirectory() as temp:
            store = SettingsStore(Path(temp))
            store.update(
                {"github_owner": "test-owner", "github_token": "sample-secret"}
            )
            self.assertEqual(store.value.target_umo, "")
            self.assertNotIn("sample-secret", str(store.value.public()))
            with self.assertRaises(ValueError):
                store.update({"enabled": True})
            store.update({"target_umo": "platform:FriendMessage:123", "enabled": True})
            self.assertEqual(store.value.target_umo, "platform:FriendMessage:123")
            with self.assertRaises(ValueError):
                store.update({"clear_token": True})
