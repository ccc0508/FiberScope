# Ubuntu单机部署

部署结构：Nginx提供`/fiberscope/`，后端仅监听`127.0.0.1:8010`，PostgreSQL仅本机访问。
同机原有网站可继续使用根路径；服务保持一个worker，与SQLite记录库的单实例锁匹配。

## 目录

| 路径 | 内容 |
| --- | --- |
| `/opt/fiberscope/releases/<version>` | 版本代码和前端构建 |
| `/opt/fiberscope/current` | 当前版本软链接 |
| `/opt/fiberscope/venv` | 在Linux重新安装的Python环境 |
| `/etc/fiberscope/backend.env` | 数据库连接配置，root:fiberscope，0640 |
| `/etc/fiberscope/literature.env` | 私有模型配置，root:fiberscope，0640 |
| `/var/lib/fiberscope/rag-data` | 文献索引、PDF、问答、提取与审核记录 |
| `/var/www/fiberscope-public/fiberscope` | 指向当前版本的frontend/dist |

将版本内`.rag-data`链接到持久数据目录，并将`backend/.env`、`backend/.env.literature`
分别链接到上述私有配置。私有配置和实际业务数据不得进入代码包或Git。
本次Linux验证使用Python 3.12；实际依赖已固定在`requirements-server-lock.txt`，包含Linux额外依赖，
重建时优先使用该文件安装，并重新执行部署验收。

## 前端与反向代理

```sh
npm ci
npm run build -- --base=/fiberscope/
```

`BASE_URL`同时作用于路由、接口、PDF、下载和图标。根路径构建继续使用默认`/`。
将`fiberscope.nginx.conf`包含在所选server块中；应先备份原配置，再执行`nginx -t`并reload。
Cookie路径必须随代理改写，才能在子路径下保存提交会话、幂等状态和问答评价权限。
代理覆盖Host及转发头，保证Origin检查正确；后端端口不得直接开放公网。

安全头与缓存配置说明：
- `/fiberscope`与`/fiberscope/`均开启`absolute_redirect off;`，避免前置TLS代理下`301`或目录重定向降级为`http://`。
- Nginx在`location`中使用`add_header`会清空父级`server`块的`add_header`继承，因此片段内每个`location`均显式补齐`X-Content-Type-Options "nosniff" always`、`X-Frame-Options "SAMEORIGIN" always`与`Referrer-Policy "strict-origin-when-cross-origin" always`。
- `/fiberscope/api/v1/literature/images/`单独配置`location`，透传后端的`Cache-Control: private, max-age=86400`，避免被通用API的`Cache-Control: no-store`叠加冲突；其余`/fiberscope/api/`响应统一返回`Cache-Control: no-store`。

HTTPS/TLS与HSTS部署要求：
- 本片段保持`include`兼容，可复用已有HTTP入口，但生产环境应配置域名并通过HTTPS（443 TLS入口或可信前置TLS代理，并将HTTP跳转至HTTPS）对外服务，以保障会话Cookie的`Secure`属性、评测管理令牌传输与浏览器安全上下文；若443已有服务，应协调虚拟主机/SNI配置而不能直接覆盖。
- 将本片段`include`到HTTPS `server`块时，需取消每个`location`内`add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;`的注释（同样因为`location`级`add_header`会覆盖`server`级HSTS头）；切勿在纯HTTP `server`块中启用HSTS。若TLS由前置可信代理终结，需确保仅由可信代理传递正确的`X-Forwarded-Proto: https`。

## 数据迁移与验收

1. 保存原服务器配置和应用状态，准备独立的用户、版本及数据目录。
2. 使用PostgreSQL 18的逻辑备份恢复实验库，先创建所需角色；应用使用独立随机密码及只读角色。
3. SQLite使用在线备份，包含WAL中已提交内容；同时迁移PDF、Chroma索引和提取检查点。
   迁移前后确认没有处理中任务，文件指纹一致；不能只复制Git代码。
4. 从源库只读导出八个视图的行数及内容指纹，与目标库逐项比较；执行V012并检查只读权限。
5. 启用`fiberscope.service`，验证健康、筛选、分页、PDF、页图、导出、Origin和Cookie。
6. 运行后端测试及实际浏览器检查，检查原网站仍可访问、内存及磁盘占用，并完成持久数据备份。

部署后通过systemd开机启动及故障重启。当前问答、提取各只能并行处理一个任务；增加worker之前需调整任务与记录协调。
容量以实际监测为准：2GB机器还运行其他应用时，应限制数值库线程、并发和服务内存，避免影响原服务。

## 本地定时备份

安装`fiberscope-backup.service`和`fiberscope-backup.timer`后，启用timer，并手动执行一次service验收。
每天上海时间约03:30执行（允许5分钟随机偏移）；保留最近14份完整快照。
备份位于`/var/backups/fiberscope/`，只允许root读取，包含私有配置及角色密码散列，不得放到公开网页目录。
PostgreSQL使用逻辑备份，SQLite使用在线备份；同时保存PDF、向量文件和提取检查点。
当前为同机备份，尚未配置异地存储。恢复时先校验manifest，再在独立目录/数据库验收，避免直接覆盖运行数据。
