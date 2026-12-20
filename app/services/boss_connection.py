"""Manage the local BOSS browser and its per-account persistent session."""

from dataclasses import dataclass, field
from functools import partial
from hashlib import sha256
import logging
from shutil import rmtree
from threading import Event, Lock, Thread
import time
from types import SimpleNamespace
from uuid import uuid4

from app.core.errors import AppError
from app.core.telemetry import trace_fields
from app.services.boss_drission import (
    CONNECTION_MARKER, LIST_RESPONSE, LIST_WARNING, collect_more, enrich_job_details, has_account_menu, lock_profile, open_page, open_search,
    LOGIN_EXPIRED, connection_state, parse_job_response, profile_path, read_connection, require_connection, wait_job_packet,
)
from app.services.boss_service import BossJobService, search_url
from app.schemas.jobs import BossSearchInput, JobCard


logger = logging.getLogger("jobpilot")
AUTH_ERRORS = {"BOSS_LOGIN_REQUIRED", "BOSS_VERIFICATION_REQUIRED"}
WAITING = {"waiting", "checking", "cancelling"}


@dataclass
class Login:
    query: BossSearchInput
    id: str = field(default_factory=lambda: uuid4().hex)
    cancel: Event = field(default_factory=Event)
    confirm: Event = field(default_factory=Event)
    state: str = "waiting"
    code: str | None = None
    message: str | None = None
    finished_at: float = 0
    jobs: list[JobCard] | None = None
    warnings: list[str] = field(default_factory=list)


class BossConnections:
    def __init__(self, settings):
        self.settings = settings
        self._lock = Lock()
        self._logins: dict[str, Login] = {}

    def browser_settings(self, owner):
        directory = profile_path(self.settings) / "accounts" / sha256(str(owner).encode()).hexdigest()
        return self.settings.model_copy(update={
            "boss_profile_path": str(directory / "profile"),
            # The legacy CLI profile belongs to no JobPilot account.
            "boss_storage_state_path": str(directory / "storage_state.json"),
        })

    def scoped_service(self, service, owner):
        return SimpleNamespace(
            search=partial(self.search, service, owner),
            detail=partial(self.detail, service, owner),
            is_connected=lambda: self.status(owner)["connected"],
        )

    async def search(self, service, owner, query):
        settings = self.browser_settings(owner)
        profile = profile_path(settings)
        search_url(query)
        with self._lock:
            connection = require_connection(settings)
            trace_fields(boss_operation_id=connection)
            login = self._logins.get(owner)
            if (login and login.id == connection and login.query == query and login.jobs is not None
                    and time.monotonic() - login.finished_at < 120):
                warnings = login.warnings or ([LIST_WARNING] if any(not job.job_description for job in service._filter(login.jobs, query)) else [])
                return service.result(query, login.jobs, warnings)
        try:
            return await service.search(query, browser_settings=settings, connection_id=connection)
        except AppError as exc:
            if exc.code in AUTH_ERRORS:
                with self._lock:
                    marker = profile / CONNECTION_MARKER
                    if read_connection(profile) == connection:
                        marker.unlink(missing_ok=True)
            raise

    async def detail(self, service, owner, card, *, deadline=None):
        settings = self.browser_settings(owner)
        profile = profile_path(settings)
        with self._lock:
            connection = require_connection(settings)
            trace_fields(boss_operation_id=connection)
        try:
            return await service.detail(card, browser_settings=settings, connection_id=connection, deadline=deadline)
        except AppError as exc:
            if exc.code in AUTH_ERRORS:
                with self._lock:
                    if read_connection(profile) == connection:
                        (profile / CONNECTION_MARKER).unlink(missing_ok=True)
            raise

    def status(self, owner):
        with self._lock:
            return self._status(owner)

    def _status(self, owner):
        login = self._logins.get(owner)
        connection, expires_at = connection_state(self.browser_settings(owner))
        connected = connection is not None
        state = login.state if login else "disconnected"
        if state in {"connected", "disconnected"}:
            state = "connected" if connected else "disconnected"
        code, message = (login.code, login.message) if login else (None, None)
        if state == "disconnected" and expires_at is not None:
            code, message = "BOSS_LOGIN_REQUIRED", LOGIN_EXPIRED
        return {
            "connected": connected,
            "expires_at": expires_at,
            "operation_id": login.id if login else None,
            "state": state,
            "code": code,
            "message": message,
        }

    def start(self, owner, query):
        target = search_url(query)
        with self._lock:
            cutoff = time.monotonic() - 600
            self._logins = {key: entry for key, entry in self._logins.items()
                            if not entry.finished_at or entry.finished_at > cutoff}
            if any(entry.state in WAITING for entry in self._logins.values()):
                raise AppError(409, "BOSS_BUSY", "本机正在连接 BOSS 直聘，请先完成或取消当前连接。")
            login = self._logins[owner] = Login(query)
            Thread(target=self._run, args=(owner, target, login), daemon=True).start()
            return self._status(owner)

    def update(self, owner, operation_id, action):
        with self._lock:
            login = self._logins.get(owner)
            if not login or login.id != operation_id:
                raise AppError(404, "BOSS_CONNECTION_NOT_FOUND", "连接操作已结束，请重新连接。")
            if action == "cancel" and login.state in WAITING:
                login.state = "cancelling"
                login.cancel.set()
            elif action == "confirm" and login.state == "waiting":
                login.state = "checking"
                login.confirm.set()
            return self._status(owner)

    def disconnect(self, owner):
        profile = profile_path(self.browser_settings(owner))
        with self._lock:
            login = self._logins.get(owner)
            if login and login.state in WAITING:
                raise AppError(409, "BOSS_BUSY", "请先取消当前连接，等待浏览器关闭。")
            try:
                with lock_profile(profile):
                    if profile.exists():
                        rmtree(profile)
            except OSError:
                raise AppError(409, "BOSS_PROFILE_IN_USE", "请关闭 JobPilot 的 BOSS 浏览器窗口后再断开连接。") from None
            self._logins.pop(owner, None)
            return self._status(owner)

    def close(self):
        with self._lock:
            for login in self._logins.values():
                if login.state in WAITING:
                    login.cancel.set()

    def _run(self, owner, target, login):
        settings = self.browser_settings(owner)
        error = None
        jobs = None
        try:
            with open_page(settings) as page:
                jobs = self._verify(page, target, login)
                if jobs and not login.cancel.is_set():
                    login.warnings = enrich_job_details(page, BossJobService._filter(jobs, login.query),
                                                       time.monotonic() + settings.boss_timeout_seconds, login.cancel)
        except AppError as exc:
            error = (exc.code, exc.message)
        except Exception:
            logger.warning("boss_connection_failed", exc_info=False)
            error = ("BOSS_BROWSER_UNAVAILABLE", "专用浏览器已关闭或连接中断，请重新连接。")
        with self._lock:
            if login.cancel.is_set():
                login.state = "cancelled"
            elif error:
                login.state = "failed"
                login.code, login.message = error
            else:
                marker = profile_path(settings) / CONNECTION_MARKER
                temporary = marker.with_suffix(".tmp")
                try:
                    temporary.write_text(login.id, encoding="utf-8")
                    temporary.replace(marker)
                except OSError:
                    login.state = "failed"
                    login.code = "BOSS_PROFILE_WRITE_FAILED"
                    login.message = "无法保存本机 BOSS 连接，请检查浏览器配置目录。"
                else:
                    login.state = "connected"
                    login.code = login.message = None
                    login.jobs = jobs
            login.finished_at = time.monotonic()

    def _verify(self, page, target, login):
        open_search(page, target, 15)
        deadline = time.monotonic() + 240
        while not login.cancel.is_set() and time.monotonic() < deadline:
            if not (login.confirm.is_set() or has_account_menu(page)):
                login.cancel.wait(1)
                continue
            with self._lock:
                if login.cancel.is_set():
                    return
                login.state = "checking"
            page.listen.start(LIST_RESPONSE)
            try:
                open_search(page, target, 15)
                packet = wait_job_packet(page, min(deadline, time.monotonic() + 18),
                                         distinguish_verification=True, cancel=login.cancel)
                if packet is None:
                    return
                jobs = parse_job_response(packet.response.body)
                # A list can load for guests too. Use the account menu or the
                # user's confirmation plus a salary actually supplied by BOSS.
                if has_account_menu(page) or (login.confirm.is_set() and any(
                    any(character.isdigit() for character in job.salary) for job in jobs
                )):
                    return collect_more(page, login.query, jobs, packet.response.body, deadline, login.cancel)
                raise AppError(409, "BOSS_LOGIN_REQUIRED", "尚未确认 BOSS 登录。请在专用窗口登录，并确认能看到岗位薪资。")
            except AppError as exc:
                if exc.code not in AUTH_ERRORS | {"BOSS_TIMEOUT"}:
                    raise
                with self._lock:
                    if login.cancel.is_set():
                        return
                    login.confirm.clear()
                    login.state = "waiting"
                    login.code, login.message = exc.code, exc.message
            finally:
                page.listen.stop()
            # After a failed probe, let the user complete login before retrying.
            while not login.confirm.is_set() and time.monotonic() < deadline:
                if login.cancel.wait(0.5):
                    return
        if not login.cancel.is_set():
            raise AppError(408, "BOSS_CONNECTION_TIMEOUT", "等待 BOSS 登录超时，请重新连接。")
