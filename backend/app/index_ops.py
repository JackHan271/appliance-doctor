# -*- coding: utf-8 -*-
"""知识库语料 manifest、索引版本/蓝绿切换与评估门禁（P1-B10）。

设计要点：
- **manifest**：对语料源文件与分块做确定性指纹（SHA-256），得到 `corpus_version`；
  记录来源/许可/字节数/分块清单，不包含任何密钥。`generated_at` 不参与版本哈希。
- **索引版本**：蓝绿重建把新语料写入带版本后缀的新 collection
  （如 `fault_codes__v1a2b3c4d5e6f`），不 drop 当前 active collection；
  活动指针保存在状态文件（原子 `os.replace` 写入）并镜像到 Redis 专用键
  `index:state`（可用时），实现切换原子性与多实例共享；Redis 不可用回退文件。
- **默认兼容旧集合**：没有 active 指针（或指向的版本不存在）时，沿用
  `vectordb.COLLECTIONS` 的旧 collection 名，不要求立即迁移旧数据。
- **评估门禁**：`switch_version` 默认只允许 `evaluation.status == "passed"` 的
  版本上线；未评估或评估失败拒绝切换并保持 active 不变；`force=True` 显式绕过
  并记录 `forced=True` 结果，供运维审计/文档说明。
- **快照隔离**：检索请求开始时通过 contextvar 固定一个 snapshot；切换指针不会
  影响进行中的查询，新请求才使用新版本。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import settings

BASE_COLLECTIONS: dict[str, str] = {
    "fault_code": "fault_codes",
    "manual": "manual_chunks",
}

MANIFEST_SCHEMA_VERSION = 1
INDEX_STATE_SCHEMA_VERSION = 1
REDIS_STATE_KEY = "index:state"

_STATE_LOCK = threading.RLock()
_VERSION_SAFE_RE = re.compile(r"[^A-Za-z0-9_]")


class IndexErrorBase(RuntimeError):
    """索引运维基础异常。"""


class IndexVersionNotFound(IndexErrorBase):
    """指定的索引版本不存在。"""


class IndexEvaluationError(IndexErrorBase):
    """索引晋升未通过评估门禁。"""


@dataclass(frozen=True)
class IndexSnapshot:
    """一次检索请求使用的索引快照（版本 + 各知识源 collection 名）。"""

    version: str | None
    collections: dict[str, str] = field(default_factory=dict)

    def collection_for(self, source: str) -> str:
        return self.collections.get(source) or BASE_COLLECTIONS.get(source, source)

    def cache_token(self) -> tuple[str, tuple[tuple[str, str], ...]]:
        return (
            self.version or "legacy",
            tuple(sorted(self.collections.items())),
        )


_LEGACY_SNAPSHOT = IndexSnapshot(version=None, collections=dict(BASE_COLLECTIONS))
_current_snapshot: ContextVar[IndexSnapshot | None] = ContextVar("index_snapshot", default=None)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sanitize_version(version: str) -> str:
    return _VERSION_SAFE_RE.sub("_", str(version).strip()) or "unknown"


def version_collection(source: str, version: str) -> str:
    base = BASE_COLLECTIONS.get(source, source)
    return f"{base}__v{sanitize_version(version)}"


def manifest_path() -> Path:
    return Path(settings.corpus_manifest_path)


def state_path() -> Path:
    return Path(settings.index_state_path)


def atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- 索引状态 / 版本

def default_index_state() -> dict[str, Any]:
    return {
        "schema_version": INDEX_STATE_SCHEMA_VERSION,
        "active_version": None,
        "previous_version": None,
        "versions": {},
    }


def _redis_client() -> Any | None:
    """读取运行时 Redis 客户端（未配置/不可用返回 None）；不触碰 checkpoint。"""
    try:
        from .runtime.store import _get_redis

        return _get_redis()
    except Exception:  # noqa: BLE001
        return None


def load_index_state(path: Path | None = None) -> dict[str, Any]:
    """读取索引状态；优先显式 path（测试/文件），否则 Redis 镜像→文件→默认。"""
    lock_target = path or state_path()
    with _STATE_LOCK:
        if path is None:
            client = _redis_client()
            if client is not None:
                try:
                    raw = client.get(REDIS_STATE_KEY)
                    if raw:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            return _normalize_state(parsed)
                except Exception:  # noqa: BLE001
                    pass
        try:
            if lock_target.exists():
                parsed = json.loads(lock_target.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    return _normalize_state(parsed)
        except (OSError, ValueError):
            pass
        return default_index_state()


def _normalize_state(raw: Mapping[str, Any]) -> dict[str, Any]:
    state = default_index_state()
    state["active_version"] = raw.get("active_version")
    state["previous_version"] = raw.get("previous_version")
    versions = raw.get("versions")
    if isinstance(versions, Mapping):
        state["versions"] = {str(k): dict(v) for k, v in versions.items() if isinstance(v, Mapping)}
    return state


def save_index_state(state: Mapping[str, Any], path: Path | None = None) -> None:
    target = path or state_path()
    data = _normalize_state(state)
    with _STATE_LOCK:
        atomic_write_json(target, data)
        if path is None:
            client = _redis_client()
            if client is not None:
                try:
                    client.set(REDIS_STATE_KEY, json.dumps(data, ensure_ascii=False, sort_keys=True))
                except Exception:  # noqa: BLE001
                    pass


def snapshot_for_version(version: str | None, state: Mapping[str, Any] | None = None) -> IndexSnapshot:
    if not version:
        return _LEGACY_SNAPSHOT
    st = state or load_index_state()
    meta = (st.get("versions") or {}).get(version)
    if not isinstance(meta, Mapping):
        return _LEGACY_SNAPSHOT
    raw_collections = meta.get("collections")
    collections: dict[str, str] = {}
    if isinstance(raw_collections, Mapping):
        collections = {str(k): str(v) for k, v in raw_collections.items() if v}
    if not collections:
        return _LEGACY_SNAPSHOT
    return IndexSnapshot(version=version, collections=collections)


def active_snapshot(state: Mapping[str, Any] | None = None) -> IndexSnapshot:
    st = state or load_index_state()
    return snapshot_for_version(st.get("active_version"), st)


@contextmanager
def index_snapshot(version: str | None = None) -> Iterator[IndexSnapshot]:
    """绑定一次请求/构建使用的索引快照；version=None 时读取当前 active。"""
    snap = snapshot_for_version(version) if version is not None else active_snapshot()
    token = _current_snapshot.set(snap)
    try:
        yield snap
    finally:
        _current_snapshot.reset(token)


def current_snapshot() -> IndexSnapshot | None:
    return _current_snapshot.get()


@contextmanager
def bind_snapshot(snapshot: IndexSnapshot) -> Iterator[IndexSnapshot]:
    """把已解析的 snapshot 绑定到当前执行上下文（保证一次请求内快照一致）。"""
    token = _current_snapshot.set(snapshot)
    try:
        yield snapshot
    finally:
        _current_snapshot.reset(token)


def register_version(
    version: str,
    collections: Mapping[str, str],
    *,
    manifest_hash: str = "",
    corpus_version: str | None = None,
    evaluation: Mapping[str, Any] | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    """登记一个已构建的索引版本（不切换 active）。"""
    with _STATE_LOCK:
        state = load_index_state(path)
        state["versions"][version] = {
            "version": version,
            "collections": dict(collections),
            "manifest_hash": manifest_hash,
            "corpus_version": corpus_version or version,
            "evaluation": dict(evaluation) if isinstance(evaluation, Mapping) else None,
            "built_at": _now_iso(),
            "activated_at": None,
        }
        save_index_state(state, path)
        return state


def record_evaluation(version: str, evaluation: Mapping[str, Any], path: Path | None = None) -> dict[str, Any]:
    with _STATE_LOCK:
        state = load_index_state(path)
        meta = state["versions"].get(version)
        if not isinstance(meta, dict):
            raise IndexVersionNotFound(f"索引版本不存在：{version}")
        meta["evaluation"] = dict(evaluation)
        meta["evaluated_at"] = _now_iso()
        save_index_state(state, path)
        return state


def switch_version(
    version: str,
    *,
    evaluation: Mapping[str, Any] | None = None,
    force: bool = False,
    path: Path | None = None,
) -> dict[str, Any]:
    """把 active 指针切到指定版本（蓝绿上线）；默认要求评估通过。

    返回 {"active_version", "previous_version", "forced", "evaluation"}。
    失败抛 IndexVersionNotFound / IndexEvaluationError，active 保持不变。
    """
    with _STATE_LOCK:
        state = load_index_state(path)
        meta = state["versions"].get(version)
        if not isinstance(meta, dict):
            raise IndexVersionNotFound(f"索引版本不存在：{version}")
        if evaluation is not None:
            meta["evaluation"] = dict(evaluation)
            meta["evaluated_at"] = _now_iso()
        ev = meta.get("evaluation") if isinstance(meta.get("evaluation"), Mapping) else None
        status = str((ev or {}).get("status", "missing"))
        if not force and status != "passed":
            save_index_state(state, path)
            raise IndexEvaluationError(
                f"索引版本 {version} 尚未通过评估（status={status}），拒绝切换；"
                "请先运行评估门禁或显式 force"
            )
        old_active = state.get("active_version")
        if old_active and old_active != version and isinstance(state["versions"].get(old_active), dict):
            state["previous_version"] = old_active
            state["versions"][old_active]["deactivated_at"] = _now_iso()
        state["active_version"] = version
        meta["activated_at"] = _now_iso()
        meta["forced_activation"] = bool(force and status != "passed")
        save_index_state(state, path)
        return {
            "active_version": version,
            "previous_version": state.get("previous_version"),
            "forced": bool(force and status != "passed"),
            "evaluation": dict(ev) if isinstance(ev, Mapping) else None,
        }


def rollback_version(*, path: Path | None = None) -> dict[str, Any]:
    """一键回滚到 previous 版本；返回值同 switch_version。"""
    with _STATE_LOCK:
        state = load_index_state(path)
        previous = state.get("previous_version")
        if not previous or previous not in state["versions"]:
            raise IndexEvaluationError("没有可回滚的上一版本（previous_version 为空）")
        current = state.get("active_version")
        target_meta = state["versions"][previous]
        state["active_version"] = previous
        state["previous_version"] = current if current in state["versions"] else None
        target_meta["activated_at"] = _now_iso()
        save_index_state(state, path)
        return {
            "active_version": previous,
            "previous_version": state.get("previous_version"),
            "forced": False,
            "evaluation": target_meta.get("evaluation"),
        }


# ---------------------------------------------------------------- 语料 manifest

def _file_entry(path: Path, data_dir: Path, *, source: str, license_note: str) -> dict[str, Any]:
    data = path.read_bytes()
    try:
        rel = path.resolve().relative_to(data_dir.resolve()).as_posix()
    except ValueError:
        rel = path.name
    return {
        "path": rel,
        "sha256": sha256_bytes(data),
        "bytes": len(data),
        "source": source,
        "license": license_note,
    }


def normalize_documents(
    docs_by_source: Mapping[str, Sequence[Mapping[str, Any] | str]],
) -> list[dict[str, Any]]:
    """把各知识源分块规范化为 manifest 文档条目（doc_id / content_hash 等）。"""
    entries: list[dict[str, Any]] = []
    for source, docs in docs_by_source.items():
        for index, doc in enumerate(docs):
            if isinstance(doc, str):
                text = doc
                doc_id = f"{source}:{sha256_text(text)[:16]}"
                title = None
                page = None
            else:
                text = str(doc.get("text", ""))
                doc_id = str(doc.get("doc_id") or f"{source}:{sha256_text(text)[:16]}")
                title = doc.get("title")
                page = doc.get("page")
            entries.append(
                {
                    "doc_id": doc_id,
                    "source": str(source),
                    "content_hash": sha256_text(text),
                    "char_len": len(text),
                    "title": title,
                    "page": page,
                }
            )
    entries.sort(key=lambda e: (e["source"], e["doc_id"]))
    return entries


def compute_corpus_version(files: Sequence[Mapping[str, Any]], documents: Sequence[Mapping[str, Any]]) -> str:
    payload = {
        "files": sorted((f.get("path"), f.get("sha256")) for f in files),
        "documents": sorted((d.get("source"), d.get("doc_id"), d.get("content_hash")) for d in documents),
    }
    digest = sha256_text(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return f"v{digest[:12]}"


def build_manifest(
    docs_by_source: Mapping[str, Sequence[Mapping[str, Any] | str]],
    data_dir: Path | None = None,
    *,
    include_manuals: bool = True,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """基于当前实际语料文件与分块生成 manifest（不写入磁盘）。"""
    root = Path(data_dir) if data_dir is not None else Path(settings.data_dir)
    files: list[dict[str, Any]] = []

    codes_dir = root / "fault_codes"
    if codes_dir.exists():
        for path in sorted(codes_dir.glob("*.json")):
            files.append(
                _file_entry(
                    path,
                    root,
                    source="公开维修资料整理",
                    license_note="公开维修资料整理，详见 data/README.md；随仓库分发",
                )
            )

    raw_dir = root / "manuals" / "raw"
    if include_manuals and raw_dir.exists():
        for path in sorted(raw_dir.glob("*.pdf")):
            files.append(
                _file_entry(
                    path,
                    root,
                    source="厂商说明书",
                    license_note="版权归原厂商所有，不随仓库分发，不得商业分发",
                )
            )

    knowledge_dir = root / "knowledge"
    if knowledge_dir.exists():
        for path in sorted(knowledge_dir.glob("*.json")):
            files.append(
                _file_entry(
                    path,
                    root,
                    source="内置公开知识库（原创整理 + 公开来源）",
                    license_note="中文原创整理 CC0-1.0；事实来源与许可见 data/knowledge/README.md；随仓库分发",
                )
            )

    documents = normalize_documents(docs_by_source)
    by_source: dict[str, int] = {}
    for doc in documents:
        by_source[doc["source"]] = by_source.get(doc["source"], 0) + 1

    corpus_version = compute_corpus_version(files, documents)
    return {
        "manifest_version": MANIFEST_SCHEMA_VERSION,
        "corpus_version": corpus_version,
        "generated_at": generated_at or _now_iso(),
        "include_manuals": include_manuals,
        "files": files,
        "document_count": len(documents),
        "source_counts": by_source,
        "documents": documents,
    }


def manifest_content_hash(manifest: Mapping[str, Any]) -> str:
    """manifest 的确定性内容哈希（忽略 generated_at，用于状态记录/校验）。"""
    stable = {
        "manifest_version": manifest.get("manifest_version"),
        "corpus_version": manifest.get("corpus_version"),
        "include_manuals": manifest.get("include_manuals"),
        "files": manifest.get("files"),
        "documents": manifest.get("documents"),
    }
    return sha256_text(json.dumps(stable, ensure_ascii=False, sort_keys=True))


def load_manifest(path: Path | None = None) -> dict[str, Any] | None:
    target = path or manifest_path()
    try:
        if target.exists():
            data = json.loads(target.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None
    return None


def save_manifest(manifest: Mapping[str, Any], path: Path | None = None) -> Path:
    target = path or manifest_path()
    atomic_write_json(target, manifest)
    return target


def compare_manifests(expected: Mapping[str, Any], current: Mapping[str, Any]) -> dict[str, Any]:
    """比较已保存 manifest 与当前语料重建结果，返回差异（不抛异常）。"""
    errors: list[str] = []
    old_docs = {
        str(d.get("doc_id")): d for d in (expected.get("documents") or []) if isinstance(d, Mapping)
    }
    new_docs = {
        str(d.get("doc_id")): d for d in (current.get("documents") or []) if isinstance(d, Mapping)
    }
    added = sorted(set(new_docs) - set(old_docs))
    removed = sorted(set(old_docs) - set(new_docs))
    changed = sorted(
        doc_id
        for doc_id in set(old_docs) & set(new_docs)
        if old_docs[doc_id].get("content_hash") != new_docs[doc_id].get("content_hash")
    )
    old_files = {str(f.get("path")): f.get("sha256") for f in (expected.get("files") or []) if isinstance(f, Mapping)}
    new_files = {str(f.get("path")): f.get("sha256") for f in (current.get("files") or []) if isinstance(f, Mapping)}
    files_added = sorted(set(new_files) - set(old_files))
    files_removed = sorted(set(old_files) - set(new_files))
    files_changed = sorted(k for k in set(old_files) & set(new_files) if old_files[k] != new_files[k])
    if expected.get("corpus_version") != current.get("corpus_version"):
        errors.append("manifest corpus_version 不一致")
    if added or removed or changed:
        errors.append(
            f"文档分块差异：added={len(added)} removed={len(removed)} changed={len(changed)}"
        )
    if files_added or files_removed or files_changed:
        errors.append(
            f"源文件差异：added={len(files_added)} removed={len(files_removed)} changed={len(files_changed)}"
        )
    if expected.get("include_manuals") != current.get("include_manuals"):
        errors.append("include_manuals 标记不一致")
    return {
        "ok": not errors,
        "errors": errors,
        "diff": {
            "added": added,
            "removed": removed,
            "changed": changed,
            "files_added": files_added,
            "files_removed": files_removed,
            "files_changed": files_changed,
        },
    }


# ---------------------------------------------------------------- 评估门禁辅助

DEFAULT_MIN_RECALL_AT_3 = 0.5


def evaluate_retrieval_for_version(
    version: str,
    *,
    retriever: Any | None = None,
    gold: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """对指定索引版本跑检索金标 IR 评估（可注入 retriever；无服务时返回 not_run）。"""
    from eval.retrieval import evaluate_retrieval, load_gold

    def _version_retriever(query: str, top_k: int) -> list[str]:
        with index_snapshot(version):
            from .rag import retrieve

            return list(retrieve(query, top_k=top_k))

    fn = retriever or _version_retriever
    return evaluate_retrieval(gold or load_gold(), fn)


def evaluate_retrieval_result(
    result: Mapping[str, Any] | None,
    *,
    min_recall_at_3: float = DEFAULT_MIN_RECALL_AT_3,
) -> dict[str, Any]:
    """把检索 IR 评估结果转换为门禁结论（passed/failed）。"""
    if not isinstance(result, Mapping):
        return {"status": "failed", "reasons": ["缺少评估结果"], "metrics": None}
    status = str(result.get("status") or "missing")
    raw_metrics = result.get("metrics")
    metrics: Mapping[str, Any] = raw_metrics if isinstance(raw_metrics, Mapping) else {}
    if status != "ok":
        return {
            "status": "failed",
            "reasons": [f"检索评估未成功：{result.get('reason') or status}"],
            "metrics": dict(metrics) if metrics else None,
        }
    try:
        recall3 = float(metrics.get("recall@3", 0.0))
    except (TypeError, ValueError):
        recall3 = 0.0
    passed = recall3 >= float(min_recall_at_3)
    return {
        "status": "passed" if passed else "failed",
        "reasons": [] if passed else [f"recall@3={recall3:.4f} < {min_recall_at_3}"],
        "metrics": {"recall@3": recall3, "mrr": metrics.get("mrr")},
        "thresholds": {"min_recall_at_3": float(min_recall_at_3)},
        "evaluated_at": _now_iso(),
    }


def evaluate_eval_report(
    report: Mapping[str, Any] | None,
    *,
    min_usable_accuracy: float = 0.90,
    min_level_accuracy: float = 0.90,
) -> dict[str, Any]:
    """检查一份评估报告 summary 是否满足索引晋升门禁。

    红档/危险漏报沿用 `eval/gate_config.json` 阈值；可用率与等级准确率在缺少
    在线基线报告时使用保守绝对下限（默认 0.90，可由调用方覆盖），避免把历史
    基线本身误判为不通过。
    """
    if not isinstance(report, Mapping) or not isinstance(report.get("summary"), Mapping):
        return {"status": "failed", "reasons": ["评估报告缺少 summary"], "metrics": None}
    from eval.gate import load_gate_config

    cfg = load_gate_config()
    summary = report["summary"]
    reasons: list[str] = []
    try:
        red_accuracy = float(summary.get("red_accuracy", 0.0))
        dangerous_miss = float(summary.get("dangerous_miss", 1e9))
        usable_accuracy = float(summary.get("usable_accuracy", 0.0))
        level_accuracy = float(summary.get("level_accuracy", 0.0))
    except (TypeError, ValueError):
        return {"status": "failed", "reasons": ["评估报告指标非数值"], "metrics": None}
    if red_accuracy < cfg["min_red_accuracy"]:
        reasons.append(f"red_accuracy={red_accuracy} < {cfg['min_red_accuracy']}")
    if dangerous_miss > cfg["max_dangerous_miss"]:
        reasons.append(f"dangerous_miss={dangerous_miss} > {cfg['max_dangerous_miss']}")
    if usable_accuracy < float(min_usable_accuracy):
        reasons.append(f"usable_accuracy={usable_accuracy} < {min_usable_accuracy}")
    if level_accuracy < float(min_level_accuracy):
        reasons.append(f"level_accuracy={level_accuracy} < {min_level_accuracy}")
    return {
        "status": "passed" if not reasons else "failed",
        "reasons": reasons,
        "metrics": {
            "red_accuracy": red_accuracy,
            "dangerous_miss": dangerous_miss,
            "usable_accuracy": usable_accuracy,
            "level_accuracy": level_accuracy,
        },
        "thresholds": {
            "min_red_accuracy": cfg["min_red_accuracy"],
            "max_dangerous_miss": cfg["max_dangerous_miss"],
            "min_usable_accuracy": float(min_usable_accuracy),
            "min_level_accuracy": float(min_level_accuracy),
        },
        "report_live_rerun": (report.get("meta") or {}).get("live_rerun") if isinstance(report.get("meta"), Mapping) else None,
        "evaluated_at": _now_iso(),
    }


def promote_version(
    version: str,
    *,
    evaluation: Mapping[str, Any] | None = None,
    eval_report: Mapping[str, Any] | None = None,
    force: bool = False,
    path: Path | None = None,
) -> dict[str, Any]:
    """评估通过后切换 active；eval_report 会先转为门禁结论。"""
    if evaluation is None and eval_report is not None:
        evaluation = evaluate_eval_report(eval_report)
    return switch_version(version, evaluation=evaluation, force=force, path=path)


def index_status(path: Path | None = None) -> dict[str, Any]:
    """返回当前索引状态（供管理端/CLI 展示；不读取向量数据）。"""
    state = load_index_state(path)
    active_version = state.get("active_version")
    snap = snapshot_for_version(active_version, state)
    versions = state.get("versions") or {}
    summary = []
    for ver in sorted(versions):
        meta = versions[ver]
        summary.append(
            {
                "version": ver,
                "collections": meta.get("collections") or {},
                "built_at": meta.get("built_at"),
                "activated_at": meta.get("activated_at"),
                "evaluation_status": ((meta.get("evaluation") or {}) if isinstance(meta.get("evaluation"), Mapping) else {}).get("status", "missing"),
                "is_active": ver == active_version,
                "is_previous": ver == state.get("previous_version"),
            }
        )
    return {
        "active_version": active_version,
        "previous_version": state.get("previous_version"),
        "active_collections": snap.collections if active_version else dict(BASE_COLLECTIONS),
        "using_legacy_collections": not bool(active_version and active_version in versions),
        "versions": summary,
    }
