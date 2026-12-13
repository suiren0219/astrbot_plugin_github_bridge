import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import patch as mock_patch
from urllib.parse import urlsplit

from github_bridge.github import GitHubClient, GitHubError
from github_bridge.models import Event, Observation
from github_bridge.service import BridgeService
from github_bridge.settings import Settings, SettingsStore
from github_bridge.storage import Store
from github_bridge.summary import (
    AstrBotSummarizer,
    clean_summary,
    metadata_summary,
    summary_prompt,
)
from tests.test_service_web import FakeGitHub


def pull_context():
    return {
        "url": "https://github.com/test-owner/demo/pull/7",
        "number": 7,
        "head_sha": "a" * 40,
        "base_sha": "b" * 40,
        "description": "为导入函数补充空值处理",
        "state": "open",
        "scope": "当前PR累计差异",
        "files": [
            {
                "filename": "src/importer.py",
                "status": "modified",
                "additions": 2,
                "deletions": 0,
                "patch": "@@ -1 +1,3 @@\n def load(value):\n+    if value is None:\n+        return []",
            }
        ],
        "truncated": False,
        "missing_patch": False,
        "limitation": "未执行代码或测试。",
    }


@contextmanager
def astrbot_tool_stubs():
    """Mirror only the SDK data containers used by the background adapter."""
    modules = {
        name: ModuleType(name)
        for name in (
            "astrbot.core.agent.message",
            "astrbot.core.agent.tool",
            "astrbot.core.provider.entities",
        )
    }
    message = modules["astrbot.core.agent.message"]
    for name in (
        "AssistantMessageSegment",
        "TextPart",
        "ThinkPart",
        "ToolCallMessageSegment",
    ):
        setattr(message, name, SimpleNamespace)
    modules["astrbot.core.agent.tool"].FunctionTool = SimpleNamespace
    modules["astrbot.core.agent.tool"].ToolSet = SimpleNamespace
    modules["astrbot.core.provider.entities"].ToolCallsResult = SimpleNamespace
    with mock_patch.dict(sys.modules, modules):
        yield


def tool_response(**changes):
    result = SimpleNamespace(
        completion_text="",
        tools_call_name=["read_target_pr"],
        tools_call_args=[{}],
        tools_call_ids=["call-pr"],
        reasoning_content="需要读取目标 PR。",
        reasoning_signature="reasoning-signature",
    )
    result.__dict__.update(changes)
    result.to_openai_tool_calls_model = lambda: [
        {
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
            "extra_content": {"provider_signature": "tool-signature"},
        }
        for name, args, call_id in zip(
            result.tools_call_name, result.tools_call_args, result.tools_call_ids
        )
    ]
    return result


class SummaryAdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(astrbot_tool_stubs())

    async def test_explicit_provider_and_plain_text_request(self):
        context = SimpleNamespace(
            llm_generate=AsyncMock(
                return_value=SimpleNamespace(completion_text="修复导入校验。")
            ),
            get_current_chat_provider_id=AsyncMock(),
        )
        settings = Settings(ai_summary_provider_id="chosen-model")
        result = await AstrBotSummarizer(context)(
            {"kind": "commit", "title": "fix", "body": "校验更新"}, settings
        )
        self.assertEqual(result, "修复导入校验。")
        context.get_current_chat_provider_id.assert_not_awaited()
        kwargs = context.llm_generate.call_args.kwargs
        self.assertEqual(kwargs["chat_provider_id"], "chosen-model")
        self.assertNotIn("func_tool", kwargs)
        self.assertNotIn("contexts", kwargs)
        self.assertIn("不推测", kwargs["system_prompt"])

    async def test_default_provider_is_resolved_for_notification_target(self):
        context = SimpleNamespace(
            llm_generate=AsyncMock(
                return_value=SimpleNamespace(completion_text="发布更新。")
            ),
            get_current_chat_provider_id=AsyncMock(return_value="session-model"),
        )
        settings = Settings(target_umo="qq:FriendMessage:123")
        await AstrBotSummarizer(context)({"title": "发布"}, settings)
        context.get_current_chat_provider_id.assert_awaited_once_with(
            settings.target_umo
        )
        self.assertEqual(
            context.llm_generate.call_args.kwargs["chat_provider_id"], "session-model"
        )

    async def test_missing_provider_and_non_text_response_are_errors(self):
        context = SimpleNamespace(
            llm_generate=AsyncMock(),
            get_current_chat_provider_id=AsyncMock(return_value=None),
        )
        with self.assertRaises(ValueError):
            await AstrBotSummarizer(context)({}, Settings())
        context.llm_generate.assert_not_awaited()
        context.get_current_chat_provider_id.return_value = "model"
        context.llm_generate.return_value = SimpleNamespace(completion_text=None)
        with self.assertRaises(ValueError):
            await AstrBotSummarizer(context)({}, Settings())

    def test_prompt_is_bounded_and_secrets_are_removed(self):
        event = {
            "kind": "comment",
            "title": "title fake-secret",
            "body": "token=private-value\n" + "a" * 9000,
            "repo": "private/repo",
            "target": "qq:FriendMessage:123",
        }
        prompt = summary_prompt(event, "fake-secret")
        self.assertNotIn("fake-secret", prompt)
        self.assertNotIn("private-value", prompt)
        self.assertNotIn("private/repo", prompt)
        self.assertNotIn("FriendMessage", prompt)
        self.assertLess(len(prompt), 4500)
        self.assertIsInstance(json.loads(prompt.split("\n", 1)[1]), dict)

    async def test_pr_receives_link_then_reads_patch_before_summary(self):
        source = pull_context()
        read_pr = AsyncMock(return_value=source)
        response = tool_response()
        context = SimpleNamespace(llm_generate=AsyncMock())

        async def generate(**kwargs):
            if "tools" in kwargs:
                read_pr.assert_not_awaited()
                self.assertEqual(
                    kwargs["prompt"], f"请读取并总结这个 PR：\n{source['url']}"
                )
                self.assertNotIn("补充错误处理", kwargs["prompt"])
                self.assertNotIn("files", kwargs["prompt"])
                self.assertEqual(kwargs["tool_choice"], "required")
                self.assertEqual(len(kwargs["tools"].tools), 1)
                tool = kwargs["tools"].tools[0]
                self.assertEqual(tool.name, "read_target_pr")
                self.assertFalse(tool.parameters["additionalProperties"])
                return response
            read_pr.assert_awaited_once()
            tool_result = kwargs["tool_calls_result"]
            assistant = tool_result.tool_calls_info
            self.assertEqual(assistant.tool_calls[0]["id"], "call-pr")
            self.assertEqual(
                assistant.tool_calls[0]["extra_content"]["provider_signature"],
                "tool-signature",
            )
            self.assertEqual(assistant.content[0].encrypted, "reasoning-signature")
            message = tool_result.tool_calls_result[0]
            self.assertEqual(message.tool_call_id, "call-pr")
            payload = json.loads(message.content.split("\n", 1)[1])["pull_request"]
            self.assertEqual(payload["files"][0]["patch"], source["files"][0]["patch"])
            self.assertEqual(payload["scope"], "当前PR累计差异")
            self.assertIn("潜在问题", kwargs["system_prompt"])
            return SimpleNamespace(completion_text="导入逻辑增加空值处理。")

        context.llm_generate.side_effect = generate
        result = await AstrBotSummarizer(context)(
            {
                "kind": "pull-request",
                "repo": "test-owner/demo",
                "title": "更新代码 PR #7",
                "body": "补充错误处理",
                "url": source["url"],
            },
            Settings(github_owner="test-owner", ai_summary_provider_id="chosen-model"),
            read_pr=read_pr,
        )
        self.assertEqual(result, "导入逻辑增加空值处理。")
        self.assertEqual(context.llm_generate.await_count, 2)

    async def test_pr_rejects_skipped_unknown_duplicate_or_malformed_tool_calls(self):
        for changes in (
            {"tools_call_name": [], "completion_text": "没有读取就猜测"},
            {"tools_call_name": ["other_tool"]},
            {"tools_call_args": [{"url": "https://evil.example"}]},
            {"tools_call_args": [None]},
            {"tools_call_ids": []},
            {"tools_call_ids": [""]},
            {
                "tools_call_name": ["read_target_pr", "read_target_pr"],
                "tools_call_args": [{}, {}],
                "tools_call_ids": ["call-1", "call-2"],
            },
        ):
            with self.subTest(changes=changes):
                context = SimpleNamespace(
                    llm_generate=AsyncMock(return_value=tool_response(**changes))
                )
                read_pr = AsyncMock(return_value=pull_context())
                with self.assertRaises(ValueError):
                    await AstrBotSummarizer(context)(
                        {
                            "kind": "pull-request",
                            "repo": "test-owner/demo",
                            "url": pull_context()["url"],
                        },
                        Settings(
                            github_owner="test-owner", ai_summary_provider_id="model"
                        ),
                        read_pr=read_pr,
                    )
                read_pr.assert_not_awaited()
                context.llm_generate.assert_awaited_once()

    async def test_pr_rejects_unbound_urls_before_model_or_reader(self):
        for repo, url in (
            ("test-owner/demo", "https://evil.example/test-owner/demo/pull/7"),
            ("test-owner/demo", "https://github.com/test-owner/other/pull/7"),
            ("other/demo", "https://github.com/other/demo/pull/7"),
            ("test-owner/demo", pull_context()["url"] + "?token=secret"),
            ("test-owner/excluded", "https://github.com/test-owner/excluded/pull/7"),
            ("test-owner/..", "https://github.com/test-owner/../pull/7"),
            ("test-owner/.", "https://github.com/test-owner/./pull/7"),
        ):
            with self.subTest(repo=repo, url=url):
                context = SimpleNamespace(llm_generate=AsyncMock())
                read_pr = AsyncMock()
                with self.assertRaises(ValueError):
                    await AstrBotSummarizer(context)(
                        {"kind": "pull-request", "repo": repo, "url": url},
                        Settings(
                            github_owner="test-owner",
                            excluded_repositories="excluded",
                            ai_summary_provider_id="model",
                        ),
                        read_pr=read_pr,
                    )
                context.llm_generate.assert_not_awaited()
                read_pr.assert_not_awaited()

    async def test_pr_read_failure_does_not_request_final_summary(self):
        context = SimpleNamespace(llm_generate=AsyncMock(return_value=tool_response()))
        read_pr = AsyncMock(side_effect=RuntimeError("version changed"))
        with self.assertRaisesRegex(RuntimeError, "version changed"):
            await AstrBotSummarizer(context)(
                {
                    "kind": "pull-request",
                    "repo": "test-owner/demo",
                    "url": pull_context()["url"],
                },
                Settings(github_owner="test-owner", ai_summary_provider_id="model"),
                read_pr=read_pr,
            )
        context.llm_generate.assert_awaited_once()

    async def test_pr_refuses_additional_tool_round_and_supports_legacy_converter(self):
        response = tool_response()
        response.to_openai_to_calls_model = response.to_openai_tool_calls_model
        del response.to_openai_tool_calls_model
        context = SimpleNamespace(
            llm_generate=AsyncMock(side_effect=[response, tool_response()])
        )
        read_pr = AsyncMock(return_value=pull_context())
        with self.assertRaisesRegex(ValueError, "最终 PR 总结"):
            await AstrBotSummarizer(context)(
                {
                    "kind": "pull-request",
                    "repo": "test-owner/demo",
                    "url": pull_context()["url"],
                },
                Settings(github_owner="test-owner", ai_summary_provider_id="model"),
                read_pr=read_pr,
            )
        self.assertEqual(context.llm_generate.await_count, 2)
        read_pr.assert_awaited_once()

    async def test_pr_omits_empty_think_part_for_non_reasoning_models(self):
        first = tool_response(reasoning_content="", reasoning_signature=None)
        captured = {}

        async def generate(**kwargs):
            if "tools" in kwargs:
                return first
            captured["assistant"] = kwargs["tool_calls_result"].tool_calls_info
            return SimpleNamespace(completion_text="增加空值判断。")

        context = SimpleNamespace(llm_generate=AsyncMock(side_effect=generate))
        result = await AstrBotSummarizer(context)(
            {
                "kind": "pull-request",
                "repo": "test-owner/demo",
                "url": pull_context()["url"],
            },
            Settings(github_owner="test-owner", ai_summary_provider_id="model"),
            read_pr=AsyncMock(return_value=pull_context()),
        )
        self.assertEqual(result, "增加空值判断。")
        self.assertIsNone(captured["assistant"].content)

    async def test_pr_rejects_mismatched_reader_url_and_tampered_converted_tool_calls(
        self,
    ):
        event = {
            "kind": "pull-request",
            "repo": "test-owner/demo",
            "url": pull_context()["url"],
        }
        settings = Settings(github_owner="test-owner", ai_summary_provider_id="model")

        for bad_source in (
            None,
            {**pull_context(), "url": "https://github.com/test-owner/demo/pull/999"},
        ):
            with self.subTest(bad_source=bad_source):
                context = SimpleNamespace(
                    llm_generate=AsyncMock(return_value=tool_response())
                )
                with self.assertRaisesRegex(ValueError, "目标链接不一致"):
                    await AstrBotSummarizer(context)(
                        event, settings, read_pr=AsyncMock(return_value=bad_source)
                    )
                context.llm_generate.assert_awaited_once()

        for bad_converted in (
            [],
            [
                {
                    "id": "wrong-id",
                    "type": "function",
                    "function": {"name": "read_target_pr", "arguments": "{}"},
                }
            ],
            [
                {
                    "id": "call-pr",
                    "type": "function",
                    "function": {"name": "other_tool", "arguments": "{}"},
                }
            ],
        ):
            with self.subTest(bad_converted=bad_converted):
                resp = tool_response()
                resp.to_openai_tool_calls_model = lambda bc=bad_converted: bc
                context = SimpleNamespace(llm_generate=AsyncMock(return_value=resp))
                with self.assertRaises(ValueError):
                    await AstrBotSummarizer(context)(
                        event, settings, read_pr=AsyncMock(return_value=pull_context())
                    )
                context.llm_generate.assert_awaited_once()

    def test_pr_prompt_whitelists_and_bounds_code_without_exposing_credentials(self):
        source = pull_context()
        source["private_data"] = "do-not-send-context"
        source["missing_patch"] = True
        source["files"] = [
            {
                "filename": f"src/{index}.py",
                "patch": "fake-secret token=private-value\n" + '\\"' * 3000,
                "raw_url": "do-not-send-raw-url",
            }
            for index in range(25)
        ]
        event = {
            "kind": "pull-request",
            "url": source["url"],
            "target": "qq:FriendMessage:123",
            "pull_request_context": source,
        }
        prompt = summary_prompt(event, "fake-secret")
        data = json.loads(prompt.split("\n", 1)[1])["pull_request"]
        for private in ("fake-secret", "private-value", "do-not-send", "FriendMessage"):
            self.assertNotIn(private, prompt)
        self.assertLessEqual(len(json.dumps(data, ensure_ascii=False)), 16000)
        self.assertTrue(data["truncated"])
        self.assertTrue(data["missing_patch"])
        self.assertTrue(data["files"])
        self.assertLessEqual(len(data["files"]), 20)
        self.assertTrue(all(len(item["patch"]) <= 1800 for item in data["files"]))
        self.assertTrue(all(item["truncated"] for item in data["files"]))

    def test_metadata_summary_does_not_infer_new_issues_from_count(self):
        event = {
            "kind": "metadata",
            "body": json.dumps(
                {
                    "open_issues_count": {"before": 8, "after": 9},
                    "stargazers_count": {"before": 1, "after": 2},
                },
                ensure_ascii=False,
            ),
        }
        result = metadata_summary(event)
        self.assertIn("未关闭议题计数从 8 变为 9", result)
        self.assertIn("可能包含未关闭 PR", result)
        self.assertIn("无法判断新增了多少 Issue", result)
        self.assertNotIn("新增 1 个 Issue", result)

    def test_metadata_summary_handles_invalid_payload_without_model(self):
        self.assertIn("仓库信息变化", metadata_summary({"body": "not-json"}))

    def test_summary_is_bounded_and_reasoning_is_removed(self):
        result = clean_summary(
            "<think>不应推送的推理</think>\n实际总结 fake-secret token=private-value",
            "fake-secret",
        )
        self.assertNotIn("不应推送", result)
        self.assertNotIn("fake-secret", result)
        self.assertNotIn("private-value", result)
        self.assertLessEqual(len(clean_summary("字" * 500, "")), 240)
        for text in ("", "   ", "<think>只有推理", "<think>only</think>"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                clean_summary(text, "")


class SummaryQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_metadata_event_uses_truthful_deterministic_summary(self):
        temp = tempfile.TemporaryDirectory()
        root = Path(temp.name)
        settings = SettingsStore(
            root,
            {
                "github_owner": "test-owner",
                "github_token": "fake-secret",
                "target_umo": "qq:FriendMessage:123",
                "enabled": True,
            },
        )
        store = Store(root / "bridge.sqlite3")
        summarizer = AsyncMock(side_effect=AssertionError("metadata uses no LLM"))
        service = BridgeService(settings, store, AsyncMock(), FakeGitHub, summarizer)
        event = {
            "id": 99,
            "kind": "metadata",
            "repo": "test-owner/demo",
            "title": "仓库信息变化",
            "body": json.dumps(
                {"open_issues_count": {"before": 8, "after": 9}},
                ensure_ascii=False,
            ),
            "url": "https://github.com/test-owner/demo",
        }
        try:
            first = await service.summarize_event(event)
            store.save_summary(event["id"], "旧的模型猜测了新增 Issue", "ready")
            second = await service.summarize_event(event)
            self.assertEqual(first, second)
            self.assertIn("未关闭议题计数从 8 变为 9", second)
            self.assertIn("可能包含未关闭 PR", second)
            self.assertIn("无法判断新增了多少 Issue", second)
            summarizer.assert_not_awaited()
            self.assertEqual(store.summary(event["id"])["summary"], second)
        finally:
            await service.close()
            temp.cleanup()

    async def asyncSetUp(self):
        self.enterContext(astrbot_tool_stubs())
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.settings = SettingsStore(
            self.root,
            {
                "github_owner": "test-owner",
                "github_token": "fake-secret",
                "target_umo": "qq:FriendMessage:123",
                "enabled": True,
            },
        )
        self.store = Store(self.root / "bridge.sqlite3")
        self.sender = AsyncMock()

        async def summarize(event, settings, *, read_pr=None):
            if read_pr is not None:
                await read_pr()
            return "本次更新修复了数据导入校验。"

        self.summarizer = AsyncMock(side_effect=summarize)
        self.service = BridgeService(
            self.settings,
            self.store,
            self.sender,
            FakeGitHub,
            summarizer=self.summarizer,
        )
        self.service.client.fail = True
        self.repo = {"id": 1, "full_name": "test-owner/demo", "private": False}

    async def asyncTearDown(self):
        await self.service.close()
        self.temp.cleanup()

    def enqueue(self, key="event-1", repo=None, kind="commit"):
        repo = repo or self.repo
        cfg = self.settings.value
        self.store.discover(cfg.identity, [repo])
        self.store.record(
            cfg.identity,
            cfg.target_umo,
            repo,
            Observation(
                {},
                [
                    Event(
                        key,
                        repo["full_name"],
                        kind,
                        "修复导入校验",
                        "修复导入校验\n补充错误处理",
                        "https://github.com/test-owner/demo"
                        + ("/pull/7" if kind == "pull-request" else ""),
                        "",
                    )
                ],
            ),
        )
        return self.store.events(cfg.identity)[0]["id"]

    async def test_successful_summary_is_appended_and_original_link_remains(self):
        event_id = self.enqueue()
        await self.service.check()
        text = self.sender.call_args.args[1]
        self.assertIn("AI 总结：本次更新修复了数据导入校验。", text)
        self.assertIn("补充错误处理", text)
        self.assertTrue(text.endswith("https://github.com/test-owner/demo"))
        self.assertEqual(self.store.summary(event_id)["state"], "ready")
        self.assertEqual(self.store.counts("test-owner")["sent"], 1)
        self.summarizer.assert_awaited_once()

    async def test_pr_poll_to_model_and_sender_uses_real_collector_and_context(self):
        from tests.test_pulls import file_item, pull

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        repo = {**self.repo, "has_issues": False, "default_branch": None}
        detail = pull(created_at=now, updated_at=now, changed_files=1)
        patch = "@@ -1 +1 @@\n-old_parser\n+new_parser"

        async def request(method, url, **kwargs):
            self.assertEqual(method, "GET")
            path = urlsplit(url).path
            if path in ("/repositories/1", "/repos/test-owner/demo"):
                return dict(repo), {}
            if path.endswith("/releases"):
                return [], {}
            if path.endswith("/pulls"):
                return [dict(detail)], {}
            if path.endswith("/pulls/1"):
                return dict(detail), {}
            if path.endswith("/pulls/1/files"):
                return [file_item(patch=patch)], {}
            raise AssertionError(path)

        await self.service.client.close()
        client = GitHubClient(self.settings.value)
        client.list_repositories = AsyncMock(return_value=[repo])
        client._request = AsyncMock(side_effect=request)
        self.service.client = client
        context = SimpleNamespace(
            llm_generate=AsyncMock(
                side_effect=[
                    tool_response(),
                    SimpleNamespace(
                        completion_text="解析器调用发生替换；仅分析可见的累计差异。"
                    ),
                ]
            ),
            get_current_chat_provider_id=AsyncMock(return_value="test-model"),
        )
        self.service.summarizer = AstrBotSummarizer(context)

        self.assertEqual(await self.service.check(), {"queued": 0, "sent": 0})
        context.llm_generate.assert_not_awaited()
        self.sender.assert_not_awaited()
        detail["head"] = {"sha": "c" * 40}
        detail["body"] = "替换解析器调用"
        self.assertEqual(await self.service.check(), {"queued": 1, "sent": 1})
        initial, final = [call.kwargs for call in context.llm_generate.call_args_list]
        self.assertEqual(
            initial["prompt"],
            "请读取并总结这个 PR：\nhttps://github.com/test-owner/demo/pull/1",
        )
        payload = json.loads(
            final["tool_calls_result"].tool_calls_result[0].content.split("\n", 1)[1]
        )
        self.assertEqual(payload["pull_request"]["files"][0]["patch"], patch)
        self.assertEqual(payload["pull_request"]["head_sha"], "c" * 40)
        message = self.sender.call_args.args[1]
        self.assertIn("[GitHub · PR 更新]", message)
        self.assertIn("AI 总结：解析器调用发生替换", message)
        self.assertTrue(message.endswith("https://github.com/test-owner/demo/pull/1"))
        self.assertNotIn("new_parser", "\n".join(self.store.db.iterdump()))
        self.assertEqual(await self.service.check(), {"queued": 0, "sent": 0})
        self.assertEqual(context.llm_generate.await_count, 2)
        self.sender.assert_awaited_once()

    async def test_pr_diff_is_ephemeral_and_retry_reuses_summary_after_reopen(self):
        event_id = self.enqueue(kind="pull-request")
        source = pull_context()
        fetch = AsyncMock(return_value=source)
        self.service.client.pull_request_context = fetch
        self.sender.side_effect = RuntimeError("QQ offline")
        await self.service.check()
        data = self.summarizer.call_args.args[0]
        self.assertNotIn("pull_request_context", data)
        self.assertTrue(callable(self.summarizer.call_args.kwargs["read_pr"]))
        fetch.assert_awaited_once_with(data)
        message = self.sender.call_args.args[1]
        self.assertIn("[GitHub · PR 更新]", message)
        self.assertTrue(message.endswith(source["url"]))
        self.assertNotIn("if value is None", message)
        self.assertNotIn("if value is None", "\n".join(self.store.db.iterdump()))

        self.store.close()
        self.store = Store(self.root / "bridge.sqlite3")
        self.service.store = self.store
        self.store.retry("test-owner", self.settings.value.target_umo, event_id)
        self.sender.side_effect = None
        await self.service.check()
        fetch.assert_awaited_once()
        self.summarizer.assert_awaited_once()
        self.assertTrue(self.sender.call_args.args[1].endswith(source["url"]))
        self.assertEqual(self.store.events("test-owner")[0]["status"], "sent")

    async def test_two_pr_links_are_read_separately_and_sent_in_one_cached_batch(self):
        for number in (7, 8):
            event_id = self.enqueue(f"pr-{number}", kind="pull-request")
            with self.store.db:
                self.store.db.execute(
                    "UPDATE events SET url=?, body=? WHERE id=?",
                    (
                        f"https://github.com/test-owner/demo/pull/{number}",
                        f"head SHA: {'a' * 40}\nbase SHA: {'b' * 40}\n"
                        "状态: open；草稿: False\n" + "长描述" * 400,
                        event_id,
                    ),
                )
        reads = []

        async def read(event):
            number = int(event["url"].rsplit("/", 1)[1])
            reads.append(number)
            return {**pull_context(), "url": event["url"], "number": number}

        self.service.client.pull_request_context = AsyncMock(side_effect=read)

        async def generate(**kwargs):
            number = int(kwargs["prompt"].rsplit("/", 1)[1])
            if "tools" in kwargs:
                self.assertNotIn(number, reads)
                return tool_response(tools_call_ids=[f"call-{number}"])
            self.assertEqual(reads[-1], number)
            message = kwargs["tool_calls_result"].tool_calls_result[0]
            self.assertEqual(message.tool_call_id, f"call-{number}")
            payload = json.loads(message.content.split("\n", 1)[1])["pull_request"]
            self.assertEqual(payload["number"], str(number))
            self.assertEqual(payload["url"], kwargs["prompt"].split("\n", 1)[1])
            return SimpleNamespace(completion_text=f"PR {number} 增加空值处理。")

        context = SimpleNamespace(
            llm_generate=AsyncMock(side_effect=generate),
            get_current_chat_provider_id=AsyncMock(return_value="test-model"),
        )
        self.service.summarizer = AstrBotSummarizer(context)
        self.sender.side_effect = RuntimeError("QQ offline")
        await self.service.check()
        self.assertEqual(reads, [7, 8])
        self.assertEqual(context.llm_generate.await_count, 4)
        self.sender.assert_awaited_once()
        message = self.sender.call_args.args[1]
        self.assertIn("PR 7 增加空值处理", message)
        self.assertIn("PR 8 增加空值处理", message)
        self.assertIn("──────────", message)
        self.assertNotIn("长描述", message)
        self.assertNotIn("SHA", message)
        self.assertLess(message.index("/pull/7"), message.index("/pull/8"))
        self.assertNotIn("if value is None", "\n".join(self.store.db.iterdump()))
        self.store.retry("test-owner", self.settings.value.target_umo)
        self.sender.side_effect = None
        self.assertEqual(await self.service.check(), {"queued": 0, "sent": 2})
        self.assertEqual(context.llm_generate.await_count, 4)
        self.assertEqual(reads, [7, 8])
        self.assertEqual(self.sender.call_args.args[1], message)

    async def test_pr_disabled_private_and_cooldown_skip_diff_fetch(self):
        event_id = self.enqueue(kind="pull-request")
        fetch = AsyncMock(return_value=pull_context())
        self.service.client.pull_request_context = fetch
        event = self.store.queue("test-owner", self.settings.value.target_umo, 5)[0]
        self.settings.update({"ai_summary_enabled": False})
        self.assertEqual(await self.service.summarize_event(event), "")
        self.settings.update({"ai_summary_enabled": True})
        self.service._summary_cooldown = float("inf")
        self.assertEqual(await self.service.summarize_event(event), "")
        self.service._summary_cooldown = 0
        for private in (True, None):
            self.store.discover("test-owner", [{**self.repo, "private": private}])
            self.assertEqual(await self.service.summarize_event(event), "")
        self.assertIsNone(self.store.summary(event_id))
        fetch.assert_not_awaited()
        self.summarizer.assert_not_awaited()
        self.settings.update({"ai_summary_private": True})
        self.assertTrue(await self.service.summarize_event(event))
        fetch.assert_awaited_once()

    async def test_pr_without_patch_or_with_changed_version_keeps_original_and_link(
        self,
    ):
        for index, source in enumerate(
            (
                {"files": []},
                {"files": [{"patch": "", "missing_patch": True}]},
                RuntimeError("PR head/base SHA 已变化 provider-secret"),
            )
        ):
            with self.subTest(index=index):
                self.service._summary_cooldown = 0
                event_id = self.enqueue(f"pr-{index}", kind="pull-request")
                fetch = AsyncMock()
                if isinstance(source, Exception):
                    fetch.side_effect = source
                else:
                    fetch.return_value = source
                self.service.client.pull_request_context = fetch
                await self.service.check()
                message = self.sender.call_args.args[1]
                self.assertIn("补充错误处理", message)
                self.assertTrue(
                    message.endswith("https://github.com/test-owner/demo/pull/7")
                )
                self.assertNotIn("AI 总结", message)
                self.assertNotIn("provider-secret", str(self.service.status()))
                self.assertEqual(self.store.summary(event_id)["state"], "failed")
                self.assertEqual(self.store.events("test-owner")[0]["status"], "sent")
        self.assertEqual(self.summarizer.await_count, 3)

    async def test_single_pr_skip_does_not_cooldown_later_events_in_same_merged_batch(
        self,
    ):
        stale_id = self.enqueue("pr-7-stale", kind="pull-request")
        fresh_id = self.enqueue("pr-7-fresh", kind="pull-request")
        with self.store.db:
            self.store.db.execute(
                "UPDATE events SET title=?, body=? WHERE id=?",
                (
                    "新建 PR #7 修复导入",
                    f"head SHA: {'a' * 40}\nbase SHA: {'b' * 40}\n"
                    "状态: open；草稿: False\n初始描述",
                    stale_id,
                ),
            )
            self.store.db.execute(
                "UPDATE events SET title=?, body=? WHERE id=?",
                (
                    "更新代码 PR #7 修复导入",
                    f"head SHA: {'c' * 40}\nbase SHA: {'b' * 40}\n"
                    "状态: open；草稿: False\n更新后的长描述",
                    fresh_id,
                ),
            )

        async def read(event):
            if event["id"] == stale_id:
                raise GitHubError("PR head/base SHA 已变化，取消旧版本代码分析")
            return pull_context()

        self.service.client.pull_request_context = AsyncMock(side_effect=read)
        result = await self.service.check()
        self.assertEqual(result, {"queued": 0, "sent": 2})
        self.sender.assert_awaited_once()
        message = self.sender.call_args.args[1]
        self.assertIn("新建 PR #7 修复导入", message)
        self.assertIn("初始描述", message)
        self.assertNotIn("head SHA", message)
        self.assertIn("更新代码 PR #7 修复导入", message)
        self.assertIn("AI 总结：本次更新修复了数据导入校验。", message)
        self.assertNotIn("更新后的长描述", message)
        self.assertIn("──────────", message)
        self.assertEqual(self.service.summary_warning, "")
        self.assertEqual(self.service._summary_cooldown, 0.0)
        self.assertEqual(self.store.summary(stale_id)["state"], "failed")
        self.assertEqual(self.store.summary(fresh_id)["state"], "ready")

    async def test_binary_only_pr_skip_does_not_block_next_pr_summary(self):
        binary_id = self.enqueue("pr-binary", kind="pull-request")
        code_id = self.enqueue("pr-code", kind="pull-request")

        async def read(event):
            if event["id"] == binary_id:
                return {"files": [{"filename": "icon.png", "patch": ""}]}
            return pull_context()

        self.service.client.pull_request_context = AsyncMock(side_effect=read)
        await self.service.check()
        self.sender.assert_awaited_once()
        self.assertEqual(self.store.summary(binary_id)["state"], "failed")
        self.assertEqual(self.store.summary(code_id)["state"], "ready")
        self.assertEqual(self.service.summary_warning, "")

    async def test_github_outage_during_pr_read_still_trips_summary_cooldown(self):
        self.enqueue("pr-outage-1", kind="pull-request")
        self.enqueue("pr-outage-2", kind="pull-request")
        self.service.client.pull_request_context = AsyncMock(
            side_effect=GitHubError(
                "GitHub 服务暂时不可用", retry_at=9999999999.0, status=503
            )
        )
        await self.service.check()
        self.summarizer.assert_awaited_once()
        self.sender.assert_awaited_once()
        self.assertTrue(self.service.summary_warning)
        self.assertGreater(self.service._summary_cooldown, 0.0)
        self.assertEqual(self.service.cooldown_until, 9999999999.0)

    async def test_pr_context_timeout_is_cancelled_and_original_is_sent(self):
        self.enqueue(kind="pull-request")
        cancelled = asyncio.Event()

        async def never_finishes(*args):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.service.client.pull_request_context = AsyncMock(side_effect=never_finishes)
        self.settings.value.ai_summary_timeout = 0.01
        await self.service.check()
        self.assertTrue(cancelled.is_set())
        self.summarizer.assert_awaited_once()
        self.assertTrue(self.sender.call_args.args[1].endswith("/pull/7"))
        self.assertEqual(self.store.counts("test-owner")["sent"], 1)

    async def test_send_retry_reuses_summary_after_database_reopen(self):
        event_id = self.enqueue()
        self.sender.side_effect = RuntimeError("QQ offline")
        await self.service.check()
        self.assertEqual(self.store.events("test-owner")[0]["status"], "failed")
        self.store.close()
        self.store = Store(self.root / "bridge.sqlite3")
        self.service.store = self.store
        self.store.retry("test-owner", self.settings.value.target_umo, event_id)
        self.sender.side_effect = None
        await self.service.check()
        self.summarizer.assert_awaited_once()
        self.assertEqual(self.sender.await_count, 2)
        self.assertEqual(self.store.events("test-owner")[0]["status"], "sent")

    async def test_model_failure_does_not_fail_notification_or_leak_provider_exception(
        self,
    ):
        event_id = self.enqueue()
        self.summarizer.side_effect = RuntimeError(
            "provider Authorization: fake-provider-secret"
        )
        await self.service.check()
        self.assertEqual(self.store.counts("test-owner")["sent"], 1)
        self.assertNotIn("AI 总结", self.sender.call_args.args[1])
        self.assertNotIn("fake-provider-secret", str(self.service.status()))
        self.assertEqual(self.store.summary(event_id)["state"], "failed")

    async def test_model_timeout_falls_back_and_send_retry_does_not_reinvoke_model(
        self,
    ):
        event_id = self.enqueue()

        async def slow(*args):
            raise asyncio.TimeoutError()

        self.summarizer.side_effect = slow
        self.sender.side_effect = RuntimeError("offline")
        await self.service.check()
        self.store.retry("test-owner", self.settings.value.target_umo, event_id)
        self.service._summary_cooldown = 0
        self.sender.side_effect = None
        await self.service.check()
        self.summarizer.assert_awaited_once()
        self.assertNotIn("AI 总结", self.sender.call_args.args[1])

    async def test_generation_is_actually_cancelled_when_timeout_expires(self):
        self.enqueue()
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def never_finishes(*args):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.summarizer.side_effect = never_finishes
        # 缩短测试时钟；生产配置仍限制为 3–60 秒。
        self.settings.value.ai_summary_timeout = 0.01
        await self.service.check()
        self.assertTrue(started.is_set())
        self.assertTrue(cancelled.is_set())
        self.assertEqual(self.sender.await_count, 1)
        self.assertEqual(self.store.counts("test-owner")["sent"], 1)

    async def test_disabled_and_missing_model_do_not_invoke_summarizer(self):
        self.enqueue()
        self.settings.update({"ai_summary_enabled": False})
        await self.service.check()
        self.summarizer.assert_not_awaited()
        self.settings.update({"ai_summary_enabled": True})
        self.enqueue("event-2")
        self.service.summarizer = None
        await self.service.check()
        self.summarizer.assert_not_awaited()

    async def test_private_and_unknown_visibility_skip_model_by_default(self):
        for index, private in enumerate((True, None)):
            self.enqueue(f"private-{index}", {**self.repo, "private": private})
            await self.service.check()
        self.summarizer.assert_not_awaited()
        self.assertEqual(self.sender.await_count, 2)

    async def test_explicit_opt_in_allows_private_summary(self):
        self.settings.update({"ai_summary_private": True})
        self.enqueue(repo={**self.repo, "private": True})
        await self.service.check()
        self.summarizer.assert_awaited_once()
        self.assertIn("AI 总结", self.sender.call_args.args[1])

    async def test_disabling_summary_hides_cached_summary_on_retry(self):
        event_id = self.enqueue()
        self.sender.side_effect = RuntimeError("offline")
        await self.service.check()
        self.settings.update({"ai_summary_enabled": False})
        self.store.retry("test-owner", self.settings.value.target_umo, event_id)
        self.sender.side_effect = None
        await self.service.check()
        self.assertNotIn("AI 总结", self.sender.call_args.args[1])
        self.summarizer.assert_awaited_once()

    async def test_repo_detail_overrides_stale_public_listing_for_queued_and_new_events(
        self,
    ):
        cfg = self.settings.value
        cfg.monitor_commits = cfg.monitor_issues = cfg.monitor_pull_requests = False
        cfg.monitor_metadata = False
        client = GitHubClient(cfg)
        await self.service.client.close()
        self.service.client = client
        client.list_repositories = AsyncMock(return_value=[self.repo])
        client._request = AsyncMock(return_value=(dict(self.repo), {}))
        client._list = AsyncMock(return_value=[])
        await self.service.check()

        for index, private in enumerate((True, None), start=1):
            with self.subTest(private=private):
                self.enqueue(f"queued-{index}")
                # enqueue() 使用简化快照，恢复真实采集器需要的发布基线。
                baseline = await client.observe(self.repo, None)
                self.store.record(cfg.identity, cfg.target_umo, self.repo, baseline)
                client._request.return_value = ({**self.repo, "private": private}, {})
                client._list.return_value = [
                    {"id": index, "published_at": "2026-11-17T00:00:00Z", "name": "v1"}
                ]
                self.assertEqual(await self.service.check(), {"queued": 1, "sent": 2})
                self.summarizer.assert_not_awaited()
                self.assertIn("修复导入校验", self.sender.call_args.args[1])
                self.assertIn("发布 v1", self.sender.call_args.args[1])
                self.assertIs(
                    self.store.repositories(cfg.identity)[0]["private"], private
                )
                latest = self.store.events(cfg.identity)[0]
                self.store.discover(cfg.identity, [self.repo])
                self.assertFalse(self.store.is_public_event(latest, cfg.identity))

    async def test_repo_becoming_private_does_not_reuse_public_summary(self):
        event_id = self.enqueue()
        self.sender.side_effect = RuntimeError("offline")
        await self.service.check()
        self.store.discover("test-owner", [{**self.repo, "private": True}])
        self.store.retry("test-owner", self.settings.value.target_umo, event_id)
        self.sender.side_effect = None
        await self.service.check()
        self.assertNotIn("AI 总结", self.sender.call_args.args[1])
        self.summarizer.assert_awaited_once()

    async def test_failure_circuit_does_not_block_remaining_queue(self):
        self.enqueue()
        self.enqueue("event-2")
        self.summarizer.side_effect = RuntimeError("offline")
        await self.service.check()
        self.summarizer.assert_awaited_once()
        self.assertEqual(self.sender.await_count, 1)
        message = self.sender.call_args.args[1]
        self.assertEqual(message.count("[GitHub · 代码提交]"), 2)

    async def test_multiple_summaries_are_kept_in_one_merged_message(self):
        first_id = self.enqueue("event-1")
        self.enqueue("event-2")
        self.summarizer.side_effect = ["第一条摘要", "第二条摘要"]

        await self.service.check()

        self.assertEqual(self.summarizer.await_count, 2)
        self.assertEqual(self.sender.await_count, 1)
        message = self.sender.call_args.args[1]
        self.assertLess(message.index("第一条摘要"), message.index("第二条摘要"))
        self.assertEqual(message.count("https://github.com/test-owner/demo"), 2)
        self.assertEqual(self.store.counts("test-owner")["sent"], 2)
        self.assertEqual(self.store.summary(first_id)["summary"], "第一条摘要")

    async def test_failed_merged_batch_retries_once_and_reuses_summaries(self):
        self.enqueue("event-1")
        self.enqueue("event-2")
        self.summarizer.side_effect = ["第一条摘要", "第二条摘要"]
        self.sender.side_effect = RuntimeError("QQ offline")

        await self.service.check()
        failed = self.store.events("test-owner", "failed")
        self.assertEqual(len(failed), 2)
        self.assertEqual(self.sender.await_count, 1)

        self.store.retry("test-owner", self.settings.value.target_umo)
        self.sender.side_effect = None
        await self.service.check()

        self.assertEqual(self.summarizer.await_count, 2)
        self.assertEqual(self.sender.await_count, 2)
        message = self.sender.call_args.args[1]
        self.assertIn("第一条摘要", message)
        self.assertIn("第二条摘要", message)
        self.assertEqual(self.store.counts("test-owner")["sent"], 2)

    async def test_successful_send_with_batch_mark_failure_is_not_auto_retried(self):
        self.enqueue("event-1")
        self.enqueue("event-2")
        original_mark_sent = self.store.mark_sent_many

        def fail_mark_sent(event_ids):
            return (_ for _ in ()).throw(RuntimeError("simulated sqlite commit error"))

        self.store.mark_sent_many = fail_mark_sent
        with self.assertRaisesRegex(RuntimeError, "本地发送状态记录失败"):
            await self.service.check()
        self.assertEqual(self.sender.await_count, 1)
        rows = self.store.events("test-owner", "failed")
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(event["manual_retry"] for event in rows))

        self.store.mark_sent_many = original_mark_sent
        await self.service.check()
        self.assertEqual(self.sender.await_count, 1)
        rows = self.store.events("test-owner", "failed")
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(event["manual_retry"] for event in rows))
        self.assertEqual(self.store.recover_interrupted(), 0)

    async def test_each_merged_group_is_accounted_independently(self):
        for index in range(5):
            self.enqueue(f"group-{index}")
        with self.store.db:
            self.store.db.execute(
                "UPDATE events SET body=? WHERE owner=?",
                ("详细内容" * 800, "test-owner"),
            )
        self.sender.side_effect = [None, RuntimeError("middle group failed"), None]

        await self.service.check()

        self.assertEqual(self.sender.await_count, 3)
        self.assertEqual(
            [
                call.args[1].count("[GitHub · 代码提交]")
                for call in self.sender.call_args_list
            ],
            [2, 2, 1],
        )
        rows = self.store.events("test-owner")
        self.assertEqual(sum(event["status"] == "sent" for event in rows), 3)
        self.assertEqual(sum(event["status"] == "failed" for event in rows), 2)

    async def test_split_event_partial_send_becomes_manual_only(self):
        self.enqueue("oversized")
        original = BridgeService.format_event

        def oversized(event, summary=""):
            return original(event, summary) + "详细内容。" * 1300

        self.service.format_event = oversized
        self.sender.side_effect = [None, RuntimeError("second part failed")]

        await self.service.check()

        self.assertEqual(self.sender.await_count, 2)
        failed = self.store.events("test-owner", "failed")
        self.assertEqual(len(failed), 1)
        self.assertTrue(failed[0]["manual_retry"])
        self.assertIn("部分成功", failed[0]["last_error"])

    async def test_cancellation_during_sender_becomes_manual_only(self):
        self.enqueue("cancel-send")
        self.sender.side_effect = asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            await self.service.check()

        self.sender.assert_awaited_once()
        failed = self.store.events("test-owner", "failed")
        self.assertEqual(len(failed), 1)
        self.assertTrue(failed[0]["manual_retry"])
        self.assertIn("发送期间任务被取消", failed[0]["last_error"])
        self.assertFalse(self.service.running)

    async def test_cancellation_during_summary_keeps_event_pending(self):
        event_id = self.enqueue()
        self.summarizer.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.service.check()
        self.sender.assert_not_awaited()
        self.assertEqual(self.store.events("test-owner")[0]["status"], "pending")
        self.assertIsNone(self.store.summary(event_id))
        self.assertFalse(self.service.running)


class SummarySettingsTests(unittest.TestCase):
    def test_summary_settings_persist_without_token_exposure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = SettingsStore(root)
            store.update(
                {
                    "ai_summary_enabled": False,
                    "ai_summary_provider_id": "test-provider",
                    "ai_summary_timeout": 25,
                    "ai_summary_private": True,
                }
            )
            restored = SettingsStore(root)
            self.assertFalse(restored.value.ai_summary_enabled)
            self.assertEqual(restored.value.ai_summary_provider_id, "test-provider")
            self.assertEqual(restored.value.ai_summary_timeout, 25)
            self.assertTrue(restored.value.ai_summary_private)
            self.assertNotIn("github_token", restored.value.public())

    def test_summary_setting_types_and_timeout_bounds(self):
        for patch in (
            {"ai_summary_enabled": "yes"},
            {"ai_summary_private": 1},
            {"ai_summary_provider_id": []},
            {"ai_summary_timeout": 2},
            {"ai_summary_timeout": 61},
            {"ai_summary_timeout": True},
        ):
            with self.subTest(patch=patch), tempfile.TemporaryDirectory() as temp:
                store = SettingsStore(Path(temp))
                with self.assertRaises(ValueError):
                    store.update(patch)


class SummaryStorageUpgradeTests(unittest.TestCase):
    def test_upgrade_old_database_preserves_existing_notification(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.sqlite3"
            old = sqlite3.connect(path)
            old.execute(
                "CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL)"
            )
            old.execute("INSERT INTO metadata VALUES('fixture','true')")
            old.commit()
            old.close()
            store = Store(path)
            try:
                self.assertTrue(store.meta("fixture"))
                self.assertIsNone(store.summary(1))
                store.save_summary(1, "摘要", "ready")
                self.assertEqual(store.summary(1)["summary"], "摘要")
            finally:
                store.close()

    def test_existing_queue_with_unknown_visibility_is_not_sent_to_model(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.sqlite3"
            repo = {"id": 1, "full_name": "test-owner/demo", "private": False}
            store = Store(path)
            store.discover("test-owner", [repo])
            store.record(
                "test-owner",
                "qq:FriendMessage:123",
                repo,
                Observation(
                    {},
                    [
                        Event(
                            "old", repo["full_name"], "commit", "title", "body", "", ""
                        )
                    ],
                ),
            )
            store.db.execute("DROP TABLE event_visibility")
            store.db.execute("DROP TABLE event_summaries")
            store.db.commit()
            store.close()
            upgraded = Store(path)
            try:
                event = upgraded.queue("test-owner", "qq:FriendMessage:123", 5)[0]
                self.assertEqual(event["title"], "title")
                self.assertFalse(upgraded.is_public_event(event, "test-owner"))
                self.assertIsNone(upgraded.summary(event["id"]))
            finally:
                upgraded.close()
