import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from github_bridge.panel import MAX_BODY_BYTES, PanelAPI


class Query(dict):
    """模拟 aiohttp 的查询参数：get 可带类型转换。"""

    def get(self, key, default=None, type=None):  # noqa: A002
        value = super().get(key, default)
        return type(value) if type is not None and value is not None else value


class PanelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.request = SimpleNamespace(
            username="admin", body=AsyncMock(return_value=b"{}")
        )
        self.web = SimpleNamespace(
            request=self.request,
            json_response=lambda data, status_code=200: (status_code, data),
            error_response=lambda message, status_code=400: (
                status_code,
                {"error": message},
            ),
        )
        self.service = Mock()
        self.service.safe_error = str
        self.panel = PanelAPI(self.service, web_api=self.web)

    async def test_missing_dashboard_identity_is_rejected_before_business_call(self):
        self.request.username = None
        status, _ = await self.panel.dispatch("GET", "status")
        self.assertEqual(status, 401)
        self.service.status.assert_not_called()

    async def test_request_size_and_json_shape_are_validated_in_production_adapter(
        self,
    ):
        for raw in (b"x" * (MAX_BODY_BYTES + 1), b"invalid json", b"[]"):
            with self.subTest(size=len(raw)):
                self.request.body.return_value = raw
                status, body = await self.panel.dispatch("POST", "settings")
                self.assertEqual(status, 400)
                self.assertIn("error", body)
        self.service.update_settings.assert_not_called()

    async def test_valid_payload_calls_service_and_never_returns_token(self):
        self.request.body.return_value = json.dumps({"poll_interval": 180}).encode()
        self.service.update_settings = AsyncMock(
            return_value={"poll_interval": 180, "token_configured": True}
        )
        status, body = await self.panel.dispatch("POST", "settings")
        self.assertEqual(status, 200)
        self.assertTrue(body["token_configured"])
        self.service.update_settings.assert_awaited_once_with({"poll_interval": 180})

    async def test_check_response_includes_completion_baseline(self):
        self.service.last_check = 100.0
        status, body = await self.panel.dispatch("POST", "check")
        self.assertEqual(status, 200)
        self.assertEqual(body["last_check"], 100.0)
        self.service.request_check.assert_called_once()

    async def test_import_requires_explicit_target_before_loading_history(self):
        self.service.running = False
        self.service.settings.value.target_umo = ""
        self.request.body.return_value = b'{"sent":{},"failed":[]}'
        status, body = await self.panel.dispatch("POST", "import")
        self.assertEqual(status, 400)
        self.assertIn("私聊目标", body["error"])
        self.service.store.import_records.assert_not_called()

    async def test_template_endpoints_pass_repo_and_payload_to_workbench(self):
        self.request.query = Query(repo="owner/demo")
        self.panel.workbench.templates = AsyncMock(return_value=[{"file": "bug.md"}])
        status, body = await self.panel.dispatch("GET", "issue_templates")
        self.assertEqual((status, body), (200, {"items": [{"file": "bug.md"}]}))
        self.panel.workbench.templates.assert_awaited_once_with("owner/demo")
        payload = {
            "repo": "owner/demo",
            "file": "bug.md",
            "title": "标题",
            "body": "说明",
        }
        self.request.body.return_value = json.dumps(payload).encode()
        self.panel.workbench.render_template = AsyncMock(
            return_value={"title": "标题", "body": "正文", "missing": []}
        )
        status, body = await self.panel.dispatch("POST", "issue_template_render")
        self.assertEqual((status, body["missing"]), (200, []))
        self.panel.workbench.render_template.assert_awaited_once_with(payload)
        # 未登录时两个接口都不触达业务层。
        self.panel.workbench.templates.reset_mock()
        self.panel.workbench.render_template.reset_mock()
        self.request.username = None
        self.assertEqual((await self.panel.dispatch("GET", "issue_templates"))[0], 401)
        self.assertEqual(
            (await self.panel.dispatch("POST", "issue_template_render"))[0], 401
        )
        self.panel.workbench.templates.assert_not_awaited()
        self.panel.workbench.render_template.assert_not_awaited()

    async def test_events_filter_accepts_digest_queue(self):
        self.service.settings.value.identity = "admin"
        self.service.store.events = Mock(return_value=[])
        self.request.query = Query(status="digest", limit=50)
        status, _ = await self.panel.dispatch("GET", "events")
        self.assertEqual(status, 200)
        self.service.store.events.assert_called_once_with("admin", "digest", 50)
        self.request.query = Query(status="unknown", limit=50)
        self.assertEqual((await self.panel.dispatch("GET", "events"))[0], 400)
        self.service.store.events.assert_called_once()
