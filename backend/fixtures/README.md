# 离线 Replay Fixtures

> 用途：`LLM_MODE=replay` / `EMBEDDING_MODE=replay` / `RERANK_MODE=replay` 时，适配器按请求哈希读取这里的固定响应，实现零网络、零 API key、可重复的离线测试与演示。

## 目录约定

```
backend/fixtures/
  llm/<key>.json          # llm.chat / llm.chat_with_image 的回放响应
  embeddings/<key>.json   # embedding.embed_texts 的回放向量
  rerank/<key>.json       # rerank.rerank 的回放排序
```

- `<key>` = `app.offline.fixture_key()` 对请求规范化 JSON 计算的 sha256 前 24 位。
- 请求 key 规则见 `backend/app/offline.py`：
  - chat：`type=chat` + `model` + `system` + `prompt` + `temperature`（保留 3 位小数）
  - 视觉：`type=image` + `model` + `system` + `prompt` + `media_type` + `image_sha256`
  - embedding：`type=embedding` + `provider` + `texts`
  - rerank：`type=rerank` + `model` + `query` + `docs`

## 当前包含的一组固定 fixture（P0-B06）

场景：海尔冰箱 E1（冷藏室不制冷），单轮完整核心诊断流程。

| 文件（`llm/`） | 覆盖调用 | 内容摘要 |
|---|---|---|
| `a7be68c82668b3cc30b92973.json` | 诊断 Agent | 传感器故障、`need_more_info=false`、`safety_level=red` |
| `4c20d023c6329ce3bf63a5f4.json` | 证据核验 Agent | `grounded=true`，故障码查表支持结论 |
| `180bcc7706d287aba630a75d.json` | 安全审查 Agent | 维持 `red`，只解释原因并建议联系售后 |
| `e8f24117d10d86b6a7a85c58.json` | 记忆抽取 | `{"items":[...]}`（兼容现有 `extract_memories` 的 `items` 包法） |

另有：
- `embeddings/220c358c77af384d691e094a.json`：`["离线测试文本", "冰箱不制冷"]` 的 512 维确定性向量。
- `rerank/f92c621f6f4bd57cd11c7aa4.json`：`冷藏室不制冷 E1` 对两条候选文档的期望顺序 `[0, 1]`。

以上 fixture 目前是 **handcrafted-offline-p0-b06**：按接口约定手工构造的离线 fixture，**不是真实模型录制**；真实模型录制/回放更新在后续评估批次（P0-B08/B09）统一做。每个 JSON 都带 `fixture_version`、`kind`、`created_at`、`source`、`request`（含 prompt 哈希与预览）、`response`、token 用量等元数据。

## 如何更新 / 重录 fixture

1. 保持 `fixture_version`（当前为 1）、`kind`、`source`、`created_at`、`request` 元数据字段不变或如实更新来源说明。
2. 修改对应文件的 `response`（必要时更新 `prompt_tokens` / `completion_tokens`）。
3. 如果请求内容变化（Prompt、模型名、RAG 证据变化等），key 会变化：用 `app.offline` 中对应 `*_fixture_key()` 计算新 key 并新增文件，旧文件可保留或按版本清理。
4. 校验：`backend/.venv/Scripts/python.exe -m pytest tests/test_offline_modes.py -q` 与 `backend/.venv/Scripts/python.exe -m eval.offline_smoke`。
5. 不要写入真实 API key、用户隐私原图或未脱敏对话。

> 注意：fixture key 包含模型名，默认对应 `deepseek-chat`（`DEEPSEEK_MODEL` 默认值，且 `DEEPSEEK_MODEL_STRONG/LIGHT` 留空）。改动模型配置后需要重新生成对应 key 的 fixture；`mock` 模式不受模型名影响。
