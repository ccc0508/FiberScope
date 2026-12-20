# 论文目录检索与健康检查

第四阶段为论文目录增加了持久化 SQLite FTS5 候选索引。目录检索仍然只负责发现论文身份，正文、表格和图片证据必须由原文工具获取。

## 工作方式

- 活动论文的题名、作者、标签、摘要、文件名、年份和 DOI 预处理后写入按快照路径隔离的 FTS5 索引（配置 `FIBERSCOPE_PAPER_CATALOG` 时保存在其同级 `discovery-cache/<快照哈希>.fts5.sqlite3`，独立运行时写入系统临时缓存目录或 `FIBERSCOPE_DISCOVERY_CACHE_DIR`，不修改不可变快照目录）。
- 英文按词建立索引，中文使用相邻双字，保留现有目录匹配规则。
- 关键词查询先由只读 FTS5 索引召回候选论文，再用既有字段权重排序，题名和作者优先于文件名和摘要，结果标记 `retrieval_method=fts5+field_rank`。
- 空查询翻页（`directory_browse`）与精确 `document_id` / DOI 查询（`exact_identifier`）直接走目录匹配，不触发 FTS5 重建。
- 同一快照的元数据签名保存于索引中；重建写入临时数据库并通过文件锁原子替换，避免并发读写看到半成品表。FTS5 不可用或索引不可写时自动回退到原来的 Python 字段匹配（`retrieval_method=lexical_fallback`）。

## 如何选择论文

默认超过 20 篇时启用按需目录。可将 `backend/.env.literature` 的 `RAG_PAPER_DIRECTORY_LIMIT` 设为 0，在小库中验证。重启后端使配置生效。

`list_papers` 每页最多返回 5 篇。`selection.status` 区分浏览、无匹配、唯一候选、近似并列和普通排序。前两名分差不超过 2 分或首名分数的 5% 时标记为 `ambiguous`。这是启发式规则，`match_score` 不代表概率。翻页时 `selection.candidate_ids` 仍指全局前三名。

例如现有八篇论文中，单查 `Li` 会得到近似并列提示。找指定论文时，Agent 应继续核对题名、合著者、年份或 DOI，仍有歧义再请用户澄清。主题问题允许同时阅读多篇。目录未匹配时可以换词或搜索全库正文。

### 向量辅助检索（默认开启）

```dotenv
RAG_PAPER_DISCOVERY_SEMANTIC=true
RAG_PAPER_DISCOVERY_MIN_SCORE=0.60
RAG_PAPER_DISCOVERY_RELAXED_SCORE=0.44
```

- 如需仅使用本地关键词检索，将 `RAG_PAPER_DISCOVERY_SEMANTIC` 设为 `false`。
- 开启后，主题查询优先复用快照中的论文级 Chroma 集合。新发布的快照会使用题名、摘要和文件名生成 `paper-vectors.json`，把每篇论文表示为一个向量，避免因正文局部提及而误召回。旧快照没有论文级集合时，兼容使用正文块集合并按论文取最高分。每次符合条件的调用会把查询发给向量服务，可能计费，分页结果会在同次运行内缓存。浏览、精确标识符、含年份形式数字的查询以及已匹配的作者或完整题名跳过向量检索。
- 新快照取最相近的至多 50 篇论文。旧快照取最相近的至多 50 个正文块，每篇保留最大相似度。先应用身份约束，再将相似度至少 0.60 的候选与关键词结果合并，得分为字段分加上达标相似度的 20 倍。
- 仅当混合检索的整个候选集合为空时，复用同一次向量查询中相似度至少 0.44 的最高分论文，最多返回一篇。相同分数按论文 ID 排序。此时 `selection.status=low_confidence`，命中字段为 `semantic_relaxed`，必须再查原文核实。翻页不触发放宽，作者、年份、DOI 不会被放宽。已有环境变量会覆盖默认阈值，放宽阈值大于或等于常规阈值时不再放宽。
- 未限定身份的主题在首屏没有任何候选时，`fallback` 建议使用 `search_literature` 并省略 `document_id`。由 Agent 在同一任务和剩余预算内决定是否执行，目录工具本身不会自动发起正文请求。只查书目时无须查正文。对于未指明论文的实验数值、条件和标准，可直接搜索全库正文，保留关键数值与单位。
- 查看工具返回的 `semantic_status` 可区分关闭、跳过、成功和不可用。缺少 Chroma 或向量服务异常时保留字段结果。目录发现不触发正文重排，也不会登记引用。
- Agent 接收的目录与工具文本副本会屏蔽命中规则的可疑指令，原始证据保持不变。Trace 中的 `directory_guard` 和 `source_guard` 按来源、规则统计屏蔽行数。规则无法保证检测所有变体或图片中的文字。

## 发布和健康检查

发布提交后，后台预建新快照的目录缓存。开启向量辅助检索时，发布工作进程同时增量生成论文级向量，未变化论文复用已有向量。向量生成失败会使本次索引发布失败并保留旧版本。预建目录缓存失败不会撤销已验证的论文发布。清理历史快照时移除其目录缓存。首次关键词查询会校验索引签名、文档 ID 集合和行数，缺失或重复时尝试重建。精确 ID 查询和浏览仍可独立使用。

在“管理文献”中查看状态，或访问 `GET /api/v1/literature/discovery/health`。接口返回当前快照版本，隐藏磁盘路径，缺失文档 ID 最多展示 20 个。主状态反映关键词索引。独立的 `paper_vector_status` 检查论文向量集合配置、清单数、实际向量数和活动论文数。旧快照显示未生成，仍可使用正文块向量。该检查不调用外部服务，也不评估向量内容和问答质量。

| 状态 | 处理方式 |
| --- | --- |
| 正常 | 核对已索引和活动论文数。缺摘要和书目未核实单独统计。 |
| 待生成 | 发布后稍等再刷新，或发起关键词目录查询触发建索引。 |
| 需检查 | 检查 SQLite 是否支持 FTS5、缓存目录是否可写及后台日志，再用关键词查询复测。 |
| 未启用或暂无文献 | 检查文献服务配置或发布首篇论文。 |

## 旧快照迁移

如果需要在下次发布前试用论文级向量，可运行以下命令。目标必须是位于源目录之外的新目录，需预留一份快照的空间。脚本从 `backend/.env.literature` 读取配置，仅为新增或文本变化的论文调用向量服务，可能计费。完成后返回论文数、批次、耗时和服务商提供的 Token 用量。脚本不会切换网站正在使用的快照。

```powershell
python scripts/migrate_paper_vectors.py `
  .rag-data/index-versions/paper-collection-chroma-v1 `
  .rag-data/index-versions/paper-collection-discovery-v1 `
  --catalog .rag-data/paper-intake/catalog.sqlite3
```

## 复现目录评测

```powershell
python scripts/evaluate_paper_discovery.py `
  --library .rag-data/index-versions/paper-collection-chroma-v1 `
  --catalog .rag-data/paper-intake/catalog.sqlite3 `
  --synthetic-sizes 20 50 200 1000 --repeats 5 `
  --output tmp/discovery.json
```

独立快照可省略 `--catalog`。只跑模拟库可省略 `--library` 和 `--catalog`。报告含本地路径和查询明细，分享前请检查。脚本只测本地目录，不调用模型、向量或重排服务。

要在相同主题上比较关键词、向量和混合检索，可使用扩展题库。首次加 `--live --record` 才调用向量服务，回放不计费。回放要求书目和题集签名一致。新版录制保存阈值过滤前的向量分数，纯向量组只使用常规阈值，混合组启用动态阈值。旧版已过滤的记录只复现原阈值，不能恢复当时丢弃的候选。服务失败的题目保留在 `excluded_topics`，不参加三组配对比较。报告中的检索耗时与向量服务耗时分开记录。

```powershell
$library = ".rag-data/index-versions/paper-collection-discovery-v1"
$catalog = ".rag-data/paper-intake/catalog.sqlite3"
python scripts/compare_paper_discovery.py --library $library --catalog $catalog `
  --live --record tmp/paper-scores.json --output tmp/paper-comparison.json
python scripts/compare_paper_discovery.py --library $library --catalog $catalog `
  --replay tmp/paper-scores.json --output tmp/paper-replay.json
```

同机对照 `c9ffe1e` 和本次改动。八篇论文使用 [32 条目录查询](../data/agent-evaluation/paper-discovery-v1/cases.json)，含 27 条正例（其中 6 条多篇）和 5 条无匹配查询。两版返回的首屏 ID 及顺序完全一致。正例 Top-1 命中 27/27，平均 Recall@5 为 100%，平均 Precision@5 为 76.36%（按实际返回数，最多五项）。无匹配查询均返回空列表。指标仅衡量论文发现，无法据此推断正文召回或最终回答准确率。扩库时应更新相关论文标注及负例。

| 规模 | 原版 P95 ms | 新版冷建索引 ms | 新版热查询 P50 / P95 ms | 新版 Python 峰值 MiB |
| --- | ---: | ---: | ---: | ---: |
| 8 篇实际 | 5.10 | 24.34 | 2.46 / 4.00 | 0.19 |
| 20 篇模拟 | 8.01 | 22.45 | 1.94 / 3.43 | 0.18 |
| 50 篇模拟 | 14.45 | 34.60 | 2.14 / 3.76 | 0.45 |
| 200 篇模拟 | 49.64 | 89.89 | 2.57 / 5.69 | 1.80 |
| 1,000 篇模拟 | 181.83 | 316.75 | 4.01 / 13.44 | 9.12 |

每组先预热，再在同一进程顺序执行 5 遍。实库共 160 次查询，各模拟库 40 次，覆盖宽泛词、专业词、作者年份、精确标识符、无匹配和浏览。冷建索引含健康检查。字段分词缓存最多 4,096 项，1,000 篇模拟库的峰值由 4.25 增至 9.12 MiB。内存单独用 tracemalloc 采集，未计 SQLite 原生分配。上述单机样本不含进程启动、网络、并发排队和模型生成时间。
