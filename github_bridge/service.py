from __future__ import annotations

import asyncio
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from astrbot.api import logger

from . import __version__
from .rules import KIND_TYPES
from .settings import Settings, SettingsStore
from .storage import LeaseLost, Store

Sender = Callable[[str, str], Awaitable[None]]
MAX_NOTIFICATION_CHARS = 3500
NOTIFICATION_SEPARATOR = "\n\n──────────\n\n"
DIGEST_LIMIT = 500
ISSUE_REF = re.compile(
    # 接受完整链接、从地址栏复制的 github.com/... 以及 仓库#编号。
    r"^(?:(?:https?://)?(?:www\.)?github\.com/)?"
    r"([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)(?:/issues/|#)([1-9][0-9]*)"
    r"(?:[/?#].*)?$",
    re.I,
)


class _PRSummarySkipped(Exception):
    """Single-PR content or version mismatch; do not trip global LLM cooldown."""


class BridgeService:
    def __init__(
        self,
        settings: SettingsStore,
        store: Store,
        sender: Sender,
        client_factory=None,
        summarizer=None,
    ):
        self.settings = settings
        self.store = store
        self.sender = sender
        self.summarizer = summarizer
        self.summary_warning = ""
        self._summary_cooldown = 0.0
        if client_factory is None:
            from .github import GitHubClient

            client_factory = GitHubClient
        self.client_factory = client_factory
        self.client = self.client_factory(settings.value)
        self.running = False
        self.last_error = ""
        self.last_check = store.meta("last_check")
        self.next_check: float | None = None
        self.cooldown_until = 0.0
        self._holder = secrets.token_hex(16)
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._close_task: asyncio.Task | None = None
        self._closed = False
        self._check_lock = asyncio.Lock()

    def safe_error(self, error: Exception) -> str:
        value = str(error) or type(error).__name__
        token = self.settings.value.github_token
        if token:
            value = value.replace(token, "[已隐藏]")
        value = re.sub(r"(?:github_pat_|gh[pousr]_)[A-Za-z0-9_]+", "[已隐藏]", value)
        value = re.sub(
            r"(?i)(authorization|bearer|token|password)[=: ]+[^\s,;]+",
            r"\1=[已隐藏]",
            value,
        )
        return value[:400]

    async def start(self) -> None:
        if not self._closed and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._loop(), name="github-bridge-monitor")

    async def close(self) -> None:
        if self._close_task is None:
            self._closed = True
            self._wake.set()
            self._close_task = asyncio.create_task(self._shutdown())
        await asyncio.shield(self._close_task)

    async def _shutdown(self) -> None:
        try:
            if self._task is not None:
                self._task.cancel()
                await asyncio.gather(self._task, return_exceptions=True)
        finally:
            async with self._check_lock:
                try:
                    await self.client.close()
                finally:
                    try:
                        self.store.release(self._holder)
                    finally:
                        self.store.close()

    async def _loop(self) -> None:
        while not self._closed:
            cfg = self.settings.value
            self._wake.clear()
            delay = cfg.poll_interval
            if cfg.enabled:
                # 子任务取消只结束本轮；取消监控任务本身仍向外传播。
                (result,) = await asyncio.gather(self.check(), return_exceptions=True)
                if isinstance(result, asyncio.CancelledError):
                    self.last_error = "本轮检查被取消，将在下一轮继续"
                    logger.warning(f"GitHub Bridge {self.last_error}")
                elif isinstance(result, Exception):
                    self.last_error = self.safe_error(result)
                    logger.warning(f"GitHub Bridge 检查失败：{self.last_error}")
                self.next_check = time.time() + delay
            else:
                self.next_check = None
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    def request_check(self) -> None:
        if not self.settings.value.enabled:
            raise ValueError("请先启用监控；连通测试可在暂停时使用")
        if self.running:
            raise ValueError("本轮检查仍在进行中")
        if time.time() < self.cooldown_until:
            raise ValueError("GitHub 正在限流，恢复时间前不会重复请求")
        self._wake.set()

    async def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        if self._check_lock.locked():
            raise ValueError("检查正在进行，请稍后保存配置")
        async with self._check_lock:
            previous = self.settings.value
            value = self.settings.update(patch)
            if value != previous:
                await self.client.close()
                self.client = self.client_factory(value)
                self.last_error = ""
                if (
                    value.ai_summary_enabled != previous.ai_summary_enabled
                    or value.ai_summary_provider_id != previous.ai_summary_provider_id
                ):
                    self.summary_warning = ""
                    self._summary_cooldown = 0.0
                if (
                    not value.digest_enabled
                    or value.repository_rules != previous.repository_rules
                ):
                    # 日报关闭或规则变化后，暂存的事件不再等待，转为普通待发通知。
                    self.store.release_digest(previous.identity)
                self._wake.set()
        return value.public()

    async def test_connection(self) -> dict[str, Any]:
        if not self.settings.value.github_owner:
            raise ValueError("请先保存自己的 GitHub 用户名")
        if not self.settings.value.github_token:
            raise ValueError("请先保存 GitHub Token")
        if time.time() < self.cooldown_until:
            raise ValueError("GitHub 限流中，请等待恢复后测试")
        client = self.client_factory(self.settings.value)
        try:
            return await client.test_connection()
        except Exception as exc:
            self._rate_error(exc)
            raise ValueError(self.safe_error(exc)) from None
        finally:
            await client.close()

    def _rate_error(self, error: Exception) -> bool:
        retry_at = getattr(error, "retry_at", None)
        if retry_at:
            self.cooldown_until = max(self.cooldown_until, float(retry_at))
            return True
        return False

    async def check(self) -> dict[str, int]:
        if self._closed or self._check_lock.locked():
            return {"queued": 0, "sent": 0}
        async with self._check_lock:
            cfg = self.settings.value
            if not cfg.enabled:
                return {"queued": 0, "sent": 0}
            lease_ttl = max(180, cfg.request_timeout * 3)
            if not self.store.acquire(self._holder, lease_ttl):
                return {"queued": 0, "sent": 0}
            self.running = True
            heartbeat = asyncio.create_task(self._heartbeat(lease_ttl))
            poll = asyncio.create_task(self._poll(cfg))
            try:
                # 续租失败时立即中断本轮，不等 GitHub、模型或发送超时。
                done, _ = await asyncio.wait(
                    (poll, heartbeat), return_when=asyncio.FIRST_COMPLETED
                )
                if heartbeat in done:
                    heartbeat.result()
                    raise LeaseLost("轮询锁续租任务意外停止")
                return poll.result()
            finally:
                poll.cancel()
                heartbeat.cancel()
                try:
                    await asyncio.gather(poll, heartbeat, return_exceptions=True)
                finally:
                    self.running = False
                    self.store.release(self._holder)

    async def _poll(self, cfg: Settings) -> dict[str, int]:
        queued = 0
        failures = []
        self.store.recover_interrupted()
        try:
            if time.time() < self.cooldown_until:
                raise RuntimeError("GitHub 限流退避中，已暂停抓取；已落盘通知仍可投递")
            repos = await self.client.list_repositories()
            repos = [repo for repo in repos if not cfg.excludes(repo["full_name"])]
            self.store.discover(cfg.identity, repos)
            for repo in repos:
                try:
                    previous = self.store.snapshot(cfg.identity, repo["id"])
                    observation = await self.client.observe(repo, previous)
                    queued += self.store.record(
                        cfg.identity,
                        cfg.target_umo,
                        repo,
                        observation,
                        digest=self._digest_filter(cfg, repo["full_name"]),
                    )
                    failures.extend(
                        f"{repo['full_name']}: {note}" for note in observation.warnings
                    )
                except LeaseLost:
                    raise
                except Exception as exc:
                    error = self.safe_error(exc)
                    failures.append(f"{repo['full_name']}: {error}")
                    self.store.record_error(cfg.identity, repo["id"], error)
                    if self._rate_error(exc):
                        break
        except LeaseLost:
            raise
        except Exception as exc:
            failures.append(self.safe_error(exc))
            self._rate_error(exc)

        # GitHub 暂时不可用也继续投递已落盘通知。
        self.store.check_lease()
        sent = await self._deliver(cfg, failures)
        sent += await self._send_digest(cfg, failures)
        completed = time.time()
        self.store.set_meta("last_check", completed)
        self.last_check = completed
        self.last_error = "；".join(failures[:3])
        logger.info(
            f"GitHub Bridge CHECK queued={queued} sent={sent} failures={len(failures)}"
        )
        return {"queued": queued, "sent": sent}

    async def _send_part(self, target: str, message: str) -> None:
        self.store.check_lease()
        await self.sender(target, message)

    async def _deliver(self, cfg: Settings, failures: list[str], batches=None) -> int:
        """按批领取、发送并记账；传入 batches 时发送日报等已选定的通知。"""
        sent = 0
        if batches is None:
            events = self.store.queue(
                cfg.identity, cfg.target_umo, cfg.max_push_per_cycle
            )
            batches = await self._notification_batches(events)
        for parts, message_events in batches:
            event_ids = [event["id"] for event in message_events]
            self.store.mark_sending_many(event_ids)
            sent_parts = 0
            try:
                for message in parts:
                    await asyncio.wait_for(
                        self._send_part(cfg.target_umo, message), timeout=30
                    )
                    sent_parts += 1
            except LeaseLost:
                # 新持有者会在 recover_interrupted 中隔离发送中的批次。
                raise
            except asyncio.CancelledError:
                self._mark_delivery_unknown(
                    event_ids,
                    "发送期间任务被取消，送达状态未知。请核对私聊后手动重试。",
                )
                raise
            except Exception as exc:
                error = self.safe_error(exc)
                uncertain = sent_parts > 0 or isinstance(exc, asyncio.TimeoutError)
                try:
                    if uncertain:
                        self.store.mark_unknown_many(
                            event_ids,
                            "消息发送部分成功或超时，送达状态未知。请核对私聊后手动重试。",
                        )
                    else:
                        self.store.mark_failed_many(event_ids, error)
                except LeaseLost:
                    raise
                except Exception as mark_exc:
                    self._mark_delivery_unknown(
                        event_ids,
                        "发送失败且本地记录异常，送达状态未知。请核对私聊后手动重试。",
                        mark_exc,
                    )
                    raise
                failures.append(f"私聊发送失败：{error}")
                if uncertain:
                    break
            else:
                try:
                    self.store.mark_sent_many(event_ids)
                except LeaseLost:
                    raise
                except Exception as exc:
                    # QQ 已返回成功，禁止把记账故障转换为自动重试。
                    self._mark_delivery_unknown(
                        event_ids,
                        "QQ 已接受消息但本地记账失败，送达状态未知。请核对私聊后手动处理。",
                        exc,
                    )
                    raise RuntimeError(
                        "QQ 已接受通知，但本地发送状态记录失败"
                    ) from None
                sent += len(message_events)
        return sent

    async def _notification_batches(
        self, events: list[dict[str, Any]]
    ) -> list[tuple[list[str], list[dict[str, Any]]]]:
        rendered: list[tuple[str, dict[str, Any]]] = []
        for event in events:
            summary = await self.summarize_event(event)
            rendered.append((self.format_event(event, summary), event))
        return self._pack(rendered)

    @classmethod
    def _pack(
        cls,
        items: list[tuple[str, dict[str, Any]]],
        heading: str = "",
        limit: int = MAX_NOTIFICATION_CHARS,
    ) -> list[tuple[list[str], list[dict[str, Any]]]]:
        """把文本按平台安全长度合并成多条消息，并保留每条消息对应的事件。"""
        batches: list[tuple[list[str], list[dict[str, Any]]]] = []
        current_text: list[str] = []
        current_events: list[dict[str, Any]] = []
        current_length = 0
        for text, event in items:
            separator_length = len(NOTIFICATION_SEPARATOR) if current_text else 0
            if len(text) > limit:
                if current_text:
                    batches.append(
                        ([NOTIFICATION_SEPARATOR.join(current_text)], current_events)
                    )
                    current_text, current_events, current_length = [], [], 0
                batches.append((cls._split_notification(text), [event]))
                continue

            addition = len(text) + separator_length
            if current_text and current_length + addition > limit:
                batches.append(
                    ([NOTIFICATION_SEPARATOR.join(current_text)], current_events)
                )
                current_text, current_events, current_length = [], [], 0
                addition = len(text)
            current_text.append(text)
            current_events.append(event)
            current_length += addition
        if current_text:
            batches.append(
                ([NOTIFICATION_SEPARATOR.join(current_text)], current_events)
            )
        if heading and batches:
            parts, events = batches[0]
            batches[0] = ([heading + "\n\n" + parts[0], *parts[1:]], events)
        return batches

    def _digest_filter(self, cfg: Settings, full_name: str):
        """返回判断事件是否进入日报的函数；未开启日报或未配置该仓库时返回空。"""
        if not cfg.digest_enabled:
            return None
        types = cfg.rule(full_name).get("digest") or []
        if not types:
            return None
        return lambda event: KIND_TYPES.get(event.kind) in types

    @staticmethod
    def _digest_day(cfg: Settings) -> str | None:
        """到达设定的本地时间后返回当天日期，否则返回空。"""
        local = datetime.now(timezone.utc) + timedelta(hours=cfg.digest_utc_offset)
        return local.date().isoformat() if local.hour >= cfg.digest_hour else None

    async def _send_digest(self, cfg: Settings, failures: list[str]) -> int:
        today = self._digest_day(cfg)
        if today is None or self.store.meta("last_digest") == today:
            return 0
        events = self.store.digest_events(cfg.identity, cfg.target_umo, DIGEST_LIMIT)
        if not events:
            self.store.set_meta("last_digest", today)
            return 0
        labels = {
            "commit": "提交",
            "release": "发布",
            "pull-request": "PR",
            "issue": "Issue",
            "issue-event": "Issue",
            "comment": "评论",
            "pull-comment": "PR 评论",
            "pull-review": "PR 评审",
            "metadata": "仓库",
            "workflow": "CI",
        }
        lines = [
            (
                f"[{labels.get(event['kind'], event['kind'])}] {event['repo']} · "
                f"{event['title'][:120]}\n{event['url']}",
                event,
            )
            for event in events
        ]
        heading = f"GitHub 日报 · {today}（{len(events)} 条）"
        if len(events) == DIGEST_LIMIT:
            heading += "，其余动态并入下一次日报"
        # 标题加在首条消息前，预留空间避免超出平台单条上限。
        sent = await self._deliver(
            cfg, failures, self._pack(lines, heading, MAX_NOTIFICATION_CHARS - 300)
        )
        self.store.set_meta("last_digest", today)
        return sent

    @staticmethod
    def _split_notification(text: str) -> list[str]:
        # Preserve every character, including AI summary and URL, when one event
        # alone exceeds the platform-safe message budget.
        pieces: list[str] = []
        remaining = text
        while len(remaining) > MAX_NOTIFICATION_CHARS:
            boundary = remaining.rfind("\n", 0, MAX_NOTIFICATION_CHARS)
            if boundary < 0:
                boundary = MAX_NOTIFICATION_CHARS
            else:
                boundary += 1
            pieces.append(remaining[:boundary])
            remaining = remaining[boundary:]
        if remaining:
            pieces.append(remaining)
        return pieces

    def _mark_delivery_unknown(
        self, event_ids: list[int], message: str, cause: Exception | None = None
    ) -> None:
        try:
            self.store.mark_unknown_many(event_ids, message)
        except Exception as exc:
            logger.error(
                f"GitHub Bridge 无法隔离送达状态未知的批次：{self.safe_error(exc)}"
            )
            if cause is not None:
                raise RuntimeError("通知送达状态未知且无法更新本地队列") from cause

    async def _heartbeat(self, ttl: int) -> None:
        while True:
            await asyncio.sleep(30)
            self.store.renew(self._holder, ttl)

    async def summarize_event(self, event: dict[str, Any]) -> str:
        cfg = self.settings.value
        if event.get("kind") == "metadata":
            from .summary import metadata_summary

            text = metadata_summary(event)
            self.store.save_summary(event["id"], text, "ready")
            return text
        if event.get("kind") == "workflow":
            # 构建通知已写明结果、分支和触发方式，不再调用模型。
            return ""
        if not cfg.ai_summary_enabled or self.summarizer is None:
            return ""
        if not cfg.ai_summary_private and not self.store.is_public_event(
            event, cfg.identity
        ):
            return ""
        cached = self.store.summary(event["id"])
        if cached is not None:
            return cached["summary"]
        if time.time() < self._summary_cooldown:
            return ""
        try:
            from .summary import clean_summary

            async def generate() -> str:
                if event.get("kind") != "pull-request":
                    return await self.summarizer(event, cfg)

                async def read_pr() -> dict[str, Any]:
                    from .github import GitHubError

                    try:
                        context = await self.client.pull_request_context(event)
                    except GitHubError as exc:
                        self._rate_error(exc)
                        # 仅单条 PR 版本/可见性/标识不匹配时跳过本条，不触发全局模型冷却。
                        if exc.retry_at is None and exc.status is None:
                            raise _PRSummarySkipped() from None
                        raise
                    files = context.get("files") if isinstance(context, dict) else None
                    if not isinstance(files, list) or not any(
                        isinstance(item, dict)
                        and isinstance(item.get("patch"), str)
                        and item["patch"].strip()
                        for item in files
                    ):
                        raise _PRSummarySkipped("PR 未提供可分析的代码差异")
                    # 仅在模型请求读取时获取差异，不修改事件或持久化代码。
                    return context

                return await self.summarizer(event, cfg, read_pr=read_pr)

            text = await asyncio.wait_for(generate(), timeout=cfg.ai_summary_timeout)
            if not isinstance(text, str):
                raise ValueError("模型未返回文本摘要")
            text = clean_summary(text, cfg.github_token)
        except _PRSummarySkipped:
            self.store.save_summary(event["id"], "", "failed")
            return ""
        except Exception:
            # 模型故障不影响原始通知；不回显供应商异常，防止其中包含请求和凭据。
            self.summary_warning = (
                "AI 总结暂不可用，已回退为原始通知；稍后会为新通知恢复尝试。"
            )
            self._summary_cooldown = time.time() + 60
            self.store.save_summary(event["id"], "", "failed")
            return ""
        self.store.save_summary(event["id"], text, "ready")
        self.summary_warning = ""
        return text

    @staticmethod
    def format_event(event: dict[str, Any], summary: str = "") -> str:
        kinds = {
            "commit": "代码提交",
            "release": "新 Release",
            "pull-request": "PR 更新",
            "issue": "Issue 动态",
            "issue-event": "Issue 动态",
            "comment": "Issue 评论",
            "pull-comment": "PR 评论",
            "pull-review": "PR 评审",
            "workflow": "CI 构建",
            "metadata": "仓库变化",
            "legacy": "历史通知重试",
        }
        label = kinds.get(event["kind"], event["kind"])
        title = event["title"]
        body = event["body"]
        if event["kind"] == "commit":
            subject, _, details = body.partition("\n")
            subject = subject.rstrip("\r")
            # 兼容已落盘消息：采集器把提交首行同时放进 title 和 body。
            # title 在采集时最多保留 300 字符，正文中的首行可能更长。
            truncated_subject = (
                len(title) == 300
                and title.endswith("…")
                and len(subject) > 300
                and subject.startswith(title[:-1])
            )
            if subject == title.rstrip("\r") or truncated_subject:
                body = details.lstrip("\r\n")
        if event["kind"] == "pull-request":
            if summary:
                body = ""
            else:
                # 兼容旧队列：隐藏采集器生成的技术字段，保留 PR 描述。
                body = re.sub(
                    r"\Ahead SHA: [0-9a-f]{40,64}\r?\n"
                    r"base SHA: [0-9a-f]{40,64}\r?\n"
                    r"状态: (?:open|closed)；草稿: (?:True|False)\r?\n?",
                    "",
                    body,
                )
        elif event["kind"] == "metadata" and summary:
            body = ""
        lines = [f"[GitHub · {label}]", event["repo"], title[:200]]
        if body.strip():
            lines.append(body[:1400])
        if summary:
            lines.append(f"\nAI 总结：{summary}")
        if event["url"]:
            lines.append(event["url"])
        return "\n".join(lines).strip()

    def status(self) -> dict[str, Any]:
        cfg = self.settings.value
        return {
            "version": __version__,
            "enabled": cfg.enabled,
            "ready": bool(cfg.github_owner and cfg.github_token and cfg.target_umo),
            "running": self.running,
            "github_owner": cfg.github_owner,
            "target_umo": cfg.target_umo,
            "poll_interval": cfg.poll_interval,
            "last_check": self.last_check,
            "next_check": self.next_check,
            "last_error": self.last_error,
            "configuration_warning": self.settings.configuration_warning,
            "ai_summary_enabled": cfg.ai_summary_enabled,
            "summary_warning": self.summary_warning,
            "rate_limit": getattr(self.client, "rate_limit", {}),
            "cooldown_until": self.cooldown_until,
            "counts": self.store.counts(cfg.identity),
            "recent_events": self.store.events(cfg.identity, limit=5),
            "preview": False,
        }

    async def _with_client(self, operation):
        """用独立客户端执行一次只读或确认后的写操作，并统一退避和脱敏。"""
        cfg = self.settings.value
        if not cfg.github_owner or not cfg.github_token:
            raise ValueError("请先保存 GitHub 用户名和 Token")
        if time.time() < self.cooldown_until:
            raise ValueError("GitHub 请求正在退避，请稍后再试")
        client = self.client_factory(cfg)
        try:
            return await operation(client)
        except Exception as exc:
            self._rate_error(exc)
            raise ValueError(self.safe_error(exc)) from None
        finally:
            await client.close()

    def _full(self, repo: Any) -> str:
        """仓库名称可用短名称或完整的 owner/repo。"""
        if not isinstance(repo, str) or not repo.strip():
            raise ValueError("请填写仓库名称")
        repo = repo.strip()
        return repo if "/" in repo else f"{self.settings.value.github_owner}/{repo}"

    def parse_issue_ref(self, text: str) -> tuple[str, int]:
        """接受 Issue 链接、仓库#编号或仓库名#编号；越权仓库在请求前拒绝。"""
        match = ISSUE_REF.fullmatch((text or "").strip())
        if not match:
            raise ValueError("请提供 Issue 链接，或 仓库#编号，例如 demo-app#12")
        repo, number = match[1], int(match[2])
        if "/" not in repo:
            repo = f"{self.settings.value.github_owner}/{repo}"
        return repo, number

    async def view_issue(self, repo: str, number: int) -> dict[str, Any]:
        from .issues import IssueGateway

        repo = self._full(repo)

        async def read(client):
            return await IssueGateway(client).get_issue(repo, number)

        return await self._with_client(read)

    async def create_comment(self, repo: str, number: int, body: str) -> dict[str, Any]:
        from .issues import IssueGateway

        if not isinstance(body, str) or not 1 <= len(body.strip()) <= 60000:
            raise ValueError("评论须为 1–60000 个字符")
        repo = self._full(repo)

        async def write(client):
            return await IssueGateway(client).add_comment(repo, number, body.strip())

        return await self._with_client(write)

    async def templates(self, repo: str) -> list[dict[str, Any]]:
        from .issue_templates import IssueTemplates

        name = self._full(repo)
        return await self._with_client(lambda client: IssueTemplates(client).list(name))

    async def resolve_template(self, repo: str, choice: str) -> str:
        """按模板名、文件名或不带扩展名的文件名找到唯一的模板文件。"""
        wanted = (choice or "").strip().casefold()
        if not wanted:
            raise ValueError("请填写模板名")
        items = await self.templates(repo)
        # 解析失败的模板不能生成草稿，只在列表里提示。
        usable = [item for item in items if not item["error"]]
        matched = [
            item["file"]
            for item in usable
            if wanted
            in {
                item["file"].casefold(),
                item["file"].rsplit(".", 1)[0].casefold(),
                item["name"].casefold(),
            }
        ]
        if len(matched) != 1:
            names = (
                "、".join(item["name"] for item in usable)
                or "该仓库没有可用的 Issue 模板"
            )
            raise ValueError(f"模板未找到或不唯一，可用模板：{names}")
        return matched[0]

    async def render_template(
        self, repo: str, filename: str, title: str, body: str
    ) -> dict[str, Any]:
        from .issue_templates import IssueTemplates

        repo = self._full(repo)

        async def render(client):
            return await IssueTemplates(client).render(repo, filename, title, body)

        rendered = await self._with_client(render)
        if len(rendered["body"]) > 6000:
            raise ValueError("模板生成的正文过长，请在管理页的问题工作台中使用该模板")
        return rendered

    async def create_issue(self, repo: str, title: str, body: str) -> dict[str, Any]:
        cfg = self.settings.value
        repo = self._full(repo)
        if not cfg.allows_issue(repo):
            raise ValueError("该仓库不在 issue 允许列表中")
        if not 1 <= len(title.strip()) <= 256 or not 1 <= len(body.strip()) <= 60000:
            raise ValueError("标题须为 1–256 字，正文须为 1–60000 字")
        if not cfg.github_token:
            raise ValueError("请先配置 GitHub Token")
        if time.time() < self.cooldown_until:
            raise ValueError("GitHub 请求正在退避，请稍后再试")
        client = self.client_factory(cfg)
        try:
            return await client.create_issue(repo, title.strip(), body.strip())
        except Exception as exc:
            self._rate_error(exc)
            raise ValueError(self.safe_error(exc)) from None
        finally:
            await client.close()
