# 论文目录检索与健康检查

第四阶段为论文目录增加了持久化 SQLite FTS5 候选索引。目录检索仍然只负责发现论文身份，正文、表格和图片证据必须由原文工具获取。

## 工作方式

- 活动论文的题名、作者、标签、摘要、文件名、年份和 DOI 预处理后写入按快照路径隔离的 FTS5 索引（配置 `FIBERSCOPE_PAPER_CATALOG` 时保存在其同级 `discovery-cache/<快照哈希>.fts5.sqlite3`，独立运行时写入系统临时缓存目录或 `FIBERSCOPE_DISCOVERY_CACHE_DIR`，不修改不可变快照目录）。
- 英文按词建立索引，中文使用相邻双字，保留现有目录匹配规则。
- 关键词查询先由只读 FTS5 索引召回候选论文，再用既有字段权重排序，题名和作者优先于文件名和摘要，结果标记 `retrieval_method=fts5+field_rank`。
- 空查询翻页（`directory_browse`）与精确 `document_id` / DOI 查询（`exact_identifier`）直接走目录匹配，不触发 FTS5 重建。
- 同一快照的元数据签名保存于索引中；重建写入临时数据库并通过文件锁原子替换，避免并发读写看到半成品表。FTS5 不可用或索引不可写时自动回退到原来的 Python 字段匹配（`retrieval_method=lexical_fallback`）。

## 健康检查

```powershell
python scripts/evaluate_paper_discovery.py `
  --library .rag-data/index-versions/paper-collection-chroma-v1
```

脚本支持可选 `--catalog` 参数，只调用本地目录检索，不调用模型、Embedding、向量库或重排服务。它分别统计正例题的 `Top-1`、`Recall@5`、`Precision@5` 与库外查询拒答率，并通过只读 `discovery_index_health` 检查 FTS5 索引是否完整且未过期（不主动改写磁盘，显式传入 `rebuild=True` 才修复重建）。

评测题位于 `data/agent-evaluation/paper-discovery-v1/cases.json`（覆盖英文主题/作者、中文检索、年份消歧、精确 `document_id` 与库外拒答题）。正式扩充文献库后，应加入新论文的身份查询、歧义查询和不存在论文查询，再运行一次目录评测。