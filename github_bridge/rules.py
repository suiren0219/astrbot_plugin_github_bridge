"""仓库通知规则：只影响后续采集，不改变已落盘通知的投递目标。"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any

EVENT_TYPES = {
    "commits",
    "releases",
    "pull_requests",
    "issues",
    "metadata",
    "actions",
    "pr_reviews",
}
# actions 与 pr_reviews 默认关闭，需要额外的只读权限。
RULE_KEYS = {"events", "branches", "include_prerelease", "labels", "digest"}
KIND_TYPES = {
    "commit": "commits",
    "release": "releases",
    "pull-request": "pull_requests",
    "issue": "issues",
    "issue-event": "issues",
    "comment": "issues",
    "metadata": "metadata",
    "workflow": "actions",
    "pull-comment": "pr_reviews",
    "pull-review": "pr_reviews",
}
LABEL_KINDS = {
    "issue",
    "issue-event",
    "comment",
    "pull-request",
    "pull-comment",
    "pull-review",
}
NAME = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?")


def _strings(value: Any, key: str, maximum: int, length: int) -> list[str]:
    if (
        not isinstance(value, list)
        or len(value) > maximum
        or any(
            not isinstance(item, str)
            or not item.strip()
            or len(item) > length
            or any(ord(char) < 32 or char == "\x7f" for char in item)
            for item in value
        )
    ):
        raise ValueError(f"{key} 必须为最多 {maximum} 项的非空字符串列表")
    return list(dict.fromkeys(item.strip() for item in value))


@lru_cache(maxsize=64)
def parse_rules(raw: str, owner: str) -> dict[str, dict]:
    """解析并校验仓库规则，返回以小写 owner/repo 为键的规则。"""
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("仓库规则必须是有效的 JSON 对象") from None
    if not isinstance(data, dict) or len(data) > 100:
        raise ValueError("仓库规则必须是最多 100 个仓库的 JSON 对象")
    result = {}
    for name, rule in data.items():
        if not NAME.fullmatch(name) or any(
            part in {".", ".."} for part in name.split("/")
        ):
            raise ValueError("仓库规则中的仓库名无效")
        full_name = name if "/" in name else f"{owner}/{name}"
        if not owner or full_name.split("/")[0].casefold() != owner.casefold():
            raise ValueError("仓库规则只允许配置账号名下的仓库")
        key = full_name.casefold()
        if key in result:
            raise ValueError("仓库规则中存在重复仓库")
        if not isinstance(rule, dict) or set(rule) - RULE_KEYS:
            raise ValueError("仓库规则包含不支持的字段")
        normalized = {}
        if "events" in rule:
            types = _strings(rule["events"], "events", len(EVENT_TYPES), 32)
            if set(types) - EVENT_TYPES:
                raise ValueError("仓库规则包含不支持的通知类型")
            normalized["events"] = types
        if "branches" in rule:
            branches = _strings(rule["branches"], "branches", 10, 255)
            if any(
                ".." in branch
                or "@{" in branch
                or branch.startswith(("/", ".", "-"))
                or branch.endswith(("/", ".", ".lock"))
                or any(char.isspace() or char in "\\~^:?*[\\]" for char in branch)
                for branch in branches
            ):
                raise ValueError("branches 须为具体的分支名，最多 10 个")
            normalized["branches"] = branches
        if "include_prerelease" in rule:
            if type(rule["include_prerelease"]) is not bool:
                raise ValueError("include_prerelease 必须为布尔值")
            normalized["include_prerelease"] = rule["include_prerelease"]
        if "labels" in rule:
            normalized["labels"] = _strings(rule["labels"], "labels", 20, 100)
        if "digest" in rule:
            types = _strings(rule["digest"], "digest", len(EVENT_TYPES), 32)
            if set(types) - EVENT_TYPES:
                raise ValueError("digest 包含不支持的通知类型")
            normalized["digest"] = types
        result[key] = normalized
    return result


def labels_match(event, rule: dict) -> bool:
    """未设置标签过滤时全部放行；设置后，带标签的事件须命中任一标签。"""
    required = rule.get("labels", [])
    if not required or event.kind not in LABEL_KINDS:
        return True
    actual = {str(label).casefold() for label in event.metadata.get("labels", [])}
    return any(label.casefold() in actual for label in required)
