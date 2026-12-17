# 内置公开知识库（data/knowledge）

本目录存放随仓库分发的中文知识条目，用于在不携带厂商说明书 PDF 的情况下扩展 RAG 覆盖范围。

## 内容与许可

- `refrigerator_open_knowledge.json`：16 条原创整理的中文知识条目（温度、停电食品安全、门封/盘管/摆放/除霜维护、异味/积水/噪音排查、故障码型号差异、高风险部件红线等）。
- **中文表述为本项目原创整理，采用 CC0-1.0**；其中事实性信息参考的公开来源逐条记录在 `source_title` / `source_urls` / `source_license` 字段：
  - CDC《Keep Food Safe After a Disaster or Emergency》（美国政府公共领域作品）
  - ENERGY STAR《Refrigerators》（美国环保署/能源部公开资料）
  - 美的官方服务手册、海尔官方售后错误码页面（仅引用事实性技术信息，未复制原文）
- 本目录**不包含**任何厂商说明书/维修手册原文；受版权保护的手册 PDF 仍只允许用户本地放到 `data/manuals/raw/`，不随仓库分发。

## 入库方式

`python ingest.py --no-manuals` 也会自动入库本目录（写入 `manual` 知识库 collection 的版本化蓝绿索引），因此 Docker 默认演示无需手册 PDF 也能获得这 16 条公开知识；`python ingest.py` 会在此基础上额外合并本机 `data/manuals/raw/*.pdf`。

每条知识在入库后带：

- `doc_id`: `knowledge:<item id>`
- `source`: `manual`
- `title`: 条目标题（带 `[公开知识]` 前缀由入库器生成）
- 文本末尾附带来源与许可说明，便于引用溯源
