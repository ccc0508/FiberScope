# 论文目录检索与健康检查

第四阶段为论文目录增加了持久化 SQLite FTS5 候选索引。目录检索仍然只负责发现论文身份，正文、表格和图片证据必须由原文工具获取。

## 工作方式

- 活动论文的题名、作者、摘要、文件名、年份和 DOI 预处理后写入 `paper-discovery-fts5.sqlite3`。
- 英文按词建立索引，中文使用相邻双字，保留现有目录匹配规则。
- 查询先由 FTS5 召回候选论文，再用既有字段权重排序，题名和作者优先于文件名和摘要。
- 同一快照的元数据签名保存于索引中。论文增删或元数据变更时自动重建，查询结果带有 `retrieval_method=fts5+field_rank`。
- FTS5 不可用时自动回退到原来的 Python 字段匹配，并标记 `retrieval_method=lexical_fallback`。

## 健康检查

```powershell
python scripts/evaluate_paper_discovery.py `
  --library .rag-data/index-versions/paper-collection-chroma-v1
```

脚本只调用本地目录检索，不调用模型、Embedding、向量库或重排服务。它输出 `Top-1`、`Recall@5`、`Precision@5`、库外查询拒答率和 FTS5 索引健康状态。

服务运行时可以通过 `GET /api/v1/literature/discovery/health` 查看聚合状态。接口只返回活动论文数、已索引数、缺失数量、FTS5 可用性和过期标记，不返回本地索引路径或错误细节。

评测题位于 `data/agent-evaluation/paper-discovery-v1/cases.json`。正式扩充文献库后，应加入新论文的身份查询、歧义查询和不存在论文查询，再运行一次目录评测。
