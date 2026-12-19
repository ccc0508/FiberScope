# 植物纤维只读 API

FastAPI + Psycopg连接池。全部业务查询仅使用8个数据库分析视图。
接口契约见 [API_CONTRACT.md](../docs/API_CONTRACT.md)。

实验数据库连接保持只读；科研问答默认采用单 Agent 引擎（支持文献与实验数据联合只读问答），问答历史写入独立SQLite记录库（在线评价写入接口已下线，历史评价只读保留），见[问答记录说明](../docs/QA_HISTORY.md)。
文献整篇自动发现/提取及指定表格任务、原文证据、候选结果和人工审核版本保存于另一个独立SQLite记录库，接口和使用脚本见[提取与审核说明](../docs/LITERATURE_EXTRACTION.md)。
性能预测接口直接读取 `deploy/` 系数文件执行纯系数推理，不访问数据库，见[性能预测说明](../docs/PREDICTION.md)；私有评测工作台需配置 Bearer 令牌并将批次记录写入 `evaluation.sqlite3`，见[评测工作台说明](../docs/evaluation-dashboard.md)。

## 安装

在项目根目录的PowerShell中执行（本次验证环境为Python 3.14.2）：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend/requirements-lock.txt
Copy-Item backend/.env.example backend/.env
```

编辑本地 `backend/.env`，填写只读账号连接信息。该文件已被Git忽略。
不要使用postgres或fiber_importer；程序只接受fiber_app或fiber_reader。
新环境的fiber_app需要管理员执行一次V011并通过psql的 `\password fiber_app` 设置密码。
本机原数据库已于2026-09-13通过接入脚本应用V011、配置随机密码并完成V012和后端测试。
现有backend/.env已经连接127.0.0.1:5432，不要覆盖它或重复创建账号。

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000
```

- 交互文档：<http://127.0.0.1:8000/docs>
- 健康检查：<http://127.0.0.1:8000/api/v1/health>
- OpenAPI：<http://127.0.0.1:8000/openapi.json>

也可以显式使用恢复演练生成的环境文件，不需要复制为backend/.env：

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --env-file tmp/restore_时间戳/app.env --host 127.0.0.1 --port 8000
```

环境变量优先于.env文件。不要把环境文件内容复制到日志或提交到Git。

## 验证

集成测试必须显式提供环境文件；未设置时数据库集成用例跳过，不应据此宣称通过完整验收。
优先使用独立恢复实例，测试不会执行正式导入或修改业务数据。

```powershell
$env:TEST_DB_ENV = 'C:\path\to\project\tmp\restore_时间戳\app.env'
Set-Location backend
..\.venv\Scripts\python.exe -m pytest -q
```

测试包含全部视图逐行逐字段对照、基线数量、稳定分页、筛选、搜索通配符转义、参数注入、
错误编号、CORS、只读权限、空值、两端样本复用、4条质量异常、单位和数据块未知状态。

## 系统闭环评测

在[评测工作台](../docs/evaluation-dashboard.md#系统闭环评测)可以按类别运行、查看场景明细及对比历史批次，也支持命令行运行。

在项目根目录运行[场景清单](../data/system-eval/system-closure-v1/scenarios.json)中的全部 12 个场景，或用 `--category` 单独运行一类。每次运行使用临时数据，默认写入 `output/system-closure-v1/<UTC时间>.jsonl`。可通过 `--output` 指定报告文件。

```powershell
.\.venv\Scripts\python.exe -X utf8 backend/eval_runtime/system_closure.py
.\.venv\Scripts\python.exe -X utf8 backend/eval_runtime/system_closure.py --category streaming
```

| 类别 | 检查内容 |
| --- | --- |
| `multi_turn` | 检查送达模型的历史轮次、角色与顺序，验证更改条件、重建服务、新会话隔离、失败轮次跳过、澄清后查库和重复提交 |
| `streaming` | 通过本机 HTTP 接收 SSE，检查首帧、阶段顺序、断线重连、成功与失败终态、历史一致性，检查同一请求只启动一次 |
| `pause_recovery` | 在 SQL 执行中请求暂停，重建服务后继续文献检索，验证上游结果、引用和预算保留。覆盖取消、重复恢复和异常中断 |
| `cache_performance` | 对比独立进程和问答内常驻进程的读表结果与证据，检查跨问答隔离、资源加载次数、故障回收与并发上限 |

每行对应一个场景。`test_count` 包含参数化用例，`duration_ms` 汇总测试准备、执行和清理时间。`metrics` 按用例记录实测数据，`failures` 列出失败位置。任一用例失败、跳过或清单中的测试函数未被收集，场景即失败，命令返回非零退出码。CI 在后端全量测试中同步生成报告，可下载 `system-closure-v1` 构件查看。

流式场景从提交问题开始计时，`first_progress_ms` 截止首个完整进度事件，`complete_ms` 截止流结束。缓存场景在两个独立问答中各读同一张测试表 11 次，分别统计首次调用的 2 个冷样本和后续的 20 个热样本。热调用 P95 取升序第 19 个值，`median_speedup` 为冷调用中位耗时除以热调用中位耗时。独立进程的单次读表另记为 `one_shot_ms`。耗时用于同环境比较，CI 以进程复用、加载次数和结果一致性作为通过条件。

这套评测固定模型响应和 SQL 查询数据，流式测试按收到的事件推进模拟工作进度。它不调用外部模型，不读取生产问答库。回答质量、浏览器渲染及真实模型端到端延迟需另行验证。

## 原数据库首次接入

`scripts/connect_original_database.py`用于本机5432端口原数据库首次接入；在项目根目录运行：

```powershell
.\.venv\Scripts\python.exe scripts/connect_original_database.py
```

管理员密码通过终端隐藏输入，不保存。脚本先以只读事务运行V005和V010；
若fiber_app不存在，先备份并校验归档，再在事务中创建账号并运行V012。
已有fiber_app时只核验账号和输入的密码，不重置密码或更改权限。
应用配置写入被Git忽略的backend/.env，之后自动运行后端测试。
脚本拒绝覆盖既有backend/.env。本机已接入完成，不需要再次运行。
如测试阶段失败，账号和配置可能已创建，需查看tmp中的无密码结果报告后再处理。

## 当前边界

实验数据接口仅允许 GET 只读访问。全站共 42 个现役操作，包含 10 个实验数据、10 个文献与科研问答、9 个提取与审核、3 个性能预测、10 个需 Bearer 令牌的私有评测工作台操作，完整清单见[API 契约](../docs/API_CONTRACT.md)。没有普通用户登录体系，也不提供实验数据写入或编辑接口。
默认仅监听本机。公网使用前需要反向代理访问控制、HTTPS和独立部署验收。
数据库不可用时返回503，不向客户端暴露连接信息。服务不会自动执行迁移或导入。
前端已提供10个主导航页面（6个实验数据页及文献问答、文献数据、性能预测、植物纤维术语，另含序章、论文原文阅读器与私有评测工作台），运行方式见[前端说明](../frontend/README.md)。
