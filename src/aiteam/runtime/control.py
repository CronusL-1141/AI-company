"""Coordinate explicit stops and replacements while holding the database startup lock."""

from __future__ import annotations

import time
from pathlib import Path

from aiteam.runtime import center, provider, registry, restart, startup, upgrade
from aiteam.runtime.inspection import failure, rejected
from aiteam.types import RuntimeProvider, RuntimeStatus


def preview_restart(db: Path, url: str, source_root: str, *, deadline: float | None = None) -> RuntimeStatus:
    """Check the candidate without contacting an API or writing coordination records."""
    host, port = registry.local_address(url)
    status = RuntimeStatus(ok=True, state="unavailable", db_path=str(db), url=url, port=port)
    if not port:
        return failure("invalid_address", "无法确定本机服务的原地址。", status)
    plan = restart.preflight(source_root, port, host=host, db_path=db, deadline=deadline)
    if not plan["success"]:
        return _blocked(status, plan)
    return status.model_copy(update={"message": "导入预检完成，未启停服务。", "detail": plan})


def _blocked(status: RuntimeStatus, error: dict) -> RuntimeStatus:
    return failure(error["error"], error["detail"], status, detail={**status.detail, **error})


def _unverified(status: RuntimeStatus) -> RuntimeStatus:
    return failure("ownership_unverified", "无法核实原服务的进程、监听和数据库，未执行停止。", status)


def _stalled_target(db: Path, status: RuntimeStatus) -> bool:
    registered = registry.load(db)
    return bool(
        registered and registered.pid and registered.created_at and registered.url
        and registered.pid == status.pid and registered.created_at == status.created_at
        and registry.local_address(registered.url) == registry.local_address(status.url)
        and registered.manager == status.manager
    )


def _start_replacement(db: Path, stopped: RuntimeStatus, target: RuntimeProvider, version: str,
                       deadline: float) -> RuntimeStatus:
    try:
        result = startup.ensure_locked(db, stopped, capability="api", deadline=deadline, fixed=True,
                                       replacing=True, provider=target, expected_version=version)
    except (OSError, registry.RuntimeConflict) as exc:
        problem = rejected(exc, db)
        result = failure(problem.reason, problem.message, stopped, detail=problem.detail)
    # Read the live declaration before merging the candidate's preflight fields.
    actual_contract = result.detail.get("contract")
    result.detail = {**stopped.detail, **result.detail}
    if not result.ok:
        if stopped.detail["stopped"]:
            result.message = f"旧服务已退出。{result.message}"
        return result
    if (not result.pid or not result.created_at or result.pid == stopped.detail["old_pid"] or result.version != version
            or not result.url or registry.local_address(result.url) != registry.local_address(stopped.url)
            or not result.db_path or not registry.same_database(db, Path(result.db_path))
            or actual_contract != stopped.detail.get("contract")
            or result.provider is None or not provider.same(result.provider, target)):
        return failure("replacement_unverified", "无法确认原地址上的新进程、数据库、版本、接口和启动来源。", result)
    try:
        registry.save(db, result)
    except (OSError, registry.RuntimeConflict) as exc:
        return failure("registration_failed", f"新服务已在原地址就绪，启动来源登记失败（{exc}）。", result)
    result.message = "本机服务已在原地址重新就绪。"
    return result


def _stopped(db: Path, status: RuntimeStatus, detail: dict, paused: bool) -> RuntimeStatus:
    return status.model_copy(update={
        "ok": True, "state": "paused" if paused else "stopped", "reason": "", "paused": paused,
        "pid": None, "created_at": None, "started": False, "db_path": str(db), "detail": detail,
        "message": "本机服务已暂停。" if paused else "本机服务已停止。",
    })


def _management_refusal(status: RuntimeStatus, *, restart_center: bool, replacing: bool,
                        source_root: str) -> RuntimeStatus | None:
    if status.manager == "external":
        return failure("managed", "请通过此服务的原启动入口执行停止或重启。", status)
    if status.manager == "resident" or (status.manager == "center" and not restart_center):
        return startup.managed(status)
    if status.manager == "center" and source_root:
        return failure("managed", "中心节点由 launchd 托管。请用中心节点安装命令更新其启动来源。", status)
    if status.paused and replacing:
        return startup.paused(status)
    return None


def target_verified(db: Path, status: RuntimeStatus, *, stalled: bool = False, expected_pid: int | None,
                    expected_created_at: float | None, deadline: float) -> bool:
    """A deferred request may address only the process lifetime it was given."""
    running = status.state == "running" or stalled
    if not running:
        return expected_pid is None and expected_created_at is None
    if expected_pid is not None and expected_pid != status.pid:
        return False
    if expected_created_at is not None and expected_created_at != status.created_at:
        return False
    if stalled and not _stalled_target(db, status):
        return False
    return bool(restart.pin_process(db, status, deadline, require_lock=stalled))


def _record_stop(db: Path, stopped: RuntimeStatus) -> RuntimeStatus:
    try:
        # The API may have run a candidate whose source was never confirmed.
        registry.save(db, stopped.model_copy(update={"provider": None}))
    except (OSError, registry.RuntimeConflict) as exc:
        return failure("registration_failed", f"本机服务已停止。保存停止状态失败（{exc}）。", stopped)
    return stopped


def change(db: Path, status: RuntimeStatus, *, replacing: bool, force: bool, source_root: str,
           dry_run: bool, expected_pid: int | None, expected_created_at: float | None,
           migrating: bool, deadline: float, pause_on_stop: bool = True,
           automatic: bool = False) -> RuntimeStatus:
    explicit_restart = replacing and not automatic and not migrating
    stalled = explicit_restart and status.reason == "api_not_answering"
    # A newer program can stop or replace a service whose interface it no longer speaks.
    # The old service must still identify itself through the compatible health endpoint.
    # A center only when someone asks for the restart: launchd replaces its process.
    across_contract = (not migrating and not status.paused and upgrade.service_too_old(status)
                       and (status.manager == "on_demand" or status.manager == "center" and explicit_restart))
    if not status.ok and not (stalled or across_contract):
        return status
    if not stalled and status.state not in ("running", "stopped", "paused"):
        return failure("startup_in_progress", "服务尚未就绪，请稍后再执行启停。", status)
    if blocked := _management_refusal(status, restart_center=explicit_restart, replacing=replacing,
                                      source_root=source_root):
        return blocked
    host, port = registry.local_address(status.url)
    if not target_verified(db, status, stalled=stalled, expected_pid=expected_pid,
                           expected_created_at=expected_created_at, deadline=deadline):
        return _unverified(status)

    running = status.state == "running" or stalled
    detail = {"was_running": running, "old_pid": status.pid if running else None,
              "old_version": status.version if running else None, "stopped": False}
    target = None
    if replacing:
        plan = restart.preflight(source_root, port, host=host, db_path=db, deadline=deadline)
        if not plan["success"]:
            return _blocked(status, plan)
        target = RuntimeProvider.model_validate(plan["provider"])
        detail.update(plan)
        if automatic and not upgrade.strictly_newer(status, target, plan["version"]):
            return failure("upgrade_unverified", "无法确认同一安装有更新版本，保留原服务。", status)
    if running and not migrating:
        # A verified in-place upgrade across an interface change may use only
        # the control plane and the checked local snapshot, never an incompatible data route.
        if problem := restart.guard_idle(port, force=force and not automatic, host=host, db_path=db,
                                         deadline=deadline, offline=stalled or across_contract, replacing=replacing):
            return _blocked(status, problem)
    if dry_run:
        return status.model_copy(update={"detail": detail, "message": "预检完成，未启停本机服务。"})
    remaining = deadline - time.monotonic()
    if remaining <= 0 or (automatic and remaining < 8):
        return failure("startup_timeout", "剩余时间不足以完成服务更换，保留原服务。", status)
    if status.manager == "center":
        result = center.restart(db, status, deadline=deadline)
        result.detail = {**detail, **result.detail}
        return result
    if running:
        outcome = restart.stop_local_api(db, status, deadline=deadline, allow_signal=stalled)
        if not outcome["success"]:
            if outcome.get("stopped"):
                stopped = _stopped(db, status, detail, paused=False)
                return _blocked(stopped, {**outcome, "detail": f"旧服务已退出。{outcome['detail']}"})
            return _blocked(status, outcome)
        detail["stopped"] = True
    elif replacing and (problem := restart.release_error(db, status, deadline)):
        return _blocked(status, problem)

    pause = status.paused or (pause_on_stop and not replacing and not migrating)
    stopped = _stopped(db, status, detail, pause)
    if target is None:
        return _record_stop(db, stopped)
    return _start_replacement(db, stopped, target, detail["version"], deadline)
