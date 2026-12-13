import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from github_bridge.activities import ActivityCollector
from github_bridge.github import GitHubError
from github_bridge.service import BridgeService
from github_bridge.settings import Settings, SettingsStore
from github_bridge.storage import Store
from tests.helpers import SAMPLED, FakeClient
from tests.test_github import DATE, REPO
from tests.test_service_web import FakeGitHub

NAME = "test-owner/demo"
BASE = f"/repos/{NAME}"
RUNS = f"{BASE}/actions/runs"
REVIEWS = f"{BASE}/pulls/1/reviews"
TOUCHED = "2026-11-16T08:11:00Z"
TOUCHED_AGAIN = "2026-11-16T08:12:00Z"


def run(
    identity,
    conclusion="success",
    attempt=1,
    branch="main",
    workflow="CI",
    workflow_id=100,
):
    return {
        "id": identity,
        "run_attempt": attempt,
        "workflow_id": workflow_id,
        "head_branch": branch,
        "name": workflow,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "event": "push",
        "actor": {"login": "octocat"},
        "head_sha": "a" * 40,
        "created_at": DATE,
        "updated_at": DATE,
        "html_url": f"https://untrusted.example/{identity}",
    }


def review(identity, state="APPROVED", login="alice"):
    return {
        "id": identity,
        "state": state,
        "body": "please fix" if state == "CHANGES_REQUESTED" else "",
        "user": {"login": login},
        "submitted_at": DATE,
    }


def pull(number, updated=SAMPLED):
    return {
        "number": number,
        "title": "Add feature",
        "updated_at": updated,
        "labels": [{"name": "bug"}],
    }


def inline(identity, number=1):
    return {
        "id": identity,
        "body": "typo here",
        "created_at": DATE,
        "user": {"login": "bob"},
        "pull_request_url": f"https://api.github.com/repos/{NAME}/pulls/{number}",
        "html_url": "https://untrusted.example/comment",
    }


class ActionTests(unittest.IsolatedAsyncioTestCase):
    def collector(self, runs):
        self.runs = runs
        client = FakeClient(
            Settings(github_owner="test-owner", github_token="unit-test-secret"),
            {RUNS: lambda query: self.runs},
        )
        self.addAsyncCleanup(client.close)
        return ActivityCollector(client), client

    @staticmethod
    def polled(client, item):
        client.routes[f"{RUNS}/{item['id']}"] = item

    async def test_first_observation_is_silent_and_success_is_never_reported(self):
        collector, client = self.collector([run(1, "failure")])
        state, events = await collector.actions(dict(REPO), None, SAMPLED)
        self.assertEqual((events, state["high_id"], state["tracked"]), ([], 1, []))
        self.assertEqual(client.calls[0][2]["created"], [">=2026-11-16T08:09:00Z"])
        self.runs = [run(1, "failure"), run(2, None)]
        state, events = await collector.actions(dict(REPO), state, SAMPLED)
        self.assertEqual((events, state["high_id"]), ([], 2))
        self.assertEqual([item["id"] for item in state["tracked"]], [2])
        self.assertEqual(client.calls[-1][2]["created"], [f">={state['since']}"])
        # 运行结束后移出新建窗口：逐条轮询得到结果，未失败过的运行保持静音。
        self.runs = [run(1, "failure")]
        self.polled(client, run(2))
        state, events = await collector.actions(dict(REPO), state, SAMPLED)
        self.assertEqual((events, state["tracked"]), ([], []))

    async def test_new_failure_is_reported_once_and_recovery_closes_it(self):
        collector, client = self.collector([run(1, "failure")])
        state, _ = await collector.actions(dict(REPO), None, SAMPLED)
        self.runs = [run(1, "failure"), run(2, "failure", branch="dev")]
        state, events = await collector.actions(dict(REPO), state, SAMPLED)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "workflow")
        self.assertEqual(events[0].title, "CI 失败：dev · CI")
        self.assertEqual(
            events[0].body,
            "结果：failure（第 1 次运行）\n工作流：CI\n分支：dev · 触发：push"
            " · 执行人：octocat\n提交：aaaaaaaaaaaa",
        )
        # 链接固定指向 GitHub 的仓库运行页，不采用响应里给出的地址。
        self.assertEqual(events[0].url, f"https://github.com/{NAME}/actions/runs/2")
        self.assertEqual(events[0].metadata["action"], "failure")
        # 其他分支成功不算恢复；同一次失败在后续轮询中不重复通知。
        self.polled(client, run(2, "failure", branch="dev"))
        self.runs = [
            run(1, "failure"),
            run(2, "failure", branch="dev"),
            run(3, "success", branch="main"),
        ]
        state, events = await collector.actions(dict(REPO), state, SAMPLED)
        self.assertEqual((events, state["tracked"][0]["notified"]), ([], "2:1"))
        self.runs = [run(1, "failure"), run(4, "success", branch="dev")]
        state, events = await collector.actions(dict(REPO), state, SAMPLED)
        self.assertEqual([item.title for item in events], ["CI 已恢复：dev · CI"])
        self.assertEqual(events[0].key, "github:1:workflow-recovery:4:1")
        self.assertEqual(state["tracked"], [])

    async def test_in_progress_run_is_tracked_until_it_finishes(self):
        collector, client = self.collector([run(1, None)])
        state, events = await collector.actions(dict(REPO), None, SAMPLED)
        self.assertEqual((events, state["tracked"]), ([], []))
        self.runs = [run(1, None), run(2, None)]
        state, events = await collector.actions(dict(REPO), state, SAMPLED)
        self.assertEqual((events, state["high_id"]), ([], 2))
        self.polled(client, run(2, "failure"))
        state, events = await collector.actions(dict(REPO), state, SAMPLED)
        self.assertEqual([item.title for item in events], ["CI 失败：main · CI"])
        state, events = await collector.actions(dict(REPO), state, SAMPLED)
        self.assertEqual(events, [])
        # 重跑后再次失败：同一条运行记录产生新的通知。
        self.polled(client, run(2, "failure", attempt=2))
        state, events = await collector.actions(dict(REPO), state, SAMPLED)
        self.assertIn("第 2 次运行", events[0].body)
        self.assertEqual(events[0].key, "github:1:workflow-failure:2:2")
        # 重跑成功同样通过轮询发现，即使它已不在新建窗口里。
        self.polled(client, run(2, "success", attempt=3))
        state, events = await collector.actions(dict(REPO), state, SAMPLED)
        self.assertEqual([item.title for item in events], ["CI 已恢复：main · CI"])
        self.assertEqual(state["tracked"], [])

    async def test_tracked_runs_expire_or_vanish_without_breaking_the_repo(self):
        collector, client = self.collector([])

        def state(since):
            return {
                "since": "2026-11-01T00:00:00Z",
                "high_id": 0,
                "anchor": None,
                "tracked": [
                    {
                        "combo": "100:main",
                        "id": 9,
                        "attempt": 1,
                        "notified": "9:1",
                        "since": since,
                    },
                    {"bogus": True},
                    {"combo": "x:y", "id": "8", "attempt": 1, "since": SAMPLED},
                ],
            }

        # 超过保留期的失败不再等待恢复，也不占用请求额度。
        result, events = await collector.actions(
            dict(REPO), state("2026-11-01T00:00:00Z"), SAMPLED
        )
        self.assertEqual((events, result["tracked"]), ([], []))
        self.assertEqual(client.paths(), [RUNS])
        # 运行记录已被删除时直接放弃跟踪。
        client.routes[f"{RUNS}/9"] = GitHubError("gone", status=404)
        result, events = await collector.actions(dict(REPO), state(SAMPLED), SAMPLED)
        self.assertEqual((events, result["tracked"]), ([], []))
        # 其他错误（如限流）照常向上传递；记录身份对不上时不采用返回内容。
        client.routes[f"{RUNS}/9"] = GitHubError("rate limited", status=403)
        with self.assertRaises(GitHubError):
            await collector.actions(dict(REPO), state(SAMPLED), SAMPLED)
        client.routes[f"{RUNS}/9"] = run(10, "failure")
        with self.assertRaisesRegex(GitHubError, "身份不一致"):
            await collector.actions(dict(REPO), state(SAMPLED), SAMPLED)

    async def test_tracking_is_bounded_and_malformed_runs_do_not_advance(self):
        old = [run(index, "failure", branch=f"b{index}") for index in range(1, 13)]
        collector, _ = self.collector(old)
        state, _ = await collector.actions(dict(REPO), None, SAMPLED)
        self.assertEqual(state["tracked"], [])
        state, events = await collector.actions(dict(REPO), state, SAMPLED)
        self.assertEqual(events, [])
        self.runs = [
            *old,
            *(run(index, "failure", branch=f"b{index}") for index in range(13, 26)),
        ]
        state, events = await collector.actions(dict(REPO), state, SAMPLED)
        self.assertEqual(len(events), 13)
        # 超出上限时保留最新的记录，较早的失败不再等待恢复通知。
        self.assertEqual(
            sorted(item["id"] for item in state["tracked"]), list(range(16, 26))
        )
        for broken in (
            {"id": 30, "status": "completed"},
            dict(run(31), run_attempt="1"),
            "oops",
        ):
            with self.subTest(broken=broken):
                collector, _ = self.collector(broken)
                with self.assertRaisesRegex(GitHubError, "未推进游标"):
                    await collector.actions(dict(REPO), None, SAMPLED)


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    def collector(self, pulls, reviews, comments):
        self.pulls, self.reviews, self.comments = pulls, reviews, comments
        client = FakeClient(
            Settings(github_owner="test-owner", github_token="unit-test-secret"),
            {
                f"{BASE}/pulls": lambda query: self.pulls,
                REVIEWS: lambda query: self.reviews,
                f"{BASE}/pulls/comments": lambda query: self.comments,
            },
        )
        self.addAsyncCleanup(client.close)
        return ActivityCollector(client), client

    async def test_reviews_are_silent_on_baseline_then_reported_once(self):
        collector, client = self.collector([pull(1)], [review(11)], [])
        state, events = await collector.reviews(dict(REPO), None, SAMPLED)
        self.assertEqual(
            (events, state["high_id"], state["comment_high_id"]), ([], 11, 0)
        )
        self.assertEqual(state["states"], {"1": {"11": "APPROVED"}})
        self.assertEqual(client.calls[0][2]["state"], ["open"])
        self.pulls, self.reviews = (
            [pull(1, TOUCHED)],
            [
                review(11),
                review(12, "CHANGES_REQUESTED", "carol"),
            ],
        )
        state, events = await collector.reviews(dict(REPO), state, SAMPLED)
        self.assertEqual([item.title for item in events], ["要求修改 PR #1 · carol"])
        self.assertEqual(events[0].key, "github:1:pull-review:12:CHANGES_REQUESTED")
        self.assertEqual(events[0].kind, "pull-review")
        self.assertEqual(events[0].body, "please fix")
        self.assertEqual(
            events[0].url, f"https://github.com/{NAME}/pull/1#pullrequestreview-12"
        )
        self.assertEqual(events[0].metadata["labels"], ["bug"])
        self.assertIn("since", client.calls[-1][2])
        state, events = await collector.reviews(dict(REPO), state, SAMPLED)
        self.assertEqual((events, state["high_id"]), ([], 12))

    async def test_prs_without_new_activity_are_not_fetched_again(self):
        collector, client = self.collector(
            [pull(3, "2026-11-16T08:09:00Z"), pull(1, "2026-11-16T08:09:30Z"), pull(2)],
            [review(11)],
            [],
        )
        for number in (2, 3):
            client.routes[f"{BASE}/pulls/{number}/reviews"] = []
        state, _ = await collector.reviews(dict(REPO), None, SAMPLED)
        self.assertEqual(
            state["pulls"],
            {"1": "2026-11-16T08:09:30Z", "2": SAMPLED, "3": "2026-11-16T08:09:00Z"},
        )
        reviewed = [path for path in client.paths() if path.endswith("/reviews")]
        self.assertEqual(
            sorted(reviewed), [f"{BASE}/pulls/{n}/reviews" for n in (1, 2, 3)]
        )
        calls = len(client.calls)
        state, events = await collector.reviews(dict(REPO), state, SAMPLED)
        self.assertEqual(events, [])
        # 每轮只剩 PR 列表和评论列表两个请求。
        self.assertEqual(
            client.paths()[calls:], [f"{BASE}/pulls", f"{BASE}/pulls/comments"]
        )
        self.assertEqual(state["states"], {"1": {"11": "APPROVED"}, "2": {}, "3": {}})

    async def test_dismissal_and_pending_submission_are_reported_once(self):
        collector, client = self.collector([pull(1)], [review(11)], [])
        state, _ = await collector.reviews(dict(REPO), None, SAMPLED)
        # 尚未提交的评审只记状态，不通知。
        self.pulls, self.reviews = (
            [pull(1, TOUCHED)],
            [
                review(11),
                review(12, "PENDING", "dave"),
            ],
        )
        state, events = await collector.reviews(dict(REPO), state, SAMPLED)
        self.assertEqual(events, [])
        self.pulls, self.reviews = (
            [pull(1, TOUCHED_AGAIN)],
            [
                review(11, "DISMISSED"),
                review(12, "APPROVED", "dave"),
            ],
        )
        state, events = await collector.reviews(dict(REPO), state, SAMPLED)
        self.assertEqual(
            [(item.title, item.key) for item in events],
            [
                ("撤销评审 PR #1 · alice", "github:1:pull-review:11:DISMISSED"),
                ("批准 PR #1 · dave", "github:1:pull-review:12:APPROVED"),
            ],
        )
        self.pulls, self.reviews = (
            [pull(1, "2026-11-16T08:13:00Z")],
            [
                review(11, "DISMISSED"),
                review(12, "APPROVED", "dave"),
                review(13, "COMMENTED", "erin"),
            ],
        )
        state, events = await collector.reviews(dict(REPO), state, SAMPLED)
        self.assertEqual([item.title for item in events], ["评论 PR #1 · erin"])
        self.assertEqual(client.paths().count(REVIEWS), 4)
        self.assertEqual(state["high_id"], 13)

    async def test_review_with_malformed_time_does_not_advance(self):
        collector, _ = self.collector([pull(1)], [], [])
        state, events = await collector.reviews(dict(REPO), None, SAMPLED)
        self.assertEqual(events, [])
        self.pulls = [pull(1, TOUCHED)]
        self.reviews = [dict(review(11), submitted_at="?")]
        with self.assertRaisesRegex(GitHubError, "未推进游标"):
            await collector.reviews(dict(REPO), state, SAMPLED)

    async def test_inline_comments_use_the_repository_wide_endpoint(self):
        collector, client = self.collector([pull(1)], [], [inline(50)])
        state, events = await collector.reviews(dict(REPO), None, SAMPLED)
        self.assertEqual((events, state["comment_high_id"]), ([], 50))
        self.comments = [inline(50), inline(51), inline(52, number=2)]
        state, events = await collector.reviews(dict(REPO), state, SAMPLED)
        self.assertEqual(
            [(item.key, item.title) for item in events],
            [
                ("github:1:pull-comment:51", "PR #1 新评论 Add feature"),
                # 评论所在的 PR 已不在列表中时仍能通知，只是没有标题和标签。
                ("github:1:pull-comment:52", "PR #2 新评论 "),
            ],
        )
        self.assertEqual(
            events[0].url, f"https://github.com/{NAME}/pull/1#discussion_r51"
        )
        self.assertEqual(
            events[0].metadata, {"labels": ["bug"], "number": 1, "actor": "bob"}
        )
        self.assertEqual(
            events[1].metadata, {"labels": [], "number": 2, "actor": "bob"}
        )
        broken_items = (
            dict(inline(53), created_at=None),
            {key: value for key, value in inline(53).items() if key != "created_at"},
        )
        for broken in broken_items:
            with self.subTest(broken=broken):
                self.comments = [inline(50), inline(51), broken]
                with self.assertRaisesRegex(GitHubError, "未推进游标"):
                    await collector.reviews(dict(REPO), state, SAMPLED)
        # 评论必须属于当前仓库，不接受指向其他仓库的地址。
        self.comments = [
            inline(50),
            inline(51),
            dict(
                inline(53), pull_request_url="https://api.github.com/repos/o/d/pulls/1"
            ),
        ]
        with self.assertRaisesRegex(GitHubError, "地址与仓库不一致"):
            await collector.reviews(dict(REPO), state, SAMPLED)

    async def test_only_the_most_recently_updated_prs_are_checked(self):
        pulls = [pull(number) for number in range(1, 26)]
        client = FakeClient(
            Settings(github_owner="test-owner", github_token="unit-test-secret"),
            {
                f"{BASE}/pulls": lambda query: pulls,
                f"{BASE}/pulls/comments": lambda query: [],
                **{
                    f"{BASE}/pulls/{number}/reviews": lambda query: []
                    for number in range(1, 26)
                },
            },
        )
        self.addAsyncCleanup(client.close)
        collector = ActivityCollector(client)
        state, events = await collector.reviews(dict(REPO), None, SAMPLED)
        self.assertEqual(events, [])
        reviewed = [path for path in client.paths() if path.endswith("/reviews")]
        self.assertEqual(len(reviewed), 20)
        self.assertNotIn(f"{BASE}/pulls/5/reviews", reviewed)
        self.assertEqual((state["comment_high_id"], len(state["pulls"])), (0, 20))


class BuildNotificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.settings = SettingsStore(
            root,
            {
                "github_owner": "test-owner",
                "github_token": "unit-test-secret",
                "target_umo": "qq:FriendMessage:1",
                "enabled": True,
                "ai_summary_enabled": True,
            },
        )
        self.store = Store(root / "bridge.sqlite3")
        self.summarizer = AsyncMock()
        self.service = BridgeService(
            self.settings, self.store, AsyncMock(), FakeGitHub, self.summarizer
        )

    async def asyncTearDown(self):
        await self.service.close()
        self.temp.cleanup()

    async def test_new_kinds_have_labels_and_builds_skip_the_model(self):
        for kind, label in (
            ("workflow", "CI 构建"),
            ("pull-review", "PR 评审"),
            ("pull-comment", "PR 评论"),
        ):
            with self.subTest(kind=kind):
                text = BridgeService.format_event(
                    {"kind": kind, "repo": NAME, "title": "t", "body": "b", "url": ""}
                )
                self.assertEqual(
                    text.splitlines(), [f"[GitHub · {label}]", NAME, "t", "b"]
                )
        event = {"id": 1, "kind": "workflow", "repo": NAME, "private": False}
        self.assertEqual(await self.service.summarize_event(event), "")
        self.summarizer.assert_not_awaited()
