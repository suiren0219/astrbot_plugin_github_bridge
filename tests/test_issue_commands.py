import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from github_bridge.github import GitHubError
from github_bridge.service import BridgeService
from github_bridge.settings import SettingsStore
from github_bridge.storage import Store
from tests.helpers import FakeClient
from tests.test_issue_templates import DIR, FORM, NAME, encoded

ISSUE = {
    "number": 12,
    "title": "导入失败后缺少错误提示",
    "body": "正文",
    "state": "open",
    "user": {"login": "someone"},
    "labels": [{"name": "bug", "color": "d73a4a"}],
    "comments": 2,
}
REPOSITORY = {"full_name": NAME, "has_issues": True, "archived": False}
COMMENTED = {"id": 500, "body": "已补充复现信息", "user": {"login": "test-owner"}}
PULL = {"pull_request": {"url": f"https://api.github.com/repos/{NAME}/pulls/12"}}


def routes(**overrides):
    base = {
        f"/repos/{NAME}": REPOSITORY,
        f"/repos/{NAME}/issues/12": ISSUE,
        DIR: [{"name": "bug.yml", "type": "file"}],
        f"{DIR}/bug.yml": encoded(FORM),
    }
    return {**base, **overrides}


class IssueCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.settings = SettingsStore(
            root,
            {
                "github_owner": "test-owner",
                "github_token": "unit-test-secret",
                "issue_repositories": "demo",
            },
        )
        self.store = Store(root / "bridge.sqlite3")
        self.routes = routes()
        self.clients = []

        # 每次操作使用独立客户端；这里让它们共用同一份路由。
        def factory(settings):
            client = FakeClient(settings, self.routes)
            self.clients.append(client)
            return client

        self.service = BridgeService(self.settings, self.store, AsyncMock(), factory)

    def tearDown(self):
        self.service.store.close()
        self.temp.cleanup()

    def paths(self):
        return [path for client in self.clients for path in client.paths()]

    async def test_issue_reference_accepts_links_and_short_forms(self):
        parse = self.service.parse_issue_ref
        for text in (
            "demo#12",
            "test-owner/demo#12",
            "https://github.com/test-owner/demo/issues/12",
            "github.com/test-owner/demo/issues/12#issuecomment-1",
            "HTTPS://WWW.GITHUB.COM/Test-Owner/Demo/issues/12?x=1",
            "  test-owner/demo/issues/12/  ",
            "demo/issues/12",
        ):
            with self.subTest(text=text):
                repo, number = parse(text)
                self.assertEqual((repo.casefold(), number), (NAME, 12))
        for bad in (
            "",
            "demo",
            "demo#0",
            "demo#012",
            "test-owner/demo/pull/12",
            "test-owner/demo/issues/",
            "test-owner/demo/issues/1a",
            "demo#12 extra",
            "https://evil.example/test-owner/demo/issues/12",
            "test-owner/demo@evil#12",
            None,
        ):
            with (
                self.subTest(bad=bad),
                self.assertRaisesRegex(ValueError, "Issue 链接"),
            ):
                parse(bad)

    async def test_viewing_an_issue_is_read_only_and_own_repositories_only(self):
        issue = await self.service.view_issue("demo", 12)
        self.assertEqual(
            (issue["number"], issue["title"], issue["author"], issue["comments"]),
            (12, ISSUE["title"], "someone", 2),
        )
        self.assertEqual([label["name"] for label in issue["labels"]], ["bug"])
        self.assertEqual(issue["html_url"], f"https://github.com/{NAME}/issues/12")
        self.assertEqual(self.paths(), [f"/repos/{NAME}/issues/12"])
        # 允许列表只约束写入：只读查看不要求仓库在允许列表内。
        self.settings.update({"issue_repositories": ""})
        self.assertEqual((await self.service.view_issue(NAME, 12))["number"], 12)
        for repo in ("other/demo", "test-owner/.."):
            with self.subTest(repo=repo), self.assertRaises(ValueError):
                await self.service.view_issue(repo, 12)
        self.assertEqual(len(self.paths()), 2)
        self.routes[f"/repos/{NAME}/issues/12"] = {**ISSUE, **PULL}
        with self.assertRaisesRegex(ValueError, "Pull Request"):
            await self.service.view_issue("demo", 12)
        self.routes[f"/repos/{NAME}/issues/12"] = GitHubError("nope", status=404)
        with self.assertRaises(ValueError) as caught:
            await self.service.view_issue("demo", 99)
        self.assertNotIn("unit-test-secret", str(caught.exception))

    async def test_comment_is_posted_once_to_the_confirmed_issue(self):
        posted = []
        self.routes[f"/repos/{NAME}/issues/12/comments"] = lambda query: (
            posted.append(1) or COMMENTED
        )
        comment = await self.service.create_comment("demo", 12, "  已补充复现信息  ")
        self.assertEqual(
            (comment["body"], comment["author"]), ("已补充复现信息", "test-owner")
        )
        self.assertEqual(
            comment["html_url"], f"https://github.com/{NAME}/issues/12#issuecomment-500"
        )
        # 先确认仓库可写、编号确为 Issue，最后才提交评论。
        self.assertEqual(
            self.clients[-1].paths(),
            [
                f"/repos/{NAME}",
                f"/repos/{NAME}/issues/12",
                f"/repos/{NAME}/issues/12/comments",
            ],
        )
        self.assertEqual(
            self.clients[-1].calls[-1][:2],
            ("POST", f"/repos/{NAME}/issues/12/comments"),
        )
        for body in ("", "   ", "x" * 60001, None, 5):
            with self.subTest(body=body), self.assertRaises(ValueError):
                await self.service.create_comment("demo", 12, body)
        self.assertEqual(len(posted), 1)

    async def test_comment_needs_allow_list_and_a_real_issue(self):
        self.routes[f"/repos/{NAME}/issues/12/comments"] = COMMENTED
        self.settings.update({"issue_repositories": "other"})
        with self.assertRaisesRegex(ValueError, "允许列表"):
            await self.service.create_comment("demo", 12, "内容")
        self.assertEqual(self.paths(), [])
        self.settings.update({"issue_repositories": "demo"})
        self.routes[f"/repos/{NAME}/issues/12"] = {**ISSUE, **PULL}
        with self.assertRaisesRegex(ValueError, "Pull Request"):
            await self.service.create_comment("demo", 12, "内容")
        self.routes[f"/repos/{NAME}/issues/12"] = ISSUE
        self.routes[f"/repos/{NAME}"] = {**REPOSITORY, "archived": True}
        with self.assertRaisesRegex(ValueError, "已归档"):
            await self.service.create_comment("demo", 12, "内容")
        self.assertNotIn("/comments", " ".join(self.paths()))

    async def test_templates_resolve_by_name_file_or_stem(self):
        items = await self.service.templates("demo")
        self.assertEqual(
            [
                (item["file"], item["name"], item["format"], item["error"])
                for item in items
            ],
            [("bug.yml", "Bug report", "form", "")],
        )
        self.assertEqual(self.paths(), [DIR, f"{DIR}/bug.yml"])
        for choice in ("Bug Report", "bug", "bug.yml", " BUG  "):
            with self.subTest(choice=choice):
                self.assertEqual(
                    await self.service.resolve_template("demo", choice), "bug.yml"
                )
        with self.assertRaisesRegex(ValueError, "可用模板：Bug report"):
            await self.service.resolve_template("demo", "nope")
        with self.assertRaisesRegex(ValueError, "请填写模板名"):
            await self.service.resolve_template("demo", " ")
        self.routes[DIR] = [
            {"name": "bug.yml", "type": "file"},
            {"name": "bug.yaml", "type": "file"},
        ]
        self.routes[f"{DIR}/bug.yaml"] = encoded(FORM)
        with self.assertRaisesRegex(ValueError, "不唯一"):
            await self.service.resolve_template("demo", "bug")
        self.assertEqual(
            await self.service.resolve_template("demo", "bug.yml"), "bug.yml"
        )
        for repo in ("other/demo", "", None, "demo/.."):
            with self.subTest(repo=repo), self.assertRaises(ValueError):
                await self.service.templates(repo)

    async def test_rendered_draft_stays_in_private_chat_limits(self):
        rendered = await self.service.render_template(
            "demo", "bug.yml", "登录失败", "登录后白屏"
        )
        self.assertEqual(
            (rendered["title"], rendered["missing"]),
            ("[Bug]: 登录失败", ["Version", "Code of Conduct"]),
        )
        self.assertIn("登录后白屏", rendered["body"])
        # 正文过长的草稿不适合在私聊里核对，引导到管理页。
        self.routes[f"{DIR}/bug.yml"] = encoded(
            FORM
            + "  - type: markdown\n    attributes:\n      value: |\n        "
            + "说明文字。" * 1500
            + "\n"
        )
        with self.assertRaisesRegex(ValueError, "管理页"):
            await self.service.render_template("demo", "bug.yml", "登录失败", "")

    async def test_missing_configuration_or_cooldown_blocks_requests(self):
        self.settings.value.github_token = ""
        with self.assertRaisesRegex(ValueError, "用户名和 Token"):
            await self.service.view_issue("demo", 12)
        with self.assertRaisesRegex(ValueError, "用户名和 Token"):
            await self.service.templates("demo")
        self.settings.value.github_token = "unit-test-secret"
        self.service.cooldown_until = 9e12
        for operation in (
            lambda: self.service.view_issue("demo", 12),
            lambda: self.service.templates("demo"),
            lambda: self.service.create_comment("demo", 12, "内容"),
        ):
            with self.assertRaisesRegex(ValueError, "退避"):
                await operation()
        self.assertEqual(self.paths(), [])
