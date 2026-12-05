"""Durable, single-request state machine; independent of the OCI SDK."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable


class StateError(Exception):
    pass


class GuardError(Exception):
    pass


class ProviderError(Exception):
    """A service response. The message is kept in memory and never logged."""

    def __init__(self, status: int | None, code: str = "", message: str = "", retry_after: int = 0):
        super().__init__(code)
        self.status = status
        self.code = code or ""
        self.message = message or ""
        self.retry_after = max(0, retry_after)


@dataclass(frozen=True)
class Event:
    kind: str
    delay: int = 0
    rate_limited: bool = False


def _retry_event(kind: str, exc: Exception, default_delay: int = 180) -> Event:
    if isinstance(exc, ProviderError) and exc.status == 429:
        return Event(kind, max(120, exc.retry_after), rate_limited=True)
    return Event(kind, default_delay)


def spec_digest(spec: dict[str, Any]) -> str:
    data = json.dumps(spec, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def new_state(spec: dict[str, Any], task_id: str) -> dict[str, Any]:
    return {
        "version": 1,
        "phase": "ready",
        "task_id": task_id,
        "spec": spec,
        "spec_sha256": spec_digest(spec),
        "pending": None,
        "instance_id": None,
        "reason": None,
        "last_error": None,
        "failed_instances": [],
        "ever_running": False,
        "start_pending": None,
    }


def validate_state(state: Any) -> None:
    if not isinstance(state, dict) or state.get("version") != 1:
        raise StateError("状态文件版本或格式无效")
    if state.get("phase") not in {"ready", "pending", "created", "done", "halted"}:
        raise StateError("状态文件包含未知阶段")
    if not isinstance(state.get("task_id"), str) or not state["task_id"]:
        raise StateError("状态文件缺少任务标记")
    if not isinstance(state.get("spec"), dict) or state.get("spec_sha256") != spec_digest(state["spec"]):
        raise StateError("创建参数缺失或已变更")
    if "task_id" in state["spec"] and state["spec"]["task_id"] != state["task_id"]:
        raise StateError("任务标记与创建参数不一致")
    if state["phase"] == "pending":
        pending = state.get("pending")
        if not isinstance(pending, dict) or not pending.get("token") or not pending.get("started_at"):
            raise StateError("待恢复请求缺少令牌或时间")
    if state["phase"] in {"created", "done"} and not state.get("instance_id"):
        raise StateError("已创建状态缺少实例标识")
    if not isinstance(state.get("failed_instances", []), list):
        raise StateError("失败实例记录无效")
    if not isinstance(state.get("ever_running", False), bool):
        raise StateError("实例运行记录无效")
    start = state.get("start_pending")
    if start is not None and (not isinstance(start, dict) or not start.get("token")
                              or not start.get("started_at") or not isinstance(start.get("accepted"), bool)):
        raise StateError("待恢复的启动请求无效")


class StateStore:
    """Replace the state only after flushing a complete new JSON file."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def load(self) -> dict[str, Any]:
        try:
            with self.path.open("r", encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, ValueError) as exc:
            raise StateError("状态文件不存在、无法读取或已损坏") from exc
        validate_state(state)
        return state

    def save(self, state: dict[str, Any]) -> None:
        validate_state(state)
        tmp_name = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent,
                prefix=".state-", suffix=".tmp", delete=False,
            ) as f:
                tmp_name = f.name
                json.dump(state, f, ensure_ascii=False, sort_keys=True, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, self.path)
            tmp_name = None
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except FileNotFoundError:
                    pass


def _out_of_capacity(exc: ProviderError) -> bool:
    # Oracle documents Compute's InternalError + "Out of host capacity".
    message = " ".join(exc.message.lower().split())
    return (
        exc.code.lower() in {"internalerror", "outofhostcapacity"}
        and ("out of host capacity" in message or "out of capacity for shape" in message)
    )


def _fatal(exc: ProviderError) -> bool:
    return exc.status in {400, 401, 403, 404} or exc.code.lower() in {
        "limitexceeded", "quotaexceeded", "invalidparameter", "notauthenticated",
        "notauthorizedorresourcealreadyexists"
    }


def _error_detail(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, ProviderError):
        code = exc.code if re.fullmatch(r"[A-Za-z0-9_]{1,80}", exc.code) else "UnknownServiceError"
        status = exc.status if isinstance(exc.status, int) and 100 <= exc.status <= 599 else None
        return {"kind": "service", "status": status, "code": code}
    name = type(exc).__name__
    if not re.fullmatch(r"[A-Za-z0-9_]{1,80}", name):
        name = "UnexpectedError"
    return {"kind": "local_or_network", "type": name}


class Engine:
    """A single durable logical task; the provider is replaceable by a fake."""

    TOKEN_MAX_AGE = timedelta(hours=23)

    def __init__(
        self, store: StateStore, provider: Any,
        now: Callable[[], datetime] | None = None,
        token_factory: Callable[[], str] | None = None,
        task_id_factory: Callable[[], str] | None = None,
        authorize: Callable[[dict[str, Any], bool], None] | None = None,
    ):
        self.store = store
        self.provider = provider
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.token_factory = token_factory or (lambda: str(uuid.uuid4()))
        self.task_id_factory = task_id_factory or (lambda: str(uuid.uuid4()))
        self.authorize = authorize

    def _halt(self, state: dict[str, Any], reason: str, exc: Exception | None = None) -> Event:
        state["phase"] = "halted"
        state["reason"] = reason
        if exc is not None:
            state["last_error"] = _error_detail(exc)
        self.store.save(state)
        return Event(reason)

    def _created(self, state: dict[str, Any], instance_id: str) -> Event:
        if not isinstance(instance_id, str) or not instance_id:
            return Event("unknown_result", 180)
        state["instance_id"] = instance_id
        state["phase"] = "created"
        state["pending"] = None
        state["reason"] = None
        state["last_error"] = None
        self.store.save(state)
        return Event("created")

    def _try_launch(self, state: dict[str, Any], *, fresh: bool) -> Event:
        if self.authorize is not None:
            try:
                self.authorize(state["spec"], True)
            except GuardError:
                if fresh:
                    state["phase"] = "ready"
                    state["pending"] = None
                    self.store.save(state)
                return Event("authorization_required")
        try:
            instance_id = self.provider.launch(state["spec"], state["pending"]["token"])
        except ProviderError as exc:
            state["last_error"] = _error_detail(exc)
            if exc.code.lower() == "invalidatedretrytoken":
                return self._halt(state, "token_invalidated", exc)
            if fresh and _out_of_capacity(exc):
                state["phase"] = "ready"
                state["pending"] = None
                self.store.save(state)
                return Event("out_of_capacity", 180)
            if fresh and exc.status == 429:
                # 429 rejected this first request; back off before a new one.
                state["phase"] = "ready"
                state["pending"] = None
                self.store.save(state)
                return _retry_event("rate_limited", exc)
            if _fatal(exc):
                return self._halt(state, "service_rejected", exc)
            self.store.save(state)
            return _retry_event("unknown_result", exc)
        except Exception as exc:
            # A transport failure or an unexpected SDK error may follow acceptance.
            state["last_error"] = _error_detail(exc)
            self.store.save(state)
            return Event("unknown_result", 180)
        return self._created(state, instance_id)

    def _recover_failed_instance(self, state: dict[str, Any]) -> Event:
        if state.get("ever_running", False):
            return self._halt(state, "failed_recovery_unverified")
        try:
            verdict = self.provider.failed_launch_status(state["spec"], state["instance_id"], state["task_id"])
        except GuardError as exc:
            return self._halt(state, "failed_recovery_unverified", exc)
        except ProviderError as exc:
            if _fatal(exc):
                return self._halt(state, "failed_recovery_unverified", exc)
            state["last_error"] = _error_detail(exc)
            self.store.save(state)
            return _retry_event("failed_recovery_retry", exc)
        except Exception as exc:
            state["last_error"] = _error_detail(exc)
            self.store.save(state)
            return Event("failed_recovery_retry", 180)
        if verdict == "waiting":
            return Event("failed_recovery_retry", 180)
        if verdict != "retryable":
            return self._halt(state, "failed_recovery_unverified")
        task_id = self.task_id_factory()
        if not isinstance(task_id, str) or not task_id or task_id == state["task_id"]:
            return self._halt(state, "failed_recovery_unverified")
        history = state.setdefault("failed_instances", [])
        history.append({"task_id": state["task_id"], "instance_id": state["instance_id"],
                        "reason": "provisioning_internal_error"})
        state["task_id"] = task_id
        state["spec"] = dict(state["spec"], task_id=task_id)
        state["spec_sha256"] = spec_digest(state["spec"])
        state.update({"phase": "ready", "instance_id": None, "pending": None, "start_pending": None,
                      "ever_running": False, "reason": None, "last_error": None})
        # A crash before the atomic replacement keeps the failed instance, not a new request.
        self.store.save(state)
        return Event("failed_instance_retry_ready", 180)

    def _start_stopped_instance(self, state: dict[str, Any]) -> Event:
        if state.get("ever_running", False):
            return self._halt(state, "instance_start_unverified")
        if self.authorize is not None:
            try:
                self.authorize(state["spec"], False)
            except GuardError:
                return Event("authorization_required")
        pending = state.get("start_pending")
        if pending is None:
            now = self.now()
            if now.tzinfo is None:
                return self._halt(state, "invalid_request_time")
            pending = {"token": self.token_factory(), "started_at": now.astimezone(timezone.utc).isoformat(),
                       "accepted": False}
            state["start_pending"] = pending
            self.store.save(state)
        try:
            started = datetime.fromisoformat(pending["started_at"])
            now = self.now()
            if started.tzinfo is None or now.tzinfo is None:
                raise ValueError("time zone missing")
            age = now - started
        except (TypeError, ValueError):
            return self._halt(state, "invalid_request_time")
        if age < timedelta(0) or age >= self.TOKEN_MAX_AGE:
            return self._halt(state, "instance_start_unverified")
        if pending["accepted"]:
            # Never repeat an accepted action while OCI still reports STOPPED.
            if age >= timedelta(minutes=10):
                return self._halt(state, "instance_start_unverified")
            return Event("instance_start_waiting", 60)
        try:
            self.provider.start_instance(state["spec"], state["instance_id"], pending["token"])
        except GuardError as exc:
            return self._halt(state, "instance_start_unverified", exc)
        except ProviderError as exc:
            if exc.code.lower() == "invalidatedretrytoken" or _fatal(exc):
                return self._halt(state, "instance_start_unverified", exc)
            state["last_error"] = _error_detail(exc)
            self.store.save(state)
            return _retry_event("instance_start_retry", exc)
        except Exception as exc:
            state["last_error"] = _error_detail(exc)
            self.store.save(state)
            return Event("instance_start_retry", 180)
        pending["accepted"] = True
        state["last_error"] = None
        self.store.save(state)
        return Event("instance_start_requested", 20)

    def step(self) -> Event:
        state = self.store.load()
        if state["phase"] == "halted":
            if state.get("reason") == "instance_failed" and state.get("instance_id"):
                return self._recover_failed_instance(state)
            return Event("halted")
        if state["phase"] == "done":
            return Event("done")
        if state["phase"] == "created":
            try:
                observation = self.provider.observe(state["spec"], state["instance_id"])
            except ProviderError as exc:
                state = self.store.load()
                if _fatal(exc):
                    return self._halt(state, "instance_check_failed", exc)
                state["last_error"] = _error_detail(exc)
                self.store.save(state)
                return _retry_event("instance_check_retry", exc, default_delay=60)
            except Exception as exc:
                state = self.store.load()
                state["last_error"] = _error_detail(exc)
                self.store.save(state)
                return Event("instance_check_retry", 60)
            # The running callback may have persisted evidence before an email attempt.
            state = self.store.load()
            if observation == "waiting":
                if state.get("last_error"):
                    state["last_error"] = None
                    self.store.save(state)
                return Event("instance_starting", 20)
            if observation == "terminating":
                return Event("instance_terminating", 20)
            if observation == "terminated":
                return self._recover_failed_instance(state)
            if observation == "stopped":
                return self._start_stopped_instance(state)
            if observation == "failed":
                return self._halt(state, "instance_failed")
            if observation not in {"ssh_ok", "ssh_failed", "ssh_unverified"}:
                return self._halt(state, "instance_check_failed")
            state["phase"] = "done"
            state["reason"] = observation
            state["last_error"] = None
            self.store.save(state)
            return Event(observation)

        if state["phase"] == "pending":
            try:
                found = self.provider.find_task_instances(state["spec"], state["task_id"])
            except ProviderError as exc:
                if _fatal(exc):
                    return self._halt(state, "reconcile_failed", exc)
                state["last_error"] = _error_detail(exc)
                self.store.save(state)
                return _retry_event("reconcile_retry", exc)
            except Exception as exc:
                # Never submit another request while reconciliation is unavailable.
                state["last_error"] = _error_detail(exc)
                self.store.save(state)
                return Event("reconcile_retry", 180)
            if len(found) > 1:
                return self._halt(state, "multiple_task_instances")
            if len(found) == 1:
                return self._created(state, found[0])
            try:
                started = datetime.fromisoformat(state["pending"]["started_at"])
                now = self.now()
                if started.tzinfo is None or now.tzinfo is None:
                    raise ValueError("time zone missing")
                age = now - started
            except (TypeError, ValueError):
                return self._halt(state, "invalid_request_time")
            if age < timedelta(0) or age >= self.TOKEN_MAX_AGE:
                return self._halt(state, "token_expired_or_clock_changed")
            # A prior attempt may have succeeded even if the list is still empty.
            # Even a later capacity error cannot justify a fresh token here.
            return self._try_launch(state, fresh=False)

        try:
            if self.provider.find_conflicts(state["spec"], state["task_id"]):
                return self._halt(state, "existing_instance")
        except GuardError as exc:
            return self._halt(state, "preflight_failed", exc)
        except ProviderError as exc:
            if _fatal(exc):
                return self._halt(state, "preflight_failed", exc)
            state["last_error"] = _error_detail(exc)
            self.store.save(state)
            return _retry_event("preflight_retry", exc)
        except Exception as exc:
            state["last_error"] = _error_detail(exc)
            self.store.save(state)
            return Event("preflight_retry", 180)
        started = self.now()
        if started.tzinfo is None:
            return self._halt(state, "invalid_request_time")
        state["phase"] = "pending"
        state["last_error"] = None
        state["pending"] = {
            "token": self.token_factory(),
            "started_at": started.astimezone(timezone.utc).isoformat(),
        }
        # A crash from this point onwards must resume this same request.
        self.store.save(state)
        return self._try_launch(state, fresh=True)
