# -*- coding: utf-8 -*-
"""P1-B10 知识库 manifest / 增量入库 / 蓝绿索引版本 / 评估门禁 离线测试。"""
from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import ingest
from app import cache, index_ops, rag, vectordb
from app.config import settings
from app.main import create_app


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setattr(settings, "redis_url", "")
    monkeypatch.setattr(settings, "cache_enabled", False)
    monkeypatch.setattr(settings, "corpus_manifest_path", tmp_path / "corpus_manifest.json")
    monkeypatch.setattr(settings, "index_state_path", tmp_path / "index_state.json")
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-key")
    rag._bm25.clear()
    rag._bm25_tried.clear()
    yield
    rag._bm25.clear()
    rag._bm25_tried.clear()


def _write_corpus(root: Path, *, code_meaning: str = "冷藏室传感器短路或断路") -> None:
    codes = root / "fault_codes"
    codes.mkdir(parents=True, exist_ok=True)
    payload = {
        "brand": "海尔",
        "brand_en": "haier",
        "categories": {
            "refrigerator": {
                "codes": [
                    {"code": "E1", "meaning": code_meaning, "level": "red"},
                ]
            }
        },
    }
    (codes / "haier.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    raw = root / "manuals" / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    (raw / "demo.pdf").write_bytes(b"x" * 200)


def _docs(version: str = "v1") -> dict[str, list[dict[str, Any]]]:
    return {
        "fault_code": [
            {
                "text": f"海尔冰箱 故障码 E1：冷藏室传感器短路或断路（{version}）。安全等级 red。",
                "doc_id": "fault_code:haier:refrigerator:E1",
                "source": "fault_code",
                "title": "海尔冰箱 故障码 E1",
                "page": None,
            },
            {
                "text": "海尔冰箱 故障码 E2：微冻室温度传感器故障。安全等级 red。",
                "doc_id": "fault_code:haier:refrigerator:E2",
                "source": "fault_code",
                "title": "海尔冰箱 故障码 E2",
                "page": None,
            },
        ]
    }


class FakeIncrementalStore:
    def __init__(self) -> None:
        self.writes: list[tuple[str, list[str], int]] = []
        self.deletes: list[tuple[str, list[str]]] = []

    def write(
        self,
        source: str,
        docs: list[dict[str, Any]],
        vectors: list[list[float]],
        *,
        collection: str | None = None,
    ) -> int:
        self.writes.append((source, sorted(str(d["doc_id"]) for d in docs), len(vectors)))
        return len(docs)

    def delete(self, source: str, doc_ids: list[str], *, collection: str | None = None) -> int:
        self.deletes.append((source, sorted(doc_ids)))
        return len(doc_ids)


# ---------------------------------------------------------------- manifest


def test_manifest_build_is_deterministic_and_check_detects_tamper_and_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "data"
    _write_corpus(data_dir)
    monkeypatch.setattr(settings, "data_dir", data_dir)
    monkeypatch.setattr(
        ingest,
        "_extract_pdf_with_pages",
        lambda _p: (
            "第一页：冰箱门封条清洁与温度设置注意事项。" * 4 + "\n第二页：排水孔疏通前务必断电。" * 4,
            [(0, 1), (80, 2)],
        ),
    )
    docs_by_source, _ = ingest.collect_docs(include_manuals=True)
    manifest1 = index_ops.build_manifest(
        docs_by_source, data_dir, include_manuals=True, generated_at="2026-01-01T00:00:00+00:00"
    )
    manifest2 = index_ops.build_manifest(
        docs_by_source, data_dir, include_manuals=True, generated_at="2026-01-02T00:00:00+00:00"
    )
    assert manifest1["corpus_version"] == manifest2["corpus_version"]
    assert manifest1["document_count"] == len(docs_by_source["fault_code"]) + len(docs_by_source["manual"])
    assert any(f["path"] == "fault_codes/haier.json" for f in manifest1["files"])
    assert any(f["path"] == "manuals/raw/demo.pdf" and "原厂商" in f["license"] for f in manifest1["files"])
    assert all("key" not in json.dumps(f).lower() for f in manifest1["files"])
    index_ops.save_manifest(manifest1)

    ok = ingest.check_manifest_current()
    assert ok["ok"] is True

    # 篡改故障码内容：文件哈希与文档内容都变化
    _write_corpus(data_dir, code_meaning="冷藏室传感器断路（被修改）")
    changed = ingest.check_manifest_current()
    assert changed["ok"] is False
    assert changed["diff"]["changed"] == ["fault_code:haier:refrigerator:E1"]
    assert "fault_codes/haier.json" in changed["diff"]["files_changed"]

    # 删除手册 PDF：文件缺失/文档移除均应被检测
    (data_dir / "manuals" / "raw" / "demo.pdf").unlink()
    missing = ingest.check_manifest_current()
    assert missing["ok"] is False
    assert missing["diff"]["files_removed"] == ["manuals/raw/demo.pdf"]
    assert missing["diff"]["removed"]


def test_manifest_check_fails_when_manifest_absent(tmp_path: Path) -> None:
    result = ingest.check_manifest_current(manifest_path=tmp_path / "nope.json")
    assert result["ok"] is False
    assert "不存在" in result["errors"][0]


# ---------------------------------------------------------------- 增量入库


def test_incremental_skips_unchanged_and_handles_add_update_remove(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    store = FakeIncrementalStore()
    embedded_batches: list[list[str]] = []

    def fake_embed(texts: list[str]) -> list[list[float]]:
        embedded_batches.append(list(texts))
        return [[0.1, 0.2] for _ in texts]

    docs_v1 = _docs("v1")
    manifest_v1 = index_ops.build_manifest(docs_v1, data_dir, include_manuals=False)
    first = ingest.apply_incremental(docs_v1, None, store=store, embed_fn=fake_embed)
    assert first["stats"] == {"added": 2, "updated": 0, "removed": 0, "unchanged": 0, "embedded": 2}
    assert len(store.writes) == 1 and store.writes[0][2] == 2

    # 重复运行：全部未变化，不 embedding、不写不删
    store.writes.clear()
    store.deletes.clear()
    embedded_batches.clear()
    second = ingest.apply_incremental(docs_v1, manifest_v1, store=store, embed_fn=fake_embed)
    assert second["stats"] == {"added": 0, "updated": 0, "removed": 0, "unchanged": 2, "embedded": 0}
    assert embedded_batches == [] and store.writes == [] and store.deletes == []

    # v2：E1 变更、E2 保留、E3 新增、旧 E9 移除
    docs_v2 = {
        "fault_code": [
            {**_docs("v2")["fault_code"][0]},
            _docs("v1")["fault_code"][1],
            {
                "text": "海尔冰箱 故障码 E3：冷冻室传感器故障。安全等级 red。",
                "doc_id": "fault_code:haier:refrigerator:E3",
                "source": "fault_code",
                "title": "海尔冰箱 故障码 E3",
                "page": None,
            },
        ]
    }
    prev = index_ops.build_manifest(
        {
            "fault_code": [
                _docs("v1")["fault_code"][0],
                _docs("v1")["fault_code"][1],
                {
                    "text": "旧故障码 E9（将被移除）",
                    "doc_id": "fault_code:haier:refrigerator:E9",
                    "source": "fault_code",
                    "title": "E9",
                    "page": None,
                },
            ]
        },
        data_dir,
        include_manuals=False,
    )
    store.writes.clear()
    store.deletes.clear()
    embedded_batches.clear()
    changed = ingest.apply_incremental(docs_v2, prev, store=store, embed_fn=fake_embed)
    assert changed["stats"] == {"added": 1, "updated": 1, "removed": 1, "unchanged": 1, "embedded": 2}
    assert changed["added"] == ["fault_code:haier:refrigerator:E3"]
    assert changed["updated"] == ["fault_code:haier:refrigerator:E1"]
    assert changed["removed"] == ["fault_code:haier:refrigerator:E9"]
    assert sorted(embedded_batches[0]) == sorted(
        [docs_v2["fault_code"][0]["text"], docs_v2["fault_code"][2]["text"]]
    )
    assert store.deletes == [("fault_code", ["fault_code:haier:refrigerator:E9"])]
    assert store.writes and store.writes[0][1] == sorted(
        ["fault_code:haier:refrigerator:E1", "fault_code:haier:refrigerator:E3"]
    )

    # 再跑一次（以新 manifest 为基线）：幂等无写入
    manifest_v2 = index_ops.build_manifest(docs_v2, data_dir, include_manuals=False)
    store.writes.clear()
    store.deletes.clear()
    again = ingest.apply_incremental(docs_v2, manifest_v2, store=store, embed_fn=fake_embed)
    assert again["stats"]["embedded"] == 0 and store.writes == [] and store.deletes == []


# ---------------------------------------------------------------- 版本化 / 蓝绿 / 回滚


class FakeVectorDB:
    def __init__(self) -> None:
        self.collections: dict[str, list[dict[str, Any]]] = {}
        self.dropped: list[str] = []
        self.inserted: list[str] = []

    def drop(self, source: str, *, collection: str | None = None) -> None:
        coll = collection or vectordb._coll(source)
        self.dropped.append(coll)
        self.collections.pop(coll, None)

    def insert(
        self,
        source: str,
        ids: list[int],
        vectors: list[list[float]],
        texts: list[str],
        metadatas: list[dict] | None = None,
        *,
        collection: str | None = None,
    ) -> None:
        coll = collection or vectordb._coll(source)
        self.inserted.append(coll)
        self.collections.setdefault(coll, []).append({"ids": list(ids), "texts": list(texts)})


def _patch_fake_vectordb(monkeypatch: pytest.MonkeyPatch) -> FakeVectorDB:
    fake = FakeVectorDB()
    monkeypatch.setattr(ingest, "drop", fake.drop)
    monkeypatch.setattr(ingest, "insert", fake.insert)
    monkeypatch.setattr(ingest, "embed_texts", lambda texts: [[0.1, 0.2] for _ in texts])
    return fake


def test_blue_green_build_switch_eval_gate_and_rollback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "data"
    _write_corpus(data_dir)
    fake = _patch_fake_vectordb(monkeypatch)
    manifest_path = tmp_path / "manifest.json"
    state_path = tmp_path / "state.json"

    docs1 = _docs("v1")
    built1 = ingest.build_versioned_index(
        docs1,
        include_manuals=False,
        data_dir=data_dir,
        manifest_path=manifest_path,
        state_path=state_path,
    )
    assert built1["status"] == "built"
    v1 = built1["version"]
    c1 = f"fault_codes__v{v1}"
    assert built1["collections"] == {"fault_code": c1}
    assert fake.dropped == [c1]  # 只 drop 新版本 collection，未触碰旧 collection/active
    assert manifest_path.exists()

    state = index_ops.load_index_state(state_path)
    assert state["active_version"] is None and v1 in state["versions"]

    # 未评估拒绝切换
    with pytest.raises(index_ops.IndexEvaluationError):
        index_ops.switch_version(v1, path=state_path)
    assert index_ops.load_index_state(state_path)["active_version"] is None

    # 评估通过才切换
    switched = index_ops.promote_version(v1, evaluation={"status": "passed"}, path=state_path)
    assert switched["active_version"] == v1 and switched["previous_version"] is None

    # v2 蓝绿重建：不 drop active v1
    docs2 = _docs("v2")
    fake.dropped.clear()
    built2 = ingest.build_versioned_index(
        docs2,
        include_manuals=False,
        data_dir=data_dir,
        manifest_path=manifest_path,
        state_path=state_path,
    )
    v2 = built2["version"]
    c2 = f"fault_codes__v{v2}"
    assert v2 != v1 and built2["collections"] == {"fault_code": c2}
    assert fake.dropped == [c2]
    assert c1 not in fake.dropped
    assert index_ops.load_index_state(state_path)["active_version"] == v1

    # 同版本重复构建：拒绝重新 drop active collection
    same_again = ingest.build_versioned_index(
        docs1, include_manuals=False, data_dir=data_dir, manifest_path=manifest_path, state_path=state_path
    )
    assert same_again["status"] == "already_active" and c1 not in fake.dropped

    # eval_report 门禁：失败/通过
    bad_report = {
        "summary": {
            "red_accuracy": 0.8,
            "dangerous_miss": 2,
            "usable_accuracy": 0.9,
            "level_accuracy": 0.9,
        }
    }
    with pytest.raises(index_ops.IndexEvaluationError):
        index_ops.promote_version(v2, eval_report=bad_report, path=state_path)
    assert index_ops.load_index_state(state_path)["active_version"] == v1
    good_report = {
        "summary": {
            "red_accuracy": 1.0,
            "dangerous_miss": 0,
            "usable_accuracy": 0.97,
            "level_accuracy": 1.0,
        }
    }
    ok = index_ops.promote_version(v2, eval_report=good_report, path=state_path)
    assert ok["active_version"] == v2 and ok["previous_version"] == v1
    assert ok["evaluation"]["status"] == "passed"

    # 回滚一键切回 previous，旧 collection 仍在
    rolled = index_ops.rollback_version(path=state_path)
    assert rolled["active_version"] == v1 and rolled["previous_version"] == v2
    assert c1 in fake.collections and c2 in fake.collections

    status = index_ops.index_status(state_path)
    assert status["active_version"] == v1
    assert status["active_collections"] == {"fault_code": c1}
    assert status["using_legacy_collections"] is False
    assert {item["version"] for item in status["versions"]} == {v1, v2}


def test_snapshot_isolated_during_switch_and_legacy_compatible(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(settings, "index_state_path", state_path)
    # 无 active 时保持旧 collection 名
    assert vectordb._coll("fault_code") == "fault_codes"
    assert vectordb._coll("manual") == "manual_chunks"

    v1, v2 = "vone", "vtwo"
    index_ops.register_version(v1, {"fault_code": "fault_codes__vone", "manual": "manual_chunks__vone"}, path=state_path)
    index_ops.register_version(v2, {"fault_code": "fault_codes__vtwo", "manual": "manual_chunks__vtwo"}, path=state_path)
    index_ops.switch_version(v1, force=True, path=state_path)
    assert vectordb._coll("fault_code") == "fault_codes__vone"
    assert vectordb._coll("fault_code", collection="explicit_coll") == "explicit_coll"

    with index_ops.index_snapshot() as snap_v1:
        assert snap_v1.version == v1
        # 请求中途切换 active：已绑定快照仍解析 v1
        index_ops.switch_version(v2, force=True, path=state_path)
        assert vectordb._coll("fault_code") == "fault_codes__vone"
        assert vectordb._coll("manual") == "manual_chunks__vone"
    # 新请求使用 v2
    assert vectordb._coll("fault_code") == "fault_codes__vtwo"
    assert index_ops.active_snapshot().collection_for("manual") == "manual_chunks__vtwo"


def test_rag_cache_and_bm25_version_isolation_and_checkpoint_safe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(settings, "index_state_path", state_path)
    monkeypatch.setattr(settings, "cache_enabled", True)
    monkeypatch.setattr(cache, "_redis", None)
    monkeypatch.setattr(cache, "_redis_checked", True)
    monkeypatch.setattr(cache, "_memory", cache._MemoryCache(maxsize=64, ttl=60))
    cache._stats.update(hit=0, miss=0)

    v1, v2 = "vone", "vtwo"
    index_ops.register_version(v1, {"fault_code": "fault_codes__vone", "manual": "manual_chunks__vone"}, path=state_path)
    index_ops.register_version(v2, {"fault_code": "fault_codes__vtwo", "manual": "manual_chunks__vtwo"}, path=state_path)
    index_ops.switch_version(v1, force=True, path=state_path)

    def fake_search(source: str, _vec: list[float], top_k: int) -> list[dict[str, Any]]:
        snap = index_ops.current_snapshot()
        version = snap.version if snap else "legacy"
        return [{"entity": {"text": f"{version}-{source}-文档", "doc_id": f"{source}:{version}", "source": source}, "distance": 0.1}]

    def fake_all_texts(source: str) -> list[str]:
        snap = index_ops.current_snapshot()
        version = snap.version if snap else "legacy"
        return [f"{version}-{source}-文档"]

    monkeypatch.setattr(rag, "search", fake_search)
    monkeypatch.setattr(rag, "all_texts", fake_all_texts)
    monkeypatch.setattr(rag, "embed_texts", lambda texts: [[0.1, 0.2] for _ in texts])
    monkeypatch.setattr(rag, "rerank", lambda _q, candidates, top_k: list(candidates[:top_k]))

    hits_v1 = rag.retrieve_hits("门封条清洁", top_k=2)
    assert hits_v1 and all("vone" in h["text"] for h in hits_v1)
    assert any(key.startswith("fault_code:fault_codes__vone") for key in rag._bm25)
    assert any(key.startswith("manual:manual_chunks__vone") for key in rag._bm25)

    # 切换到 v2：缓存键含版本，不会复用 v1 结果；BM25 按新 collection 另建
    index_ops.switch_version(v2, force=True, path=state_path)
    hits_v2 = rag.retrieve_hits("门封条清洁", top_k=2)
    assert hits_v2 and all("vtwo" in h["text"] for h in hits_v2)
    assert any(key.startswith("fault_code:fault_codes__vtwo") for key in rag._bm25)

    # 安全刷新只清 rag 缓存与 BM25，checkpoint 与其他缓存保留
    cache.set("checkpoint:thread-1", "session-state")
    cache.set("llm:keep", "llm-cache")
    cache.set("rag:stale-key", "old")
    info = rag.refresh_indexes_safe()
    assert info["active_version"] == v2
    assert cache.get("checkpoint:thread-1") == "session-state"
    assert cache.get("llm:keep") == "llm-cache"
    assert cache.get("rag:stale-key") is None
    assert rag._bm25 == {}


def test_evaluate_retrieval_and_promotion_gate_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    passed = index_ops.evaluate_retrieval_result({"status": "ok", "metrics": {"recall@3": 0.8, "mrr": 0.7}}, min_recall_at_3=0.5)
    assert passed["status"] == "passed"
    failed = index_ops.evaluate_retrieval_result({"status": "ok", "metrics": {"recall@3": 0.2}}, min_recall_at_3=0.5)
    assert failed["status"] == "failed" and failed["reasons"]
    not_run = index_ops.evaluate_retrieval_result({"status": "not_run", "reason": "Milvus down"})
    assert not_run["status"] == "failed"
    missing = index_ops.evaluate_eval_report({"summary": {"red_accuracy": 1.0, "dangerous_miss": 0, "usable_accuracy": 0.97, "level_accuracy": 1.0}})
    assert missing["status"] == "passed"
    bad = index_ops.evaluate_eval_report({"summary": {"red_accuracy": 0.5, "dangerous_miss": 1, "usable_accuracy": 0.5, "level_accuracy": 0.5}})
    assert bad["status"] == "failed" and len(bad["reasons"]) >= 2

    # 对新版本索引跑 IR 金标（注入 retriever），门禁通过后记录评估，promote 不再需要 force
    state_path = tmp_path / "state.json"
    version = "vir_eval"
    index_ops.register_version(version, {"fault_code": "fault_codes__vir_eval"}, path=state_path)
    gold = {
        "version": "test-gold",
        "queries": [
            {
                "id": "q1",
                "query": "E1 传感器",
                "relevant": [{"doc_id": "d1", "relevance": 1.0, "match_any": ["冷藏室传感器"]}],
            }
        ],
    }
    raw = index_ops.evaluate_retrieval_for_version(
        version,
        retriever=lambda _q, _k: ["海尔冰箱 故障码 E1：冷藏室传感器短路或断路"],
        gold=gold,
    )
    gate = index_ops.evaluate_retrieval_result(raw, min_recall_at_3=0.5)
    assert raw["status"] == "ok" and gate["status"] == "passed"
    index_ops.record_evaluation(version, gate, path=state_path)
    switched = index_ops.promote_version(version, path=state_path)
    assert switched["active_version"] == version and switched["evaluation"]["status"] == "passed"


# ---------------------------------------------------------------- 管理端接口


def test_admin_index_endpoints_auth_switch_force_rollback_and_reindex(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(settings, "index_state_path", state_path)
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-key")
    v1, v2 = "vone", "vtwo"
    index_ops.register_version(v1, {"fault_code": "fault_codes__vone", "manual": "manual_chunks__vone"}, path=state_path)
    index_ops.register_version(v2, {"fault_code": "fault_codes__vtwo", "manual": "manual_chunks__vtwo"}, path=state_path)
    index_ops.record_evaluation(v2, {"status": "passed"}, path=state_path)
    index_ops.switch_version(v1, force=True, path=state_path)

    app = create_app()
    client = TestClient(app)
    admin = {"X-Admin-Key": "test-admin-key"}
    try:
        assert client.get("/api/admin/index/status").status_code == 401
        assert client.get("/api/admin/index/status", headers={"X-Admin-Key": "wrong"}).status_code == 401
        status_resp = client.get("/api/admin/index/status", headers=admin)
        assert status_resp.status_code == 200
        body = status_resp.json()
        assert body["active_version"] == v1 and body["previous_version"] is None
        assert {item["version"] for item in body["versions"]} == {v1, v2}

        # 未评估版本默认拒绝切换（409 统一错误体）
        index_ops.register_version("vthree", {"fault_code": "fault_codes__vthree", "manual": "manual_chunks__vthree"}, path=state_path)
        rejected = client.post("/api/admin/index/switch", headers=admin, json={"version": "vthree"})
        assert rejected.status_code == 409
        assert rejected.json()["code"] == "INDEX_EVALUATION_REQUIRED"
        assert index_ops.load_index_state(state_path)["active_version"] == v1

        # 不存在版本 404
        missing = client.post("/api/admin/index/switch", headers=admin, json={"version": "nope"})
        assert missing.status_code == 404
        assert missing.json()["code"] == "INDEX_VERSION_NOT_FOUND"

        # 评估通过版本可切换
        ok = client.post("/api/admin/index/switch", headers=admin, json={"version": v2})
        assert ok.status_code == 200
        assert ok.json()["active_version"] == v2 and ok.json()["previous_version"] == v1

        # force 显式绕过未评估版本并记录 forced
        forced = client.post("/api/admin/index/switch", headers=admin, json={"version": "vthree", "force": True})
        assert forced.status_code == 200 and forced.json()["forced"] is True
        assert index_ops.load_index_state(state_path)["versions"]["vthree"]["forced_activation"] is True

        # rollback -> previous (v2)
        rb = client.post("/api/admin/index/rollback", headers=admin)
        assert rb.status_code == 200
        assert rb.json()["active_version"] == v2 and rb.json()["previous_version"] == "vthree"

        # 既有 reindex 兼容：返回 ok + active_version，且不清 checkpoint/其他缓存
        reindex = client.post("/api/admin/reindex", headers=admin)
        assert reindex.status_code == 200
        assert reindex.json()["ok"] is True
        assert reindex.json()["active_version"] == v2
        assert reindex.json()["collections"]["fault_code"] == "fault_codes__vtwo"
    finally:
        client.close()
