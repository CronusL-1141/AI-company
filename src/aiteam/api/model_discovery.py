"""模型发现与默认模型配置 — 模型治理（docs/model-governance-design.md）。

可用模型 = 文件真相源自动拉取：扫本机全部 CC transcript 实际出现过的
message.model（你真实用过的模型就是你可用的模型），零 API 依赖、零硬编码
清单（硬编码清单收不到 deepreasoning-coding-max-4.7 这类第三方接入——实测存在）。

默认启动模型写 Claude Code 配置目录里 settings.json 的顶层 "model" 键（CC 官方
支持，新会话生效）。写入一律落在 API 自己的配置目录，不跟随请求声明的会话目录
（aiteam.api.cc_config_scope：按请求绑定只用于读）。settings.json 是用户全局配置，写保护三层：只动 model 一个键 /
写前备份 / tmp+rename 原子写。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from aiteam.paths import cc_config_dir, own_cc_config_dir
from aiteam.services import managed_paths

_MODEL_RE = re.compile(rb'"model"\s*:\s*"([^"]{2,80})"')
_TAIL_BYTES = 100_000
_SYNTHETIC = "<synthetic>"
# 纯层级别名（非完整模型 ID）——标注 alias，不进默认下拉主列表
_ALIASES = {"opus", "sonnet", "haiku", "fable", "default"}

_cache: dict = {"ts": 0.0, "data": None}
_CACHE_TTL = 60.0


def _projects_dir() -> Path:
    return cc_config_dir() / "projects"


def _settings_path() -> Path:
    """The settings.json holding the default model: the API's own config folder.

    It is written here (set_default_model), so it is never the folder a request
    named (aiteam.api.cc_config_scope); reading the same file keeps the two in step.
    """
    return own_cc_config_dir() / "settings.json"


def scan_available_models(force: bool = False) -> list[dict]:
    """扫描全部主会话 transcript，聚合出现过的模型。

    返回 [{model, file_count, last_seen_ts, alias}]，按 last_seen 降序。
    109 文件实测 ~1s；60s 进程内缓存。
    """
    now = time.time()
    if not force and _cache["data"] is not None and now - _cache["ts"] < _CACHE_TTL:
        return _cache["data"]

    stats: dict[str, dict] = {}
    root = _projects_dir()
    try:
        slug_dirs = [d for d in root.iterdir() if d.is_dir()]
    except OSError:
        return []
    for slug in slug_dirs:
        try:
            files = [f for f in slug.glob("*.jsonl") if f.stat().st_size > 1024]
        except OSError:
            continue
        for f in files:
            try:
                st = f.stat()
                with open(f, "rb") as fh:
                    if st.st_size > _TAIL_BYTES:
                        fh.seek(st.st_size - _TAIL_BYTES)
                    data = fh.read()
            except OSError:
                continue
            seen_here: set[str] = set()
            for m in _MODEL_RE.finditer(data):
                try:
                    model = m.group(1).decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001
                    continue
                if model == _SYNTHETIC or model in seen_here:
                    continue
                seen_here.add(model)
                entry = stats.setdefault(
                    model, {"model": model, "file_count": 0, "last_seen_ts": 0.0}
                )
                entry["file_count"] += 1
                entry["last_seen_ts"] = max(entry["last_seen_ts"], st.st_mtime)

    result = sorted(stats.values(), key=lambda x: x["last_seen_ts"], reverse=True)
    for r in result:
        r["alias"] = r["model"] in _ALIASES
    _cache["ts"] = now
    _cache["data"] = result
    return result


def read_default_model() -> str:
    """读 settings.json 顶层 model 键（未设置返回空串）。"""
    try:
        with open(_settings_path(), encoding="utf-8") as f:
            return str(json.load(f).get("model") or "")
    except Exception:  # noqa: BLE001
        return ""


def set_default_model(model: str) -> dict:
    """写 settings.json 顶层 model 键（空串=移除，恢复 CC 自身默认）。

    三层写保护：只动 model 键 / 写前备份 .bak-aiteam / 经 managed_paths 原子写。
    settings.json 在用户自己的符号链接处时只读不写（设计 §10.4 B 总则：写不跟随链接），
    回报链接与要手动写入的值。
    """
    model = (model or "").strip()
    sp = _settings_path()
    seen = managed_paths.inspect(sp.parent, sp, follow=True)
    if seen.kind in ("unknown", "other"):
        return {"ok": False, "error": f"settings.json 读不出或不是普通文件，拒绝写入: {sp}"}
    try:
        settings = json.loads(seen.data.decode("utf-8")) if seen.data else {}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"settings.json 解析失败，拒绝写入: {exc}"}
    if seen.link is not None:
        where = managed_paths.describe_link(seen.link)
        return {"ok": False, "error": f"settings.json 在你自己的符号链接处（{where}），OS 不往里写；"
                                      f"请在链接指向的文件里手动把 model 设为 {model!r}（空串即删掉该键）"}

    prev = settings.get("model")
    if model:
        settings["model"] = model
    else:
        settings.pop("model", None)
    content = (json.dumps(settings, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    try:
        if seen.present:
            managed_paths.backup(sp.parent, sp, ".bak-aiteam")
        managed_paths.write_bytes(sp.parent, sp, content)
    except OSError as exc:
        return {"ok": False, "error": f"写入失败: {exc}"}
    return {"ok": True, "previous": prev or "", "current": model}
