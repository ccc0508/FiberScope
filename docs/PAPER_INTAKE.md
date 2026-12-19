# 文献管理与人工确认

本阶段把上传和确认接到文献问答页，原有“文献数据”仍用于提取实验数据。**待建索引**表示元数据已确认，尚不可检索。当前流程不写入 Chroma、章节、图表向量或问答库快照。

## 启用

1. 在原文献问答环境中安装 `backend/requirements-parsing-review.txt` 的依赖。上传前由 PyMuPDF 检查 PDF 和页数。
2. 保留 `backend/.env.literature` 现有配置，启用 `LITERATURE_ENABLED=true`，将 `LITERATURE_INTAKE_TOKEN` 设为独立的随机管理令牌。可用 `python -c "import secrets; print(secrets.token_urlsafe(32))"` 生成。留空时入口隐藏，管理接口不注册。
3. 在服务端 `backend/.env.mineru` 配置 `MINERU_API_TOKEN`。服务地址限 `https://mineru.net`，默认模型为 `vlm`。没有解析令牌仍可核对历史记录，上传和重试停用。
4. 重启后端，使用更新后的前端打开“文献问答 → 管理文献”，输入文献管理令牌。令牌仅在窗口打开期间保存在内存中。仅在本机或 HTTPS 下使用，避免在公网 HTTP 传输令牌和论文。反向代理需允许 PDF 请求体，应用限制为 25 MiB、200 页。

## 核对与恢复

- 选择 PDF 会把原文件发送给 MinerU。仅上传获准外发的文件。原文以 SHA-256 去重，改文件名不会绕过检查。每个数据目录同时处理一份文件。
- 解析中可关闭页面。后端保存 MinerU 原始 ZIP，仅读取受大小限制的内容清单，不将远端文件名解压到文件系统。正文、表格、图像的统计为解析块数，图片可能包含标志等非科研插图。
- 待确认时对照前两页文字或下载原件，核对标题、作者顺序与出版年。每行一位作者。检查重音、脚注和出版年份，DOI 与摘要可留空。预填采用启发式规则，可能有错漏。确认后保留原始建议和最终字段，当前不支持二次编辑。
- 若解析失败或进程中断，在记录里点“重试解析”。已保存批次号时继续轮询。尚未获取可用批次或服务明确判定失败时将重新提交，可能再次消耗额度。中断识别依赖同一数据目录的本地文件锁。
- 备份 `LITERATURE_DATA_DIR/paper-intake/`，包括 `catalog.sqlite3`、各文件哈希目录下的 PDF 和解析包。备份前等待当前解析完成并停止写入。勿将目录置于静态站点或提交 Git。

## 目录边界

启用后，服务启动时按活动库中已有文本块的文档 ID 和 PDF 哈希匹配 `paper_identities.json`，幂等迁移已核对的书目信息。重启不会覆盖确认值。网页 Agent 优先从该 SQLite 读取元数据，仍由原始索引决定可检索文档范围。未启用时及独立命令行默认使用旧目录。未索引的 PDF 及其标题、摘要和正文不会加入模型上下文。

## 管理 API

管理接口统一位于 `/api/v1/literature/intake`，使用 `Authorization: Bearer <管理令牌>`。下表中的 `{digest}` 是 64 位小写 PDF SHA-256。

| 方法 | 相对路径 | 功能 |
| --- | --- | --- |
| GET | 根路径 | 解析服务配置状态、活动目录与导入记录 |
| POST | `?filename=paper.pdf` | 上传 application/pdf 原始字节，返回 202 和记录 ID |
| GET | `/{digest}` | 查看解析建议或确认结果 |
| GET | `/{digest}/pdf` | 下载待核对的原文 |
| POST | `/{digest}/retry` | 重试失败记录 |
| POST | `/{digest}/confirm` | 提交 title、authors 数组、year 整数及可选 doi、abstract |

状态依次为 `parsing`、`review`、`confirmed`。解析异常进入 `failed`，重试回到 `parsing`。状态变更和确认写入在同一 SQLite 事务中完成。
