# RAG 知识库扩充方案与来源记录

> 日期：2026-12-17
> 适用范围：家电医生冰箱故障诊断知识库（`fault_codes` + `manual` 两个 collection）
> 合规依据：`docs/05-数据策略.md`

## 1. 现状与约束

- 原始故障码：海尔 9 条、美的 10 条、西门子 4 条，共 **23 条**。
- 厂商说明书/维修手册受版权保护：只能由用户自行放到 `data/manuals/raw/` 本地使用，**不能随仓库分发、不能批量抓取或复制原文**。
- `docs/05-数据策略.md` 明确：
  - 故障码等事实性技术参数可以整理使用；
  - 说明书/手册原文受版权保护，仅本地个人 demo 使用；
  - 批量下载/抓取由用户在本机运行采集脚本，不在协作环境绕过访问限制批量抓取。

因此本次扩充采用**合法、可追溯、可随仓库公开分发**的方式：原创中文整理 + 公开/公共领域事实来源 + 逐条来源与许可标注，不复制任何手册原文。

## 2. 本次已落地的知识库扩充

新增 `data/knowledge/refrigerator_open_knowledge.json`（16 条，版本 `2026-12-17.v1`），内容为项目原创中文整理，采用 **CC0-1.0**；每条包含 `title/category/safety_level/text/source_title/source_urls/source_license/retrieved_at`。

| 类别 | 条目（id） | 事实来源 |
|---|---|---|
| 温度 | 冰箱与冷冻室建议温度（`temperature_01`） | CDC（≤40°F/0°F）、ENERGY STAR（冷藏 35–38°F） |
| 停电食品安全 | 保温时间（`outage_01`）、超时处理（`outage_02`）、停电前准备（`outage_03`） | CDC《Keep Food Safe After a Disaster or Emergency》 |
| 门封 | 密封性检查（`door_seal_01`）、清洁保养（`door_seal_02`） | ENERGY STAR《Refrigerators》+ 项目原创安全整理 |
| 散热维护 | 冷凝器盘管清洁（`coils_01`）、摆放与散热间隙（`placement_01`）、减少开门（`door_open_01`） | ENERGY STAR《Refrigerators》+ 项目安全补充 |
| 除霜/清洁 | 直冷除霜（`defrost_01`）、异味（`odor_01`）、清洁与食物存放（`food_storage_01`） | 项目原创整理 |
| 故障排查 | 排水孔/积水（`drain_01`）、噪音振动（`noise_01`） | 项目原创整理（与三级安全护栏一致） |
| 故障码认知 | 故障码因品牌型号而异（`fault_variation_01`） | Midea 官方服务手册、Haier 官方售后错误码页面（仅引用事实性技术信息） |
| 安全红线 | 高风险部件与拆机红线（`high_risk_01`） | 项目 `docs/03-设计规范.md` 三级安全护栏 |

公开来源（检索确认日期 2026-12-17）：

- CDC《Keep Food Safe After a Disaster or Emergency》：https://www.cdc.gov/food-safety/foods/keep-food-safe-after-emergency.html （美国政府作品，公共领域）
- ENERGY STAR《Refrigerators》：https://www.energystar.gov/products/refrigerators （美国环保署/能源部公开资料）
- Midea 官方服务手册（示例）：https://www.midea.com/content/dam/midea-aem/fr/service-manual/ref/Service-Manual-REF-MDRB600MIC46P.pdf
- Haier 官方售后错误码页面（示例）：https://www.haier.com/iq/service-support/self-service/20241129_253280.shtml

> 说明：以上官方页面/手册仅用于核对事实性信息（温度阈值、维护要点、同码不同义等），中文表述全部由本项目重新撰写，未复制原文；官方手册本身不随仓库分发。

### 接入方式

- `backend/ingest.py::build_knowledge_docs()` 读取 `data/knowledge/*.json`，转成 `manual` 知识源文档：
  - `doc_id = knowledge:<item id>`，`source = manual`，`title = [公开知识] <标题>`，文本末尾附“来源/链接/来源许可”；
- **即使 `python ingest.py --no-manuals` 也会入库**这些公开知识（Docker 默认演示无需手册 PDF 即可获得），本地 `data/manuals/raw/*.pdf` 可选追加；
- `backend/app/index_ops.py::build_manifest()` 将 `knowledge/*.json` 纳入 manifest 文件哈希与许可记录（CC0），体现到 corpus_version/蓝绿索引，可校验、可回滚；
- 无手册 PDF 时：23 条故障码 + 16 条公开知识 = **39 条文档**；检索仍走原有双库混合 + RRF + Cross-Encoder 重排 + 引用编号，无架构破坏；
- 回归测试：`backend/tests/test_knowledge_expansion.py` 覆盖来源/许可字段、转换逻辑、`--no-manuals` 入库、manifest 记录与确定性。

## 3. 可继续扩大 RAG 的方法（按投入产出排序）

| 方法 | 做法 | 优点 | 代价 / 风险 | 建议 |
|---|---|---|---|---|
| 1. 合规语料扩充（本次已做） | 公共领域/公开来源原创整理、官方事实性故障码补充（标明型号差异） | 直接提高覆盖；可溯源、可公开 | 需人工核对来源与许可；不能复制手册原文 | **持续做，优先** |
| 2. 查询同义词/口语扩展（**已实现**） | `app/query_expansion.py` 把“不制冷/不凉/温度高”“积水/漏水”“异响/噪音”“不通电/跳闸”等映射为多组检索词，与原查询一起分别检索后沿用现有 RRF 融合；`RAG_SYNONYM_EXPANSION_ENABLED` 可关 | 成本低、无需新数据，直接提升召回 | 同义词过宽会引入噪声，需要重排兜底 | 已完成（离线测试 `test_query_expansion.py`；建议 live 金标重评确认收益） |
| 3. Multi-Query + RAG-Fusion（**已实现**） | `rag.retrieve_hits` 先算基础 top1 的启发式词面覆盖置信度，仅低于 `RAG_MULTI_QUERY_CONFIDENCE_THRESHOLD` 时用轻量模型（task=`query_expand`）生成 2–4 个变体，分别检索后 RRF 融合并统一重排；模型失败/高置信跳过 | 对口语化/模糊症状召回提升明显 | 增加 LLM 调用与延迟；门控为启发式词面置信度，需 live 评估调阈值 | 已完成（离线测试 `test_query_expansion.py`；live 评估待重跑） |
| 3.1 语义 chunk（**已实现**） | `app/chunking.py` 按句子/段落边界切分，用相邻单元 embedding 余弦相似度决定合并/断开，超长句按软标点/最大长度切分；`ingest.py` 用于手册 PDF 与超长公开知识条目，embedding 失败自动退化，`SEMANTIC_CHUNK_ENABLED=0` 回退旧固定窗口 | 不截断句子、主题切换处自然分块，块长可控、保留页码偏移 | 入库时增加一次句子 embedding 调用；阈值需按语料调优 | 已完成（离线测试 `test_semantic_chunking.py`；本地手册重入库后生效） |
| 4. HyDE / 查询改写 | 先生成假设性答案再检索；或改写口语 query | 对模糊 query 有帮助 | 假设内容可能偏题、增加成本 | 可选；需在评估集验证收益 |
| 5. Contextual Retrieval / 块增强 | 入库时给每个 chunk 加上下文（品牌/型号/章节/故障码），再做 embedding/BM25 | 对长手册尤其有效，检索命中显著提升 | 需要重新入库与 metadata 设计 | 本地有 PDF 时优先做 |
| 6. Parent-Child / Small-to-Big | 子块(约300–500字)检索、命中后返回父块/邻块 | 兼顾检索精度与上下文完整性 | 需要改切分与存储结构、增加返回长度 | 手册库变大后做 |
| 7. 元数据过滤/路由 | 品牌/品类/故障码/安全等级/文档类型作为过滤或加权信号 | 减少跨品牌串扰（本次实测 E1 会召回其他品牌同码） | 要补标注；过滤过严会漏召回 | 推荐做（品牌过滤 + 跨品牌降权） |
| 8. 反馈/bad case 闭环（P1-B07 已有） | 未解决→待审→审核后按版本化流程并入评估集/知识库 | 针对真实缺口增长语料，评估集同步演进 | 需要人工审核，防止污染 | 持续运营 |
| 9. 评估驱动调参 | 扩大检索金标集覆盖知识条目，调 K/配额/权重/重排阈值 | 保证扩充不是“堆数据”；可量化 Recall/MRR/NDCG | 需要标注成本 | 配套做 |
| 10. GraphRAG / 知识图谱 | 建故障码-部件-症状-安全等级图谱 | 复杂多跳推理 | 当前 39 条文档规模完全不需要，运维成本高 | **暂不做** |
| 11. 付费/受限数据集 | 如 ApplianceDB（HuggingFace，ODbL-1.0，完整版付费/受限） | 可快速获得多品牌故障码 | 许可有 share-alike 要求、数据质量与覆盖不确定、需付费 | 先评估许可与样本，不盲目引入 |

## 4. 合规与发布检查清单

- [x] 新知识条目仅使用公共领域/公开资料中的事实信息 + 本项目原创中文改写，不复制说明书原文；
- [x] 每条记录来源标题、URL、来源许可、检索日期；
- [x] 内容许可（CC0-1.0）与项目代码许可（MIT）区分，manifest 记录 `knowledge/*.json` 许可；
- [x] 未在协作环境批量抓取或绕过网站限制；未分发任何 PDF 手册；
- [x] 故障码仍保留“因品牌/型号而异，以官方说明书/售后为准”的提示，并新增独立知识条目强调同码不同义。

## 5. 未完成 / 后续建议

- 检索金标集目前仅覆盖故障码（46 条），尚未为新增 16 条公开知识补充金标；建议补 8–12 条知识类查询并纳入 `eval.gate` 评估。
- 同义词查询扩展、条件 Multi-Query RAG-Fusion 与语义 chunk 已实现（见上表）；下一步建议在真实服务环境重跑 IR 金标与 live 诊断评估，验证阈值（`RAG_MULTI_QUERY_CONFIDENCE_THRESHOLD`、`SEMANTIC_CHUNK_THRESHOLD`）并补充知识类金标；品牌元数据过滤仍待后续。
- 若用户本地提供合法 PDF 手册，可使用现有 manifest/蓝绿索引流程增量入库，并叠加 Contextual Retrieval/Parent-Child 提升长文档检索效果。
