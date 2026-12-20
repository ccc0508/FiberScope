# 植物纤维平台 API v1

采用 FastAPI + PostgreSQL、Vue 3 + TypeScript，图表使用 SVG。浏览器仅访问 `/api/v1`。
平台已实现只读实验数据探索、默认单 Agent 科研问答（支持文献与实验数据联合只读问答）、文献数据提取与审核、性能预测（纯系数推理，不写数据库）以及私有评测工作台；普通用户登录管理与实验数据编辑尚未实现。

## 现役接口总览

默认配置下 OpenAPI 共 **42 个操作**（39 个路径模板），分为 5 组，含 10 个实验数据只读接口、10 个文献与科研问答接口、9 个文献提取与审核接口、3 个性能预测接口和 10 个私有评测工作台接口。

启用[文献管理](PAPER_INTAKE.md)后，另注册 7 个所有访客可用的操作。文献列表响应的 `intake_enabled` 指示该入口是否启用。

### 1. 实验数据只读接口（10 个）

| 方法 | 路径 | 数据视图 / 用途 | 基线 | 筛选参数 |
|---|---|---|---:|---|
| GET | `/api/v1/health` | 实际探测数据库连接 | — | 无 |
| GET | `/api/v1/metadata` | 指标、单位状态、字段清单、枚举、实时数量与数据块 | — | 无 |
| GET | `/api/v1/samples` | `v_sample_overview` | 61 | `sample_type`、`q`、`canonical_code` |
| GET | `/api/v1/beating` | `v_beating_analysis` | 52 | `material_code`、`min_revolutions`、`max_revolutions` |
| GET | `/api/v1/blends` | `v_blend_analysis` | 11 | 无 |
| GET | `/api/v1/fiber-paper` | `v_fiber_paper_analysis` | 61 | `sample_type`、`canonical_code` |
| GET | `/api/v1/recycled/cycles` | `v_recycled_cycle_summary` | 47 | `block_code`、`cycle_no` |
| GET | `/api/v1/recycled/details` | `v_recycled_cycle_detail` | 131 | `block_code`、`cycle_no` |
| GET | `/api/v1/quality` | `v_recycled_data_quality` | 4 | `block_code` |
| GET | `/api/v1/lineage` | `v_data_lineage` | 257 | `canonical_code`、`usage_type`、`file_name` |

列表统一使用 `page`（默认 1，最大 100000）、`page_size`（默认 50，最多 500）。越界页返回空数组且保留正确 `total`。
多选数据块使用重复参数，如 `?block_code=G01&block_code=G11`。样本类型为 `softwood`/`hardwood`/`blend`，原料为 `SW`/`HW`。
`q` 对样本编码和名称做不区分大小写的字面子串搜索；百分号、下划线不作为通配符。
不支持的筛选、任意排序字段、无效枚举及超限参数返回 422。排序固定为 `catalog` 中定义的稳定多字段顺序。

```json
{"data":[],"pagination":{"page":1,"page_size":50,"total":0,"total_pages":0},"meta":{"view":"fiber.v_sample_overview","indicators":[],"notes":[]}}
```

返回记录保留对应视图的全部字段，具体清单见 `/api/v1/metadata` 的 `views.*.columns`。
字段名为 `snake_case`；对外样本标识使用 `canonical_code`，实验内标签使用 `display_code`。
`NUMERIC` 序列化为 JSON 数值，不预先舍入；浏览器浮点数不能承担任意精度计算，精确存储以 PostgreSQL 为准。
`NULL` 返回 `null`；百分比为 0—100。时间为含时区的 ISO 8601。前端仅在显示层控制小数位。

### 2. 文献与科研问答接口（10 个）

详细请求、响应、会话与超时契约见[文献问答接入说明](LITERATURE_QA.md)及[问答记录说明](QA_HISTORY.md)。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/v1/literature/documents` | 返回 `enabled`、已完成导入的文献列表、说明及 `supports_general_questions`；不返回磁盘路径或密钥 |
| GET | `/api/v1/literature/discovery/health` | 只读检查当前发布快照的论文目录、FTS5 可用性、索引数量、缺失 ID（最多 20 个）、未核对与缺摘要篇数，以及论文级向量状态（`paper_vector_status`、数量和是否过期）。状态可为 disabled、empty、pending、ok 或 degraded。 |
| GET | `/api/v1/literature/documents/{document_id}/pdf` | 读取允许目录内的文献原 PDF，支持浏览器 `#page=N` 跳页 |
| GET | `/api/v1/literature/images/{checksum}` | 读取历史缓存中校验通过的引用原图 PNG |
| POST | `/api/v1/literature/ask` | 提交科研问题（`question`、`request_id`，可选 `conversation_id` 续接多轮对话）。首次接收返回 202，已完成的相同请求重放返回 200。同一提交编号更改问题、切换对话或在新建与追问之间切换返回 409 |
| GET | `/api/v1/literature/history` | 公开问答历史列表，支持 `page`、`page_size`、字面子串搜索 `q`。按对话聚合时传 `grouped=true`，支持搜索首问、追问及自定义标题，返回 `title`、`pinned_at`、`latest_question`、`turn_count`，置顶优先，其余按最近活动倒序。无搜索条件的历史首页通过顶层 `resume_conversation_id` 指定正在生成或最近提问的对话，不受置顶和分页影响。其余页面或无记录时该字段为 `null`。叠加 `deleted=true` 只返回回收站摘要 |
| POST | `/api/v1/literature/history/{record_id}/pause` | 单 Agent 协作暂停，202 `processing` 且 `pausing=true` 表示已请求。继续订阅或轮询，收到 `paused` 才表示已保存。若抢先完成则保留结果 |
| POST | `/api/v1/literature/history/{record_id}/resume` | 从已保存的检查点继续同一轮，202 返回处理中记录，200 返回当前终态。409 表示状态不符或检查点损坏，429 表示其他任务占用槽位 |
| POST | `/api/v1/literature/history/{record_id}/cancel` | 停止指定轮次，已完成时返回原结果。200 返回终态记录，主动停止为 `cancelled`。清理尚未结束时返回 202，可继续订阅或轮询 |
| POST | `/api/v1/literature/conversations/{conversation_id}/manage` | 公开管理对话。JSON 的 `action` 可取 `rename`（传 1–100 字符的 `title`）、`pin`、`unpin`、`delete`、`restore`。有进行中轮次时删除返回 409。返回 `id`、`title`、`pinned_at`、`deleted_at` |
| GET | `/api/v1/literature/history/export` | 流式导出全部公开问答记录的 JSONL（`application/x-ndjson`） |
| GET | `/api/v1/literature/history/{record_id}` | 公开读取记录状态、结果、证据、配置、实时处理进度快照（`processing` 和 `paused` 时返回 `progress`，自动恢复执行期间附带 `progress.recovering=true`，沿用原记录 ID）及遗留历史评价（不含 `can_feedback`） |
| GET | `/api/v1/literature/history/{record_id}/stream` | 订阅单条问答记录的 SSE（`text/event-stream`）实时处理进度流（推送 `progress`、`complete`、`error` 事件与保活心跳）。进度摘要仅展示预定义操作及受限元数据。`evidence_count` 按已交付给模型的可引用编号去重，未交付结果不计入 |
| GET | `/api/v1/literature/conversations/{conversation_id}` | 公开读取对话的自定义标题、置顶时间和全部轮次（按 `turn_index` 升序，含进行中轮次的实时进度快照） |
| GET | `/api/v1/literature/history/{record_id}/citations/{reference}/location` | 查询指定问答记录中引用编号 `[reference]` 对应的文献页码范围与原文高亮区域坐标 |

### 3. 文献提取与审核接口（9 个）

详细参数、提取流程与审核版本规则见[提取与审核说明](LITERATURE_EXTRACTION.md)。

| 方法 | 路径 | 用途 |
|---|---|---|
| POST | `/api/v1/literature/extractions` | 提交 PDF 原始字节（`Content-Type: application/pdf`）启动整篇自动或指定表格提取；首次 202，已完成幂等重放 200 |
| GET | `/api/v1/literature/extractions` | 公开任务摘要列表，按时间、ID 倒序，支持 `page`、`page_size` 与字面搜索 `q` |
| GET | `/api/v1/literature/extractions/{record_id}` | 公开读取任务状态、处理进度、来源、完整证据/结果快照与审核汇总（`can_review=true`） |
| GET | `/api/v1/literature/extractions/{record_id}/pdf` | 公开读取该任务对应的原文 PDF |
| GET | `/api/v1/literature/extractions/{record_id}/export` | 公开导出该任务的单行 JSONL 快照 |
| GET | `/api/v1/literature/extractions/{record_id}/page` | 公开获取受限工作进程渲染的原文页 PNG（支持 `?page=N`） |
| POST | `/api/v1/literature/extractions/{task_id}/reviews/{record_id}` | 公开保存候选数据的新审核版本（校验 Origin 与 `expected_revision` 乐观锁） |
| GET | `/api/v1/literature/extractions/{task_id}/reviews/{record_id}/events` | 公开查看候选数据各审核版本的修改前后内容、决定与时间（按版本倒序） |
| GET | `/api/v1/literature/extractions/{task_id}/confirmed` | 公开导出该任务当前已确认记录（`format=jsonl` 或 `format=csv`） |

### 4. 性能预测接口（3 个）

纯系数推理，直接读取 `deploy/` 交付系数，不访问实验数据库；科学口径见[性能预测说明](PREDICTION.md)。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/v1/prediction/metadata` | 返回模型版本指纹、适用树种、训练范围、必填特征、示例输入与限制说明 |
| POST | `/api/v1/prediction/fiber` | 基于实测纤维指标直接预测 9 项纸张性能 |
| POST | `/api/v1/prediction/degree` | 基于打浆度（°SR）整链预测 12 项中间纤维与 9 项纸张性能 |

### 5. 评测工作台接口（10 个，私有）

需在服务端启用文献 Agent 且配置 `FIBERSCOPE_EVALUATION_TOKEN`，请求携带 `Authorization: Bearer <token>`（未启用或未配置令牌返回 404，令牌错误返回 401）；详情见[评测工作台说明](evaluation-dashboard.md)。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/v1/evaluation/cases` | 获取评测题库、题组、可用题集（`regression`/`holdout`）与当前运行时指纹 |
| GET | `/api/v1/evaluation/system-runs` | 读取系统闭环场景清单，自动归档本地报告，返回最近 50 批的状态、版本、环境及逐场景结果 |
| POST | `/api/v1/evaluation/system-runs` | 提交固定系统评测，`category` 取 `all`、`multi_turn`、`streaming`、`pause_recovery` 或 `cache_performance`，返回 202 和批次 ID。已有排队或运行中批次返回 409 |
| GET | `/api/v1/evaluation/runs` | 列出指定题集最近评测批次摘要（`suite=regression|holdout`，最多 100 批） |
| POST | `/api/v1/evaluation/runs` | 创建并入队新评测批次（`suite`、`run_mode=full|first_round`、`ids`），返回 202 与批次 ID |
| GET | `/api/v1/evaluation/runs/{batch}` | 获取评测批次详情、逐题摘要、DeepSeek Token 用量与遥测统计 |
| GET | `/api/v1/evaluation/runs/{batch}/cases/{key}` | 获取单题作答轨迹、评分明细、人工校准记录与遥测数据 |
| POST | `/api/v1/evaluation/runs/{batch}/retry` | 从父批次创建补跑批次（仅重试可重试失败/中断题），返回 202 |
| POST | `/api/v1/evaluation/runs/{batch}/rescore` | 复用父批次已完成终稿仅重跑评分（`ids`），返回 202 |
| POST | `/api/v1/evaluation/runs/{batch}/cases/{key}/calibration` | 为已评分题目追加人工校准分数与说明 |

## 指标与科学口径

`metadata.indicators` 提供 `key`、`name`、`unit`、`group`、`scope`、`unit_status`。
核心数据使用 12 项 `fiber` 与 9 项 `paper` 指标；再生纸浆使用 12 项 `fiber`、10 档 `distribution` 和 3 项 `strength` 指标。
透气度 `unit_status=tentative`，单位暂定 `μm/(Pa·s)`；耐折度 `unit_status=unconfirmed`、`unit=null`。
14 个数据块保持处理条件未知；4 条质量记录对应 Excel 行 5、6、13、60，保留原值。
复配端点 `zk010`/`zk100` 复用 `HW_R08000`/`SW_R14000`。强度和指数分开，不做因果、评分或预测结论。

## 错误与连接

错误格式为 `{"error":{"code":"INVALID_QUERY","message":"...","request_id":"..."}}`（参数校验错误可附带 `details` 字段）。
422=`INVALID_QUERY`，503（PostgreSQL 数据库不可用）=`DATABASE_UNAVAILABLE`，500=`INTERNAL_ERROR`，其余应用层 HTTP 错误（401/403/404/409/413/415/429/503/504 等）=`HTTP_ERROR`。
响应头 `X-Request-ID` 与错误编号一致。错误不返回数据库连接信息、密码或 SQL。
应用账号仅接受 `fiber_app` 或 `fiber_reader`；所有实验数据查询强制只读、参数化并设置超时。
接口当前无普通用户登录体系；实验数据、性能预测、问答历史、引用定位与文献提取记录公开可读，问答停止、对话管理和文献审核对所有访问者开放；私有评测工作台通过 `Authorization: Bearer` 令牌鉴权。部署时仅限可信网络或在反向代理增加访问控制。

## 已下线接口与变更说明

- **问答评价接口已下线**：原 `POST /api/v1/literature/history/{record_id}/feedback` 接口与详情响应中的 `can_feedback` 字段均已移除，请求 `/feedback` 路径返回 404。早期写入 `qa_history.sqlite3` 的历史 `feedback` 记录仍在详情与 JSONL 导出中保持只读兼容；新提交记录的 `feedback` 恒为 `null`。
- **会话 Cookie 边界**：`fiber_qa_session` 与 `fiber_extraction_session` Cookie 仅用于 `POST /ask` 与 `POST /extractions` 的 `request_id` 幂等去重，不构成账号或读写隔离；公开写入接口（提问、上传提取、文献审核）均校验 `Origin`/浏览器站点信息，文献审核同时校验结果状态、原文证据及 `expected_revision` 乐观锁。
- **异步提问与超时**：`POST /api/v1/literature/ask` 首次接收返回 202 处理中记录，前端以记录 ID 轮询，模型超时/失败保存在记录中；默认引擎为单 Agent（`LITERATURE_ENGINE=agent`、`LITERATURE_AGENT_ARCHITECTURE=single`），默认总超时 `LITERATURE_TIMEOUT_SECONDS=370`（允许范围 5—600 秒）。完整契约见[QA_HISTORY.md](QA_HISTORY.md)。
