import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from github_bridge.github import GitHubError
from github_bridge.models import Event, Observation
from github_bridge.rules import labels_match, parse_rules
from github_bridge.service import MAX_NOTIFICATION_CHARS, BridgeService
from github_bridge.settings import Settings, SettingsStore
from github_bridge.storage import Store
from tests.helpers import FakeClient, soon
from tests.test_github import DATE, REPO, commit
from tests.test_service_web import FakeGitHub

NAME = "test-owner/demo"
BASE = f"/repos/{NAME}"
TARGET = "platform:FriendMessage:1"


def event(key, kind="commit", title="fix", **metadata):
    return Event(
        key, NAME, kind, title, "body", f"https://github.com/{NAME}", DATE, (), metadata
    )


def compare(base, *commits):
    return {
        "status": "ahead",
        "base_commit": {"sha": base * 40},
        "total_commits": len(commits),
        "commits": list(commits),
    }


class RuleParsingTests(unittest.TestCase):
    def test_valid_rules_are_normalized_and_cached(self):
        raw = (
            '{"Demo": {"events": ["commits"], "branches": ["dev"], "labels": ["Bug"], '
            '"include_prerelease": false, "digest": ["metadata"]}}'
        )
        rules = parse_rules(raw, "test-owner")
        self.assertEqual(list(rules), [NAME])
        self.assertEqual(rules[NAME]["branches"], ["dev"])
        self.assertEqual(rules[NAME]["digest"], ["metadata"])
        self.assertIs(parse_rules(raw, "test-owner"), rules)

    def test_invalid_rules_are_rejected_with_specific_messages(self):
        cases = {
            "{invalid": "JSON 对象",
            "[]": "JSON 对象",
            '{"other/demo": {}}': "配置账号名下",
            '{"demo": {"events": ["stars"]}}': "不支持的通知类型",
            '{"demo": {"branches": ["*"]}}': "分支名",
            '{"demo": {"branches": ["a..b"]}}': "分支名",
            '{"demo": {"include_prerelease": "yes"}}': "布尔值",
            '{"demo": {"unknown": true}}': "不支持的字段",
            '{"demo": {}, "DEMO": {}}': "重复仓库",
            '{"demo": {"labels": [""]}}': "非空字符串",
            '{"../demo": {}}': "仓库名无效",
            '{"demo": {"digest": ["commits", "nope"]}}': "digest",
        }
        for raw, message in cases.items():
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, message):
                parse_rules(raw, "test-owner")

    def test_label_filter_applies_to_tagged_events_only(self):
        rule = {"labels": ["Bug"]}
        issue = event("a", "issue", labels=["bug", "ui"])
        other = event("b", "issue", labels=["enhancement"])
        commit_event = event("c")
        self.assertTrue(labels_match(issue, rule))
        self.assertFalse(labels_match(other, rule))
        self.assertTrue(labels_match(commit_event, rule))
        self.assertTrue(labels_match(other, {}))


class SettingsRuleTests(unittest.TestCase):
    def test_new_fields_have_safe_defaults_and_are_validated(self):
        defaults = Settings(github_owner="test-owner")
        self.assertFalse(defaults.monitor_actions)
        self.assertFalse(defaults.monitor_pr_reviews)
        self.assertFalse(defaults.digest_enabled)
        self.assertTrue(defaults.include_prerelease)
        self.assertEqual((defaults.digest_hour, defaults.digest_utc_offset), (9, 8))
        self.assertTrue(defaults.monitors(NAME, "commits"))
        self.assertFalse(defaults.monitors(NAME, "actions"))
        for changes in (
            {"digest_hour": 24},
            {"digest_utc_offset": 15},
            {"monitor_actions": "yes"},
            {"repository_rules": '{"demo": {"branches": ["*"]}}'},
            {"repository_rules": 3},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                Settings(github_owner="test-owner", **changes).validate()

    def test_repo_rule_overrides_defaults_per_type(self):
        settings = Settings(
            github_owner="test-owner",
            monitor_commits=False,
            monitor_actions=True,
            repository_rules='{"demo": {"events": ["commits", "pr_reviews"]}}',
        )
        self.assertTrue(settings.monitors(NAME, "commits"))
        self.assertFalse(settings.monitors(NAME, "comments"))
        self.assertTrue(settings.monitors(NAME, "reviews"))
        self.assertFalse(settings.monitors(NAME, "actions"))
        self.assertTrue(settings.monitors("test-owner/other", "actions"))
        self.assertFalse(settings.monitors("test-owner/other", "commits"))

    def test_saved_settings_without_new_fields_keep_previous_behaviour(self):
        new_fields = {
            "monitor_actions",
            "monitor_pr_reviews",
            "include_prerelease",
            "repository_rules",
            "digest_enabled",
            "digest_hour",
            "digest_utc_offset",
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = SettingsStore(root)
            saved = {
                key: value
                for key, value in vars(store.value).items()
                if key not in new_fields
            }
            store.path.write_text(
                json.dumps(saved, ensure_ascii=False), encoding="utf-8"
            )
            restored = SettingsStore(root)
            self.assertFalse(restored.value.monitor_actions)
            self.assertFalse(restored.value.digest_enabled)
            self.assertEqual(restored.value.repository_rules, "")
            restored.update({"digest_enabled": True, "repository_rules": "{}"})
            self.assertTrue(SettingsStore(root).value.digest_enabled)


class RuleCollectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.routes = {
            "/repositories/1": dict(REPO),
            f"{BASE}/commits": [commit("a")],
            f"{BASE}/releases": [],
            f"{BASE}/pulls": [],
            f"{BASE}/pulls/comments": [],
            f"{BASE}/actions/runs": [],
            f"{BASE}/issues": [],
            f"{BASE}/issues/events": [],
            f"{BASE}/issues/comments": [],
        }

    def client(self, rules="", **overrides):
        client = FakeClient(
            Settings(
                github_owner="test-owner",
                github_token="unit-test-secret",
                repository_rules=rules,
                **overrides,
            ),
            self.routes,
        )
        self.addAsyncCleanup(client.close)
        return client

    async def test_new_sources_stay_off_until_enabled(self):
        client = self.client()
        result = await client.observe(dict(REPO), None)
        sources = result.snapshot["sources"]
        self.assertEqual(sources["actions"], {"enabled": False})
        self.assertEqual(sources["reviews"], {"enabled": False})
        self.assertFalse(
            any(
                "/actions/" in p or p.endswith("/pulls/comments")
                for p in client.paths()
            )
        )
        client = self.client(monitor_actions=True, monitor_pr_reviews=True)
        result = await client.observe(dict(REPO), None)
        self.assertTrue(result.snapshot["sources"]["actions"]["enabled"])
        self.assertTrue(result.snapshot["sources"]["reviews"]["enabled"])
        self.assertIn(f"{BASE}/actions/runs", client.paths())
        self.assertIn(f"{BASE}/pulls", client.paths())
        self.assertIn(f"{BASE}/pulls/comments", client.paths())

    async def test_repo_rule_replaces_global_switches_and_skips_requests(self):
        client = self.client('{"demo": {"events": ["commits"]}}')
        result = await client.observe(dict(REPO), None)
        sources = result.snapshot["sources"]
        self.assertTrue(sources["commits"]["enabled"])
        for name in (
            "releases",
            "pulls",
            "issues",
            "issue_events",
            "comments",
            "actions",
            "reviews",
        ):
            self.assertEqual(sources[name], {"enabled": False}, name)
        self.assertEqual(sources["metadata"], {"enabled": False})
        self.assertEqual(client.paths(), ["/repositories/1", f"{BASE}/commits"])

    async def test_branch_rule_keeps_a_cursor_per_branch_and_dedupes_shared_commits(
        self,
    ):
        heads = {"main": [commit("a")], "dev": [commit("c")]}
        self.routes[f"{BASE}/commits"] = lambda query: heads[query["sha"][0]]
        self.routes[f"{BASE}/compare/{'a' * 40}...{'b' * 40}"] = compare(
            "a", commit("b", ["a"])
        )
        self.routes[f"{BASE}/compare/{'c' * 40}...{'b' * 40}"] = compare(
            "c", commit("b", ["a"])
        )
        client = self.client(
            '{"demo": {"events": ["commits"], "branches": ["main", "dev"]}}'
        )
        first = await client.observe(dict(REPO), None)
        self.assertEqual(first.events, [])
        self.assertEqual(
            first.snapshot["sources"]["commits"],
            {
                "enabled": True,
                "branch": None,
                "head": None,
                "branches": {"main": "a" * 40, "dev": "c" * 40},
            },
        )
        # 两个分支都前进到同一提交：只产生一条通知，两个游标各自更新。
        heads.update(main=[commit("b", ["a"])], dev=[commit("b", ["a"])])
        second = await client.observe(dict(REPO), first.snapshot)
        self.assertEqual(
            [item.key for item in second.events], ["github:1:commit:" + "b" * 40]
        )
        self.assertEqual(
            second.snapshot["sources"]["commits"]["branches"],
            {"main": "b" * 40, "dev": "b" * 40},
        )
        self.routes[f"{BASE}/compare/{'b' * 40}...{'d' * 40}"] = compare(
            "b", commit("d", ["b"])
        )
        heads["dev"] = [commit("d", ["b"])]
        third = await client.observe(dict(REPO), second.snapshot)
        self.assertEqual([item.title for item in third.events], ["修复 d"])
        self.assertEqual(
            third.snapshot["sources"]["commits"]["branches"]["dev"], "d" * 40
        )

    async def test_default_branch_cursor_is_reused_when_branch_rule_is_added(self):
        self.routes[f"{BASE}/compare/{'a' * 40}...{'b' * 40}"] = compare(
            "a", commit("b", ["a"])
        )
        client = self.client()
        first = await client.observe(dict(REPO), None)
        self.assertEqual(
            first.snapshot["sources"]["commits"],
            {"enabled": True, "branch": "main", "head": "a" * 40},
        )
        client.settings.repository_rules = '{"demo": {"branches": ["main"]}}'
        self.routes[f"{BASE}/commits"] = [commit("b", ["a"])]
        second = await client.observe(dict(REPO), first.snapshot)
        self.assertEqual(
            [item.key for item in second.events], ["github:1:commit:" + "b" * 40]
        )
        client.settings.repository_rules = ""
        third = await client.observe(dict(REPO), second.snapshot)
        # 回到默认分支模式时静音建立基线，不重复通知。
        self.assertEqual(third.events, [])
        self.assertEqual(third.snapshot["sources"]["commits"]["head"], "b" * 40)

    async def test_missing_rule_branch_is_reported_without_failing_the_repo(self):
        self.routes[f"{BASE}/commits"] = lambda query: (
            GitHubError("not found", status=404)
            if query["sha"][0] == "nope"
            else [commit("a")]
        )
        client = self.client(
            '{"demo": {"events": ["commits"], "branches": ["main", "nope"]}}'
        )
        result = await client.observe(dict(REPO), None)
        self.assertIsNone(result.snapshot["sources"]["commits"]["branches"]["nope"])
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("nope", result.warnings[0])
        # 默认分支读不到时仍然报错，不改变原有行为。
        client = self.client()
        client.routes[f"{BASE}/commits"] = GitHubError("not found", status=404)
        with self.assertRaises(GitHubError):
            await client.observe(dict(REPO), None)

    async def test_prerelease_switch_hides_pre_releases_but_keeps_them_in_baseline(
        self,
    ):
        releases = []
        self.routes[f"{BASE}/releases"] = lambda query: copy.deepcopy(releases)
        pre = {
            "id": 10,
            "published_at": DATE,
            "draft": False,
            "prerelease": True,
            "name": "v2-beta",
        }
        for rules, overrides, expected in (
            ('{"demo": {"events": ["releases"], "include_prerelease": false}}', {}, []),
            ('{"demo": {"events": ["releases"]}}', {"include_prerelease": False}, []),
            (
                '{"demo": {"events": ["releases"], "include_prerelease": true}}',
                {},
                ["预发布"],
            ),
            ('{"demo": {"events": ["releases"]}}', {}, ["预发布"]),
        ):
            with self.subTest(rules=rules, overrides=overrides):
                releases[:] = []
                client = self.client(rules, **overrides)
                first = await client.observe(dict(REPO), None)
                releases[:] = [pre]
                second = await client.observe(dict(REPO), first.snapshot)
                self.assertEqual(
                    [item.title.split(" ")[0] for item in second.events], expected
                )
                self.assertIn(
                    f"10:{DATE}", second.snapshot["sources"]["releases"]["published"]
                )

    async def test_label_rule_filters_issue_events_but_keeps_other_types(self):
        issues = []
        self.routes[f"{BASE}/issues"] = lambda query: copy.deepcopy(issues)
        client = self.client('{"demo": {"events": ["issues"], "labels": ["bug"]}}')
        first = await client.observe(dict(REPO), None)
        for labels, expected in (
            ([{"name": "enhancement"}], 0),
            ([{"name": "BUG"}], 1),
        ):
            issues[:] = [
                {
                    "id": 20,
                    "number": 1,
                    "created_at": soon(),
                    "title": "crash",
                    "body": "",
                    "labels": labels,
                }
            ]
            result = await client.observe(dict(REPO), first.snapshot)
            self.assertEqual(len(result.events), expected)
            self.assertEqual(result.snapshot["sources"]["issues"]["high_id"], 20)

    async def test_pr_discussion_comments_follow_the_review_switch(self):
        comments = [
            {
                "id": 30,
                "created_at": soon(),
                "body": "looks good",
                "issue_url": f"https://api.github.com/repos/{NAME}/issues/7",
                "user": {"login": "bob"},
            }
        ]
        self.routes[f"{BASE}/issues/7"] = {
            "number": 7,
            "title": "add feature",
            "pull_request": {"url": "x"},
            "labels": [{"name": "bug"}],
        }
        self.routes[f"{BASE}/issues/comments"] = lambda query: (
            copy.deepcopy(comments) if "since" in query else []
        )
        on = self.client(monitor_issues=False, monitor_pr_reviews=True)
        first = await on.observe(dict(REPO), None)
        result = await on.observe(dict(REPO), first.snapshot)
        self.assertEqual([item.kind for item in result.events], ["pull-comment"])
        self.assertEqual(result.events[0].key, "github:1:pull-comment:30")
        self.assertEqual(result.events[0].metadata["labels"], ["bug"])
        off = self.client()
        first = await off.observe(dict(REPO), None)
        result = await off.observe(dict(REPO), first.snapshot)
        self.assertEqual(result.events, [])


class DigestStorageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "bridge.sqlite3")
        self.repo = {"id": 1, "full_name": NAME, "private": False}

    async def asyncTearDown(self):
        self.store.close()
        self.temp.cleanup()

    async def test_digest_events_wait_outside_the_normal_queue(self):
        self.store.discover("test-owner", [self.repo])
        queued = self.store.record(
            "test-owner",
            TARGET,
            self.repo,
            Observation({}, [event("one"), event("two", "metadata")]),
            digest=lambda item: item.kind == "commit",
        )
        self.assertEqual(queued, 2)
        self.assertEqual(
            [item["kind"] for item in self.store.queue("test-owner", TARGET, 10)],
            ["metadata"],
        )
        digest = self.store.digest_events("test-owner", TARGET, 10)
        self.assertEqual([item["kind"] for item in digest], ["commit"])
        self.assertEqual(self.store.counts("test-owner")["digest"], 1)
        event_id = digest[0]["id"]
        self.assertEqual(self.store.mark_sending_many([event_id]), 1)
        self.assertEqual(self.store.mark_sent_many([event_id]), 1)
        pending = event("three")
        self.store.record(
            "test-owner",
            TARGET,
            self.repo,
            Observation({}, [pending]),
            digest=lambda _: True,
        )
        self.assertEqual(self.store.release_digest("test-owner"), 1)
        # “two”未命中日报规则，一直是普通待发；“three”由暂存恢复为待发。
        self.assertEqual(len(self.store.queue("test-owner", TARGET, 10)), 2)


class DigestServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.settings = SettingsStore(
            self.root,
            {
                "github_owner": "test-owner",
                "github_token": "unit-test-secret",
                "target_umo": TARGET,
                "enabled": True,
                "digest_enabled": True,
                "repository_rules": '{"demo": {"digest": ["commits"]}}',
            },
        )
        self.store = Store(self.root / "bridge.sqlite3")
        self.sent = []

        async def sender(target, content):
            self.sent.append(content)

        self.service = BridgeService(self.settings, self.store, sender, FakeGitHub)

    async def asyncTearDown(self):
        await self.service.close()
        self.temp.cleanup()

    async def test_digest_waits_for_its_time_then_sends_once_per_day(self):
        with patch.object(BridgeService, "_digest_day", staticmethod(lambda cfg: None)):
            await self.service.check()
            await self.service.check()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.store.counts("test-owner")["digest"], 1)
        with patch.object(
            BridgeService, "_digest_day", staticmethod(lambda cfg: "2026-12-13")
        ):
            await self.service.check()
            await self.service.check()
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0].startswith("GitHub 日报 · 2026-12-13（1 条）"))
        self.assertIn("[提交] test-owner/demo · fix", self.sent[0])
        self.assertEqual(self.store.counts("test-owner")["sent"], 1)
        self.assertEqual(self.store.meta("last_digest"), "2026-12-13")

    async def test_disabling_digest_releases_waiting_events(self):
        with patch.object(BridgeService, "_digest_day", staticmethod(lambda cfg: None)):
            await self.service.check()
            await self.service.check()
        await self.service.update_settings({"digest_enabled": False})
        self.assertEqual(self.store.counts("test-owner")["digest"], 0)
        await self.service.check()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("[GitHub · 代码提交]", self.sent[0])

    async def test_large_digest_is_split_with_heading_on_first_message_only(self):
        self.service.client.observe = AsyncMock(return_value=Observation({}, []))
        repo = {"id": 1, "full_name": NAME}
        self.store.record(
            "test-owner",
            TARGET,
            repo,
            Observation(
                {}, [event(f"d{index}", title="t" * 110) for index in range(60)]
            ),
            digest=lambda item: True,
        )
        with patch.object(
            BridgeService, "_digest_day", staticmethod(lambda cfg: "2026-12-13")
        ):
            await self.service.check()
        self.assertGreater(len(self.sent), 1)
        self.assertTrue(self.sent[0].startswith("GitHub 日报 · 2026-12-13（60 条）"))
        self.assertTrue(
            all(not text.startswith("GitHub 日报") for text in self.sent[1:])
        )
        self.assertTrue(all(len(text) <= MAX_NOTIFICATION_CHARS for text in self.sent))
        self.assertEqual(self.store.counts("test-owner")["sent"], 60)

    def test_digest_day_follows_configured_local_hour(self):
        local = datetime.now(timezone.utc) + timedelta(hours=8)
        always = Settings(digest_hour=0, digest_utc_offset=8)
        self.assertEqual(BridgeService._digest_day(always), local.date().isoformat())
        late = Settings(digest_hour=(local.hour + 1) % 24, digest_utc_offset=8)
        if local.hour != 23:
            self.assertIsNone(BridgeService._digest_day(late))
