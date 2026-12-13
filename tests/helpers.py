import copy
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

from github_bridge.github import GitHubClient

SAMPLED = "2026-11-16T08:10:00Z"


def soon():
    """采集窗口以当前时间为准：返回稍晚于现在的 UTC 时间。"""
    return (
        (datetime.now(timezone.utc) + timedelta(seconds=5))
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


class FakeClient(GitHubClient):
    """用固定路由替代网络请求，并记录每次请求的路径和参数。"""

    def __init__(self, settings, routes):
        super().__init__(settings)
        self.routes = routes
        self.calls = []
        self._request = AsyncMock(side_effect=self.request)

    async def request(self, method, url, **kwargs):
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        query.update(
            {key: [str(value)] for key, value in (kwargs.get("params") or {}).items()}
        )
        self.calls.append((method, parts.path, query))
        data = self.routes.get(parts.path)
        if data is None:
            raise AssertionError(f"unexpected {method} {url}")
        if isinstance(data, Exception):
            raise data
        if callable(data):
            data = data(query)
            if isinstance(data, Exception):
                raise data
        return copy.deepcopy(data), {}

    def paths(self):
        return [path for _, path, _ in self.calls]
