from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star
from astrbot.core.message.message_event_result import MessageChain


DEFAULT_TEMPLATE = """标题：{run_title}
Actions：{run_url}
触发方式：{trigger_type}
版本：{version}
分支：{branch}
结论：{conclusion}
工件：{artifact_names}

请先登录 GitHub 账号，再打开上面的 Actions 页面，在“工件”区域下载 APK。未登录 GitHub 无法下载 CI 工件。"""

DEFAULT_COMMIT_TEMPLATE = """仓库有新提交：{commit_sha}：{commit_title}
详细信息：{commit_details}
不出意外的话，自动编译结果应该会在10分钟以内自动发出
提交链接：{commit_url}"""


class GitHubRateLimitError(RuntimeError):
    def __init__(self, reset_at: float | None = None):
        super().__init__("GitHub API rate limit exceeded")
        self.reset_at = reset_at


class Main(Star):
    """将 Color lyric GitHub Actions 完成结果发送到指定 QQ 群。"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.context = context
        self.config = config
        self._poll_task: asyncio.Task | None = None
        self._stopping = False

    async def initialize(self) -> None:
        group_ids = self._group_ids()
        if not group_ids:
            logger.info("未配置 QQ 群号，CI 通知插件保持停用，不发送消息。")
            return
        self._stopping = False
        self._poll_task = asyncio.create_task(self._poll_loop())
        logger.info(
            "CI 通知已启用，目标平台：%s，QQ 群：%s",
            self._platform_id(),
            ", ".join(group_ids),
        )

    async def terminate(self) -> None:
        self._stopping = True
        if self._poll_task is not None:
            self._poll_task.cancel()
            await asyncio.gather(self._poll_task, return_exceptions=True)
            self._poll_task = None

    def _group_ids(self) -> list[str]:
        raw = self.config.get("group_ids", None)
        if raw is None or raw == []:
            raw = self.config.get("group_id", "")
        values = raw if isinstance(raw, list) else [raw]
        group_ids: list[str] = []
        for value in values:
            for group_id in re.split(r"[,，\s]+", str(value).strip()):
                if group_id and group_id not in group_ids:
                    group_ids.append(group_id)
        return group_ids

    def _repo(self) -> str:
        owner = str(self.config.get("repository_owner", "Luckyumimi")).strip()
        name = str(self.config.get("repository_name", "Color-lyric")).strip()
        return f"{owner}/{name}"

    def _platform_id(self) -> str:
        configured = str(self.config.get("platform_id", "")).strip()
        if configured:
            return configured
        try:
            instances = list(self.context.platform_manager.platform_insts)
        except Exception:
            return "aiocqhttp"
        preferred: list[str] = []
        others: list[str] = []
        for instance in instances:
            try:
                meta = instance.meta()
                platform_id = str(getattr(meta, "id", "") or "").strip()
                platform_name = str(getattr(meta, "name", "") or "").lower()
            except Exception:
                continue
            if not platform_id:
                continue
            if any(token in platform_name for token in ("qq", "onebot", "cqhttp")):
                preferred.append(platform_id)
            else:
                others.append(platform_id)
        if preferred:
            return preferred[0]
        if len(others) == 1:
            return others[0]
        return "aiocqhttp"

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "astrbot-plugin-terramoor-ci-notifier",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        token = str(self.config.get("github_token", "")).strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def _poll_loop(self) -> None:
        first_poll = True
        while not self._stopping:
            try:
                await self._poll_once(first_poll)
                first_poll = False
            except asyncio.CancelledError:
                raise
            except GitHubRateLimitError as error:
                wait_seconds = max(60, (error.reset_at or time.time() + 300) - time.time() + 5)
                reset_text = datetime.fromtimestamp(
                    time.time() + wait_seconds,
                    timezone.utc,
                ).strftime("%Y-%m-%d %H:%M UTC")
                logger.warning(
                    "GitHub API 已触发限流，暂停请求至 %s。请在配置中填写 GitHub Token 以提高限额。",
                    reset_text,
                )
                try:
                    await asyncio.sleep(wait_seconds)
                except asyncio.CancelledError:
                    raise
                continue
            except Exception:
                logger.exception("检查 GitHub Actions 运行记录失败")
            try:
                await asyncio.sleep(max(30, int(self.config.get("poll_interval_seconds", 60))))
            except asyncio.CancelledError:
                raise

    async def _poll_once(self, first_poll: bool) -> None:
        await self._check_latest_commit(first_poll)
        response = await asyncio.to_thread(
            self._get_json,
            f"https://api.github.com/repos/{self._repo()}/actions/runs?per_page=30",
        )
        workflow_name = str(self.config.get("workflow_name", "构建 Color lyric 安装包")).strip()
        branch = str(self.config.get("branch", "main")).strip()
        conclusions = {
            str(item).strip().lower()
            for item in self.config.get("notify_conclusions", ["success"])
            if str(item).strip()
        }
        candidates = [
            run for run in response.get("workflow_runs", [])
            if run.get("name") == workflow_name
            and run.get("status") == "completed"
            and (not branch or run.get("head_branch") == branch)
            and str(run.get("conclusion", "")).lower() in conclusions
        ]
        candidates.sort(key=lambda run: int(run.get("id", 0)), reverse=True)
        if not candidates:
            return
        latest = candidates[0]
        latest_id = str(latest.get("id", ""))
        group_ids = self._group_ids()
        if not latest_id or not group_ids:
            return
        notified_by_run = await self.get_kv_data("notified_groups_by_run", {})
        if not isinstance(notified_by_run, dict):
            notified_by_run = {}
        previous_id = await self.get_kv_data("last_notified_run_id", "")
        if previous_id and not notified_by_run:
            notified_by_run[str(previous_id)] = group_ids
        if first_poll and not previous_id and not notified_by_run:
            notified_by_run[latest_id] = group_ids
            await self.put_kv_data("notified_groups_by_run", notified_by_run)
            logger.info("已记录现有最新 CI 运行 %s，等待下一次完成后通知。", latest_id)
            return

        notified_groups = {
            str(group_id) for group_id in notified_by_run.get(latest_id, [])
        }
        pending_groups = [group_id for group_id in group_ids if group_id not in notified_groups]
        if not pending_groups:
            return

        artifacts = await asyncio.to_thread(
            self._get_json,
            f"https://api.github.com/repos/{self._repo()}/actions/runs/{latest_id}/artifacts?per_page=100",
        )
        message = self._render_message(latest, artifacts.get("artifacts", []))
        results = await asyncio.gather(
            *(self._send_to_group(group_id, message) for group_id in pending_groups),
            return_exceptions=True,
        )
        sent_groups = {
            group_id
            for group_id, result in zip(pending_groups, results)
            if result is True
        }
        if sent_groups:
            notified_by_run[latest_id] = sorted(notified_groups | sent_groups)
            notified_by_run = dict(list(notified_by_run.items())[-20:])
            await self.put_kv_data("notified_groups_by_run", notified_by_run)
            await self.put_kv_data("last_notified_run_id", latest_id)
        failed_groups = [group_id for group_id in pending_groups if group_id not in sent_groups]
        if failed_groups:
            logger.warning("CI 通知发送失败，将重试群：%s", ", ".join(failed_groups))
        else:
            logger.info("已发送 CI 通知，运行编号：%s，群：%s", latest_id, ", ".join(sorted(sent_groups)))

    async def _check_latest_commit(self, first_poll: bool) -> None:
        commits = await asyncio.to_thread(
            self._get_json,
            f"https://api.github.com/repos/{self._repo()}/commits?per_page=1",
        )
        if not isinstance(commits, list) or not commits:
            return
        commit = commits[0]
        sha = str(commit.get("sha", "")).strip()
        if not sha:
            return
        previous_sha = str(await self.get_kv_data("last_notified_commit_sha", "") or "")
        if not previous_sha:
            await self.put_kv_data("last_notified_commit_sha", sha)
            logger.info("已记录当前最新提交 %s，后续新提交将发送通知。", sha[:7])
            return
        if sha == previous_sha:
            return

        group_ids = self._group_ids()
        if not group_ids:
            return
        notified_by_commit = await self.get_kv_data("notified_groups_by_commit", {})
        if not isinstance(notified_by_commit, dict):
            notified_by_commit = {}
        notified_groups = {str(group_id) for group_id in notified_by_commit.get(sha, [])}
        pending_groups = [group_id for group_id in group_ids if group_id not in notified_groups]
        if not pending_groups:
            await self.put_kv_data("last_notified_commit_sha", sha)
            return

        commit_data = commit.get("commit") or {}
        full_message = str(commit_data.get("message", "")).strip()
        message_lines = full_message.splitlines()
        title = message_lines[0].strip() if message_lines else "（无提交标题）"
        details = "\n".join(message_lines[1:]).strip() or "（无详细说明）"
        short_sha = sha[:7]
        commit_url = str(commit.get("html_url", "")).strip()
        variables: dict[str, Any] = {
            "repo": self._repo(),
            "commit_sha": short_sha,
            "commit_title": title,
            "commit_details": details,
            "commit_url": commit_url,
        }
        custom_variables = self.config.get("custom_variables", {})
        if isinstance(custom_variables, dict):
            variables.update({str(key): value for key, value in custom_variables.items()})
        template = str(self.config.get("commit_message_template", DEFAULT_COMMIT_TEMPLATE))
        try:
            message = template.format_map(_KeepUnknownVariables(variables)).strip()
        except ValueError as error:
            logger.warning("新提交消息模板格式错误，改用默认模板：%s", error)
            message = DEFAULT_COMMIT_TEMPLATE.format_map(
                _KeepUnknownVariables(variables)
            ).strip()

        results = await asyncio.gather(
            *(self._send_to_group(group_id, message) for group_id in pending_groups),
            return_exceptions=True,
        )
        sent_groups = {
            group_id
            for group_id, result in zip(pending_groups, results)
            if result is True
        }
        if sent_groups:
            notified_by_commit[sha] = sorted(notified_groups | sent_groups)
            notified_by_commit = dict(list(notified_by_commit.items())[-20:])
            await self.put_kv_data("notified_groups_by_commit", notified_by_commit)
        failed_groups = [group_id for group_id in pending_groups if group_id not in sent_groups]
        if failed_groups:
            logger.warning(
                "新提交 %s 通知发送失败，将重试群：%s",
                short_sha,
                ", ".join(failed_groups),
            )
        else:
            await self.put_kv_data("last_notified_commit_sha", sha)
            logger.info("已发送新提交通知：%s %s", short_sha, title)

    async def _send_to_group(self, group_id: str, message: str) -> bool:
        try:
            return await self.context.send_message(
                f"{self._platform_id()}:GroupMessage:{group_id}",
                MessageChain([Plain(message)]),
            )
        except Exception:
            logger.exception("向 QQ 群 %s 发送 CI 通知失败", group_id)
            return False

    def _get_json(self, url: str) -> dict[str, Any]:
        request = urllib.request.Request(url, headers=self._headers())
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8", errors="replace")
            remaining = error.headers.get("X-RateLimit-Remaining", "")
            message = body.lower()
            if error.code == 403 and (
                "rate limit" in message or remaining == "0"
            ):
                reset_header = error.headers.get("X-RateLimit-Reset", "")
                try:
                    reset_at = float(reset_header)
                except (TypeError, ValueError):
                    reset_at = None
                raise GitHubRateLimitError(reset_at) from error
            raise RuntimeError(f"GitHub API {error.code}: {body[:200]}") from error

    def _render_message(self, run: dict[str, Any], artifacts: list[dict[str, Any]]) -> str:
        commit = run.get("head_commit") or {}
        artifact_names = ", ".join(
            str(item.get("name", "")).strip()
            for item in artifacts
            if str(item.get("name", "")).strip()
        ) or "无可下载工件"
        variables: dict[str, Any] = {
            "repo": self._repo(),
            "workflow": run.get("name", ""),
            "run_title": self._run_title(run),
            "trigger": run.get("event", ""),
            "trigger_type": self._trigger_type(run.get("event", "")),
            "branch": run.get("head_branch", ""),
            "event": run.get("event", ""),
            "run_id": run.get("id", ""),
            "run_number": run.get("run_number", ""),
            "status": run.get("status", ""),
            "conclusion": run.get("conclusion", ""),
            "version": self._version_from_artifacts(artifact_names),
            "commit_sha": str(run.get("head_sha", ""))[:12],
            "commit_message": commit.get("message", ""),
            "artifact_names": artifact_names,
            "run_url": run.get("html_url", ""),
            "updated_at": self._format_time(run.get("updated_at")),
            "login_hint": "请先登录 GitHub 账号，否则无法下载 CI 工件。",
        }
        custom_variables = self.config.get("custom_variables", {})
        if isinstance(custom_variables, dict):
            variables.update({str(key): value for key, value in custom_variables.items()})
        template = str(self.config.get("message_template", DEFAULT_TEMPLATE))
        try:
            return template.format_map(_KeepUnknownVariables(variables)).strip()
        except ValueError as error:
            logger.warning("消息模板格式错误，改用默认模板：%s", error)
            return DEFAULT_TEMPLATE.format_map(_KeepUnknownVariables(variables)).strip()

    @staticmethod
    def _run_title(run: dict[str, Any]) -> str:
        title = str(run.get("display_title", "") or "").strip()
        if not title:
            commit = run.get("head_commit") or {}
            title = str(commit.get("message", "") or "").splitlines()[0].strip()
        return title or str(run.get("name", "") or "Color lyric CI").strip()

    @staticmethod
    def _trigger_type(event: Any) -> str:
        labels = {
            "workflow_dispatch": "手动运行",
            "push": "提交后自动运行",
            "pull_request": "Pull Request 自动运行",
            "schedule": "定时运行",
            "workflow_run": "工作流联动运行",
            "repository_dispatch": "API 触发运行",
        }
        event_name = str(event or "").strip().lower()
        return labels.get(event_name, event_name or "未知触发方式")

    @staticmethod
    def _format_time(value: Any) -> str:
        if not value:
            return ""
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(
                timezone.utc
            ).strftime("%Y-%m-%d %H:%M UTC")
        except ValueError:
            return str(value)

    @staticmethod
    def _version_from_artifacts(artifact_names: str) -> str:
        for token in artifact_names.split(", "):
            if "-v" in token:
                return token.rsplit("-v", 1)[-1]
        return ""


class _KeepUnknownVariables(dict[str, Any]):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"
