"""GitHub Actions 与 PR 评审的只读采集：首次静音，只通知构建失败、恢复和新的评审动态。"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

from .github import GitHubError, _date, _id, _iso
from .models import Event

FAILURES = {"failure", "timed_out", "action_required", "startup_failure"}
TRACK_LIMIT = 10
TRACK_DAYS = 7
ACTIVE_PR_LIMIT = 20
REVIEW_MEMORY = 100
REVIEW_ACTIONS = {
    "APPROVED": "批准",
    "CHANGES_REQUESTED": "要求修改",
    "COMMENTED": "评论",
    "DISMISSED": "撤销评审",
}


def _labels(item: dict) -> list[str]:
    return [
        label["name"]
        for label in item.get("labels") or []
        if isinstance(label, dict) and isinstance(label.get("name"), str)
    ]


class ActivityCollector:
    def __init__(self, client):
        self.client = client

    @staticmethod
    def _run(item: Any) -> dict:
        if not isinstance(item, dict):
            raise GitHubError("GitHub 构建记录格式无效，未推进游标")
        identity = _id(item)
        attempt = item.get("run_attempt")
        workflow_id = item.get("workflow_id")
        branch = item.get("head_branch")
        name = item.get("name")
        status = item.get("status")
        actor = item.get("actor")
        sha = item.get("head_sha")
        if (
            type(attempt) is not int
            or attempt < 1
            or type(workflow_id) is not int
            or workflow_id <= 0
            or not isinstance(branch, str)
            or not branch
            or not isinstance(name, str)
            or not name
            or not isinstance(status, str)
            or not status
        ):
            raise GitHubError("GitHub 构建记录缺少有效字段，未推进游标")
        _date(item.get("created_at"))
        conclusion = item.get("conclusion")
        if status == "completed" and not isinstance(conclusion, str):
            raise GitHubError("GitHub 构建记录缺少运行结果，未推进游标")
        return {
            "id": identity,
            "attempt": attempt,
            "status": status,
            "conclusion": conclusion if status == "completed" else None,
            "combo": f"{workflow_id}:{branch}",
            "workflow": name,
            "branch": branch,
            "event": item.get("event") if isinstance(item.get("event"), str) else "",
            "actor": actor.get("login") if isinstance(actor, dict) else None,
            "sha": sha if isinstance(sha, str) else "",
            "created_at": item["created_at"],
            "updated_at": item.get("updated_at") or item["created_at"],
        }

    @staticmethod
    def _tracked(old: dict | None, sampled_at: str) -> dict[str, dict]:
        """恢复仍在跟踪的运行；超过保留期的失败不再等待恢复，避免长期占用请求额度。"""
        result: dict[str, dict] = {}
        earliest = _date(sampled_at) - timedelta(days=TRACK_DAYS)
        for item in (old or {}).get("tracked", []):
            if not isinstance(item, dict):
                continue
            combo, identity, attempt = (
                item.get("combo"),
                item.get("id"),
                item.get("attempt"),
            )
            try:
                first_seen = _date(item.get("since"))
            except GitHubError:
                continue
            if (
                isinstance(combo, str)
                and combo
                and type(identity) is int
                and identity > 0
                and type(attempt) is int
                and attempt >= 1
                and first_seen >= earliest
            ):
                result[combo] = {
                    "id": identity,
                    "attempt": attempt,
                    "notified": item.get("notified")
                    if isinstance(item.get("notified"), str)
                    else "",
                    "since": _iso(first_seen),
                }
        return result

    def _event(self, repo: dict, run: dict, failure: bool) -> Event:
        return self.client._event(
            repo,
            "workflow",
            f"workflow-{'failure' if failure else 'recovery'}:{run['id']}:{run['attempt']}",
            f"CI {'失败' if failure else '已恢复'}：{run['branch']} · {run['workflow']}",
            (
                f"结果：{run['conclusion']}（第 {run['attempt']} 次运行）"
                if failure
                else "同一工作流分支在最近一次失败后已成功运行。"
            )
            + f"\n工作流：{run['workflow']}\n分支：{run['branch']} · 触发：{run['event']}"
            f" · 执行人：{run['actor'] or '未知'}\n提交：{run['sha'][:12]}",
            run["updated_at"],
            f"https://github.com/{repo['full_name']}/actions/runs/{run['id']}",
            metadata={
                "action": "failure" if failure else "recovery",
                "branch": run["branch"],
                "actor": run["actor"] or "",
                "workflow": run["workflow"],
            },
        )

    def _settle(
        self,
        repo: dict,
        run: dict,
        combo: str,
        tracked: dict[str, dict],
        events: list[Event],
        sampled_at: str,
    ) -> None:
        prior = tracked.get(combo)
        if run["status"] != "completed":
            tracked[combo] = {
                "id": run["id"],
                "attempt": run["attempt"],
                "notified": prior["notified"] if prior else "",
                "since": prior["since"] if prior else sampled_at,
            }
        elif run["conclusion"] in FAILURES:
            mark = f"{run['id']}:{run['attempt']}"
            # 同一次失败只通知一次；重跑后再次失败会生成新的通知。
            if not prior or prior["notified"] != mark:
                events.append(self._event(repo, run, True))
            tracked[combo] = {
                "id": run["id"],
                "attempt": run["attempt"],
                "notified": mark,
                "since": prior["since"] if prior else sampled_at,
            }
        else:
            if prior and prior["notified"]:
                events.append(self._event(repo, run, False))
            tracked.pop(combo, None)

    async def actions(
        self, repo: dict, old: dict | None, sampled_at: str
    ) -> tuple[dict, list[Event]]:
        path = f"/repos/{repo['full_name']}/actions/runs"
        since = old["since"] if old else _iso(_date(sampled_at) - timedelta(seconds=60))
        runs: dict[int, dict] = {}
        async for page in self.client._pages(
            path, {"created": f">={since}", "per_page": 100}
        ):
            if not isinstance(page, list):
                raise GitHubError("GitHub 构建列表响应无效，未推进游标")
            for item in page:
                run = self._run(item)
                previous = runs.get(run["id"])
                if previous is None or run["attempt"] > previous["attempt"]:
                    runs[run["id"]] = run
        state = self.client._since_state(runs, old, sampled_at)
        high = old.get("high_id", 0) if old else 0
        tracked = self._tracked(old, sampled_at)
        events: list[Event] = []

        # 轮询仍在运行或失败未恢复的记录，覆盖重跑和移出时间窗口后才结束的运行。
        for combo in list(tracked):
            try:
                data, _ = await self.client._request(
                    "GET", f"{path}/{tracked[combo]['id']}"
                )
            except GitHubError as exc:
                if exc.status == 404:
                    tracked.pop(combo, None)
                    continue
                raise
            run = self._run(data)
            if run["id"] != tracked[combo]["id"]:
                raise GitHubError("GitHub 构建记录身份不一致，未推进游标")
            self._settle(repo, run, combo, tracked, events, sampled_at)

        # 首次只建立基线；之后列表里出现的都是上次检查之后新建的运行。
        if old is not None:
            for identity in sorted(runs):
                if identity > high:
                    self._settle(
                        repo,
                        runs[identity],
                        runs[identity]["combo"],
                        tracked,
                        events,
                        sampled_at,
                    )
        kept = sorted(tracked.items(), key=lambda entry: entry[1]["id"])[-TRACK_LIMIT:]
        return {
            **state,
            "tracked": [{"combo": combo, **item} for combo, item in kept],
        }, events

    async def reviews(
        self, repo: dict, old: dict | None, sampled_at: str
    ) -> tuple[dict, list[Event]]:
        name = repo["full_name"]
        path = f"/repos/{name}"
        since = old["since"] if old else _iso(_date(sampled_at) - timedelta(seconds=60))
        cutoff = _date(since)
        pulls: dict[int, dict] = {}
        reached_history = False
        async for page in self.client._pages(
            path + "/pulls",
            {"state": "open", "sort": "updated", "direction": "desc", "per_page": 100},
        ):
            if not isinstance(page, list):
                raise GitHubError("GitHub PR 列表响应无效，未推进游标")
            for item in page:
                number = item.get("number") if isinstance(item, dict) else None
                if type(number) is not int or number < 1:
                    raise GitHubError("GitHub PR 列表缺少有效编号，未推进游标")
                if _date(item.get("updated_at")) < cutoff:
                    reached_history = True
                    break
                pulls[number] = item
            if reached_history:
                break

        events: list[Event] = []
        high = old.get("high_id", 0) if old else 0
        known = old.get("pulls") if old and isinstance(old.get("pulls"), dict) else {}
        old_states = (
            old.get("states") if old and isinstance(old.get("states"), dict) else {}
        )
        seen: dict[str, str] = {}
        states: dict[str, dict[str, str]] = {}
        # 评审须逐个 PR 读取，因此每轮只查看窗口内最近更新的 PR；
        # 新评审会刷新 PR 的更新时间，时间未变的 PR 不再重复读取。
        for number in sorted(
            pulls, key=lambda n: (_date(pulls[n]["updated_at"]), n), reverse=True
        )[:ACTIVE_PR_LIMIT]:
            pull = pulls[number]
            stamp = _iso(_date(pull["updated_at"]))
            prior = old_states.get(str(number))
            if not isinstance(prior, dict):
                prior = {}
            seen[str(number)] = stamp
            if known.get(str(number)) == stamp:
                states[str(number)] = prior
                continue
            labels = _labels(pull)
            reviews = await self.client._list(
                path + f"/pulls/{number}/reviews", {"per_page": 100}
            )
            if not isinstance(reviews, list):
                raise GitHubError("GitHub PR 评审响应无效，未推进游标")
            current: dict[str, str] = {}
            for review in reviews:
                if not isinstance(review, dict):
                    raise GitHubError("GitHub PR 评审响应无效，未推进游标")
                identity = _id(review)
                state = review.get("state")
                if state not in REVIEW_ACTIONS and state != "PENDING":
                    continue
                current[str(identity)] = state
                if old is None:
                    continue
                previous = prior.get(str(identity))
                submitted = previous == "PENDING" and state in REVIEW_ACTIONS
                dismissed = (
                    bool(previous) and previous != state and state == "DISMISSED"
                )
                # 待提交的评审只记状态，正式提交时再通知。
                if state in REVIEW_ACTIONS and (
                    identity > high or submitted or dismissed
                ):
                    user = review.get("user")
                    actor = user.get("login") if isinstance(user, dict) else None
                    submitted_at = review.get("submitted_at") or sampled_at
                    _date(submitted_at)
                    events.append(
                        self.client._event(
                            repo,
                            "pull-review",
                            f"pull-review:{identity}:{state}",
                            f"{REVIEW_ACTIONS[state]} PR #{number} · {actor or '未知用户'}",
                            review.get("body") or "",
                            submitted_at,
                            f"https://github.com/{name}/pull/{number}"
                            f"#pullrequestreview-{identity}",
                            metadata={
                                "labels": labels,
                                "number": number,
                                "action": state,
                                "actor": actor or "",
                            },
                        )
                    )
            states[str(number)] = dict(
                sorted(current.items(), key=lambda entry: int(entry[0]))[
                    -REVIEW_MEMORY:
                ]
            )
            high = max([high, *(int(key) for key in current)])

        # 代码行评论来自仓库级端点，一次请求覆盖全部 PR。
        params: dict = {"sort": "created", "direction": "asc"}
        if old:
            params["since"] = since
        comments = self.client._dedup(
            await self.client._list(path + "/pulls/comments", params)
        )
        comment_high = old.get("comment_high_id", 0) if old else 0
        for identity, comment in sorted(comments.items()):
            if old is None or identity <= comment_high:
                continue
            target = urlsplit(str(comment.get("pull_request_url") or ""))
            match = re.fullmatch(re.escape(path) + r"/pulls/([1-9][0-9]*)", target.path)
            if not match or target.query:
                raise GitHubError("代码评论的 PR 地址与仓库不一致，未推进游标")
            number = int(match[1])
            pull = pulls.get(number) or {}
            user = comment.get("user")
            created = comment.get("created_at")
            _date(created)
            events.append(
                self.client._event(
                    repo,
                    "pull-comment",
                    f"pull-comment:{identity}",
                    f"PR #{number} 新评论 {pull.get('title', '')}",
                    comment.get("body", ""),
                    created,
                    f"https://github.com/{name}/pull/{number}#discussion_r{identity}",
                    metadata={
                        "labels": _labels(pull),
                        "number": number,
                        "actor": user.get("login") if isinstance(user, dict) else "",
                    },
                )
            )

        latest = max(
            (_date(pull["updated_at"]) for pull in pulls.values()), default=None
        )
        if latest is not None:
            since = max(since, _iso(latest - timedelta(seconds=60)))
        return {
            "since": since,
            "high_id": high,
            "pulls": seen,
            "states": states,
            "comment_high_id": max([comment_high, *comments]),
        }, events
