# 问答历史与评测素材

## 使用

文献问答页提供公开的“问答历史”。服务端接收问题后先保存处理中记录，再在后台生成回答。
页面通过 SSE 接收进度，断流时可回退到轮询。离开页面只断开订阅，后台继续处理到完成或总时限（`LITERATURE_TIMEOUT_SECONDS` 默认 370 秒，范围 5—600 秒；默认单 Agent 引擎内部预算上限 240 秒并带 30 秒进程硬超时宽限，支持文献与实验数据联合问答）。
刷新页面优先恢复正在生成的对话，否则恢复最近提问的对话。置顶只影响历史列表排序。历史可搜索、分页、打开详情、定位引用原文、重新提问。追问会参考近四轮已完成问答，跳过已停止和失败的轮次。
在线用户评价提交功能（原 `POST /api/v1/literature/history/{record_id}/feedback`）及 `can_feedback` 字段已下线；历史记录中早期已保存的评价仍可在详情与导出中只读查看，不再支持新增或修改评价。
“导出全部记录”下载 JSONL，包括所有访问者未删除的记录及早期遗留评价，不受当前列表搜索/分页限制。

### 暂停与继续

- 默认单 Agent 引擎支持“暂停生成”。当前模型决策或整批工具会先完成。页面显示“已暂停”后可以关闭浏览器，稍后通过历史记录中的“继续生成”恢复。若任务先完成，以最终回答为准。
- 已暂停的任务释放执行槽位。可以新建对话，同一对话需要先继续或结束本轮。其他问题正在生成时，继续请求返回 429，可稍后重试。暂停与继续沿用公开对话的操作范围。
- 已暂停的页面在重新获得焦点、恢复可见时检查状态，可见期间每 15 秒同步一次。其他访问者继续生成后，页面会重新订阅进度。
- 恢复时若子进程启动或初始化失败且原断点仍完整，记录回到暂停状态（`resume_start_failed`），可以重试。继续生成后，后台会在发出下一次模型或工具请求前撤销原断点的自动恢复资格，完成该步骤后再保存新的进度。
- 断点校验覆盖向量模型、重排、检索阈值、上下文补全策略及长度限制、表格和图片检索配置。单独轮换密钥不影响校验。旧版缺少检索配置摘要的断点无法继续，需要结束任务后重新提问。
- 继续沿用原记录、运行编号、对话上下文、证据编号、依赖输出和剩余预算。暂停等待时间不计入运行耗时。原始问题中的日期以最初提问时间为准。恢复时已有结果沿用快照，新查询读取当时数据库，跨暂停期间不保持数据库事务。
- 主动停止或结束任务后无法从该轮继续。已确认暂停的记录在服务重启后仍可手动继续。旧引擎、多 Agent 和首轮评测未接入。

### 异常中断自动恢复

网站单 Agent 引擎在准备下一轮决策、准备派发工具、准备生成终稿及准备校验答案时保存断点。正在运行的问答进程异常退出后，后台会检查本轮进度。API 服务重启时也会主动检查，不需要打开网页。正常停服时，后台最多留出 10 秒让正在进行的操作完成并交接。

| 中断位置 | 后续行为 |
| --- | --- |
| 原进程仍持有执行锁 | 等待原进程退出或提交结果，不并发启动另一份。等待超出服务超时配置加 30 秒时标记 `recovery_busy` |
| 安全断点已提交 | 校验原记录、运行环境和证据账本后继续同一轮。每次连续运行最多自动恢复一次，继续沿用剩余预算 |
| 再次中断且仍有安全断点 | 转为已暂停（`recovery_limit`），保留进度，由用户决定是否继续 |
| 请求可能已经发出，结果尚未提交 | 标记 `recovery_uncertain`，不自动重发。重新提问会从头执行，供应商可能再次计费 |
| 已提交终稿但未写入历史 | 校验运行编号、问题及结果摘要，直接按原证据账本补存，不重新生成 |
| 文件损坏或校验失败 | 缺失、损坏或身份不匹配时标记 `recovery_invalid`。环境或证据变更时暂停并提示用户 |
| 用户暂停或停止 | 暂停等待手动继续，停止记录不再自动执行 |

自动恢复不重试已经返回的模型错误、校验失败或整轮超时。此机制无法保证在任意指令中断后继续，也不会重新执行结果不确定的整批工具。若要定位异常，可在后台检查对应运行目录的 `state.json`、`worker.stderr.log` 及问答记录中的 `reason_code`。恢复后 `agent_run.resumptions` 记录恢复阶段、剩余时间和此前已用次数。

### 停止与管理

- 按“停止生成”后，后台只终止指定轮次的进程树，清理完成后释放问答槽位。重复操作不会改变已完成的结果。已经发给供应商的请求仍可能计费。
- 所有访问者均可停止生成、重命名、置顶、删除及恢复对话，操作对所有人有效。删除前必须结束正在生成的轮次。删除会隐藏整段对话及其历史导出和引用定位，保留回收站摘要、数据库记录与备份。软删除不用于清除敏感数据。
- 回答下方可复制正文、复制 Markdown 或下载本轮笔记。对话标题栏及历史菜单可导出整段 Markdown 科研笔记。笔记按轮次标识引用，保留来源定位及证据快照。图片保留文献 ID、图片 ID、图名和页码，不嵌入图片文件。
- 实验查询卡片可下载独立 CSV，使用保存的查询结果和单位，不重新查询或调用模型。结果被截断时文件名及表中都有标记。表格文本中可能被电子表格解释为公式的内容会加单引号保护。

### 检查点与备份

记录库迁移至 v5。新增 `qa_recovery` 表，仅保存运行编号、执行阶段、校验摘要、更新时间和本次自动恢复次数。进入终态或暂停后自动清除对应行。为兼容原表状态约束，已暂停的轮次在库内使用 `interrupted` 和 `user_paused` 或 `resume_incompatible`，API 显示 `paused`。`pause_digest` 仅在服务端保存。检查点缺失或损坏时拒绝继续。运行配置、文献目录或证据校验不通过时仍保持暂停，用户可结束该轮后重新提问。

在安全边界先写入 `checkpoint.next.json`，SQLite 提交摘要后再原子替换 `.rag-data/agent-runs/<run_id>/checkpoint.json`。中断时只使用与已提交摘要匹配的版本。整轮超时后仍可取回已提交的最终答案，不发起新请求。

断点包括模型消息、原图、待派发动作及任务和预算状态，不进入公开详情或 JSONL。完成或取消时清理检查点。软删除仅隐藏对话，恢复对话后仍可操作。运维应限制本机目录访问，迁移时停服并连同记录库、运行目录、`.rag-data/tool-traces.sqlite3` 和原文献库一并保存。单独备份历史库无法继续暂停的任务。

## 存储与会话

记录库为`LITERATURE_DATA_DIR/qa_history.sqlite3`，默认项目根目录`.rag-data/qa_history.sqlite3`。
服务启动或首次使用时自动升级至版本 5，保留对话管理元数据及手动暂停记录。只写此记录库，不修改实验PostgreSQL、文献元数据、PDF或向量索引内容。
SQLite使用WAL和短事务；一个Uvicorn进程使用一个后台线程执行问答、每次运行一个受总时限约束的独立子进程（默认 `LITERATURE_ENGINE=agent`、`LITERATURE_AGENT_ARCHITECTURE=single`、`LITERATURE_TIMEOUT_SECONDS=370`，上限 600 秒）。
`.qa-history.lock`阻止多个API进程同时使用此记录库，避免错误地将另一进程的任务标成中断。
为兼容旧库的状态约束，主动停止保存为 `interrupted` 和 `reason_code=user_cancelled`，API 及 JSONL 统一返回 `cancelled`。重启时检查上次遗留的处理中记录，缺少可用运行日志的旧记录标为 `interrupted`。未接收的422/403/429请求不建立问答记录。

服务端签发256位随机会话标识，数据库仅保存其SHA-256。Cookie为HttpOnly、SameSite=Lax，限定路径
`/api/v1/literature`，有效期180天；HTTPS请求设置Secure。本地HTTP可用于开发。
列表、详情、引用定位及导出公开可读，包含已有和新增记录；详情不再返回 `can_feedback` 字段，原评价写入接口已下线（访问返回 404），不存在的记录返回 404。伪造未注册Cookie只会创建新会话。
所有历史响应为Cache-Control: no-store。列表不返回会话标识，JSONL也不包含会话标识或提交幂等键。
这不是账号体系。`fiber_qa_session` Cookie 仅用于 `POST /ask` 的 `request_id` 提交幂等；清除Cookie、换浏览器、换设备或分享域名变化不影响查看及导出。
记录长期保存在服务器数据目录，没有按Cookie到期清理记录的机制。历史问题、回答、引用及早期遗留评价对所有能访问本站的人可见；提交前页面明确说明公开保存。

POST检查Origin/浏览器站点信息以防跨站操作。Vite代理覆盖X-Forwarded-Host为浏览器访问的Host；
其他反向代理也必须覆盖而不是信任外部传入的此头，透传正确的HTTPS协议，并保持后端仅供可信代理访问。
前后端跨源部署须显式配置可信CORS域名并调整浏览器credentials/Cookie策略；本版本使用同源部署。

## 保存内容

- questions：问题、状态、UTC时间、端到端耗时、失败原因和结果快照。
- result：回答、最终引用、逐条结论与引用编号；全部通过筛选并交给模型的检索片段（最多top_k条），包括未使用的片段和分数。
- configuration：Embedding/LLM provider和模型、维度、top_k、min_score、提示词与流程代码SHA-256、文献ID/文件SHA-256。
- generation_calls：每次应用层生成调用的usage和是否生成结构化结果；Embedding usage单独保存。
- feedback：保留的遗留评价表（评分、标签、说明、最后更新时间），仅用于历史记录只读读取与导出；在线评价提交接口已下线，新记录的 `feedback` 为 `null`。它不等同于专家审核或参考答案。

密钥、provider服务地址、数据库密码、原始供应商错误、磁盘路径不进入快照。
Token用量只保存供应商实际提供的整数；未提供或子进程超时未返回时为未知，不据此推算费用。
应用层生成调用次数不包含SDK内部网络重试次数。分数为向量相似度，不是正确率。
无证据为no_evidence，空库为empty_library，引用校验失败为citation_validation_failed，
生成格式失败为provider_response_error，模型调用失败为provider_error，检索失败为retrieval_error；
总时限为timeout，其他子进程/配置失败为worker_error，重启中断为service_restarted；Agent 引擎失败原因还包括 `invalid_citations`、`missing_literature_citations`、`invalid_research_output`、`initial_decision_format_failed` 与 `agent_incomplete`。
子进程被强制终止时无法回传尚未返回的片段或用量；保留接收时配置、问题和失败状态，不补造证据。
接收记录写入失败则不启动模型；完成写入失败返回明确保存失败提示，客户端不显示“已保存”。

## API（前缀/api/v1/literature）

| 方法/路径 | 契约 |
|---|---|
| POST /ask | `{"question":"问题","request_id":"UUID"}`；question 2—2000字符；request_id可省略，前端总是提供 |
| GET /history | page默认1，page_size默认10最多100，q字面子串搜索最多200字符；固定时间倒序+ID倒序 |
| GET /history/{record_id} | 公开的完整结果、配置及历史遗留评价（不含 `can_feedback`）；处理中也可读取 |
| GET /history/{record_id}/citations/{reference}/location | 按引用编号 `[reference]` 查询对应文献的页码范围与原文高亮区域坐标 |
| POST /history/{record_id}/pause | 请求在下一处安全边界暂停，202 时继续等待确认 |
| POST /history/{record_id}/resume | 继续同一轮，202 时重新订阅进度 |
| POST /history/{record_id}/cancel | 停止指定轮次，200 返回最终状态，202 表示仍在清理 |
| GET /conversations/{conversation_id} | 获取标题、置顶时间和全部问答 |
| POST /conversations/{conversation_id}/manage | 通过 action 选择 rename、pin、unpin、delete 或 restore，重命名需传 title |
| GET /history/export | 流式JSONL，所有未删除对话的记录，包括失败记录与早期遗留评价，读取事务提供一致快照 |

注：原 `POST /history/{record_id}/feedback` 接口及 `can_feedback` 字段已下线，请求该路径返回 404。

POST /ask已从同步答案改为记录响应：首次接收202，包含id/status=processing；随后轮询GET /history/{record_id}。
相同会话+相同request_id重复提交不会再次调用模型；完成后重放返回200及同一记录。
相同编号不同问题返回409，另一个问答占用槽位返回429。模型失败/超时通过历史status=failed返回，
error_status保留503/504；status还包含answered/refused/interrupted/cancelled/paused。
记录有result（可为null）、feedback（可为null）、configuration、created_at/completed_at、latency_ms、reason_code。
result内部保留原回答的answer/citations。客户端等待请求超时时应先查看历史或沿用原提交编号重试。

## 管理导出与备份

在项目根目录运行：

```powershell
.\.venv\Scripts\python.exe scripts/manage_qa_history.py export
.\.venv\Scripts\python.exe scripts/manage_qa_history.py backup
```

默认写入已忽略的`backups/qa_history_UTC时间戳.jsonl`或`.sqlite3`；已有文件拒绝覆盖。
可用`--database`指定记录库、`--output`指定新文件。网站也提供公开全量JSONL导出；本地脚本用于备份及管理导出。
备份使用SQLite在线backup，包含已提交的WAL数据，并执行integrity_check；不要在运行期间只复制主.sqlite3文件。
恢复时先停止API，保存现有记录库，将备份放入新的数据目录并指定LITERATURE_DATA_DIR（需完整文献快照），
或在确认保留原库后替换记录库。不要让旧库的-wal/-shm文件和恢复库混用。
恢复后所有浏览器均可查看和导出旧记录（含历史遗留评价）。
PostgreSQL备份不包含此库；`.rag-data`、备份、真实导出均不进入Git。

## eval边界

JSONL schema_version=1，是评测素材。先人工标注参考答案及应命中的证据，再分离调参集和验收集。
可以比较检索召回、回答正确性、结论与引用一致性、拒答能力及延迟；不把用户“有帮助”直接当标准答案。
本次没有执行Ragas评分，也没有建立正式文献问答质量基准。
