# 现场日志工作台

同事用内网浏览器上传日志包，按项目、车间、进程、标签和正文时间查日志。Agent 可以通过 MCP 搜索证据、展开原文，再查指定 SVN 修订的代码。

## 在虚拟机启动

准备 Linux、Docker Engine、Compose v2 或更新版本，以及本地 SSD。先在 `config/projects.json` 填写项目和车间，源码仓库可以稍后再配。保留期默认 90 个自然日，时区默认 Asia/Shanghai。运行目录包含本仓库全部文件。

```sh
sudo sysctl -w vm.max_map_count=262144
cp .env.example .env
sh scripts/build.sh
docker compose up -d --no-build --wait --wait-timeout 300
docker compose ps
```

本机访问 `http://127.0.0.1:18760/`。在公司虚拟机的 `.env` 中将 `FIELD_BIND` 改成虚拟机内网 IPv4 地址，重新运行上述启动命令，同事即可打开 `http://虚拟机内网地址:18760/`。开放该端口给公司内网，搜索节点、导入账本及原文卷只供内部服务使用。Linux 重启后需保持上述内核设置，按运维习惯写入 sysctl 配置。服务启用自动重启。

Compose 部署一个单节点 OpenSearch 2.19.3、同版 Dashboards、官方 MCP 0.9.0、上传应用和内网代理。首次构建和拉取镜像需要联网。单机部署的停机会同时影响上传和查询。

## 上传和排查

1. 进入「上传日志」，选项目，选择一个或多个 .log、.zip、.tar、.tar.gz 或 .tgz。现场总包可以直接上传。点击「上传并预览」后会逐层展开内包，例如清单中的 `提取车间/进程.tar.gz/logs/run.log`。损坏或没有日志的内包会单列原因，同批其他有效文件仍可确认。
2. 选择车间。可给所有文件设置标签，也可填写包内目录批量应用，再逐个调整。对于无法从名称识别实例的文件，要跨批次识别同一来源，可填写现场一直沿用的来源标识。
3. 点击「确认导入」。批次地址可分享，队列在虚拟机后台运行。文件状态显示新增、追加、重复或失败。损坏的归档应重新上传；暂时无法完成索引的文件可以单独重试。
4. 点击「查看本批日志」，搜索批次号或 SQL 片段。每行填写一个候选词时取任一命中。打开命中旁的文件和行号查看原文，长记录可以继续读取。「日志探索」打开 Dashboards 的 Discover 页面，供同事进一步筛选或保存查询，安装时会创建 `field-logs` 数据视图。
5. 单车间的文件归属由上传选择决定。正文时间用于排查故障，首次成功导入日用于计算到期日。轮转后的同名分卷有独立引用。已经确认的前缀追加按字节范围分别到期。完整重复交付只增加批次关联；内容局部相似时保留独立版本供人工核对。

默认最多展开 5 层压缩包，最外层算第 1 层，可在 `.env` 调整 `MAX_ARCHIVE_DEPTH`。包内单文件最大 256 MiB。每批上传和累计展开量分别限 2 GiB，各层共享 2,000 个归档条目的额度，内包本身及其内容都计入展开量。应用配置项见 `app/settings.py`。调整上传上限时同步调整内网代理的 `client_max_body_size`。持久卷 `app-data` 保存 SQLite 和证据字节，`search-data` 保存 OpenSearch 数据及 Dashboards 配置。

Dashboards 默认使用简体中文。Compose 挂载 `config/dashboards-i18n`，由 Dashboards 同时加载镜像自带的中文词库和本项目补充的日志探索译文。索引字段名保持查询时使用的拼写，例如 `event_time`、`shop`。

## Agent 接入

支持 Streamable HTTP 的客户端可连接同一个入口下的两个地址。

| 地址 | 工具 |
| --- | --- |
| `/mcp` | `list_projects`、`search_logs`、`read_log`、`search_code`、`read_code` |
| `/opensearch/mcp` | 官方 MCP。通过只读代理使用 `SearchIndexTool`、`IndexMappingTool` 查询 `field-logs`。可用工具以客户端实际列表为准。 |

以 Codex 客户端为例，将下面的主机地址替换为内网地址。

```sh
codex mcp add field-evidence --url http://127.0.0.1:18760/mcp
codex mcp add field-opensearch --url http://127.0.0.1:18760/opensearch/mcp
```

- `search_logs` 可传 `{"terms":["GetLastErr","Duplicate"],"filters":{"project":"三九现场","shop":"提取车间"},"limit":10}`，返回计数、片段和分卷版本。下一页传回 `next` 到 `after`。用 `read_log(version,line,count)` 展开原文，继续读时传回 `next.line`、`next.offset`。
- 用官方搜索时选 `field-logs` 别名，先取计数或限制返回字段，例如 `{"size":5,"track_total_hits":true,"_source":["file","line","preview","evidence"],"query":{"term":{"shop":"提取车间"}}}`。该别名同时应用保留期与导入发布条件。多行记录使用 `message` 搜索。长消息在同一条 OpenSearch 文档内分段索引；每个字面查询词最多 256 字符。
- `search_code` 需要项目、修订号和搜索词。多个代码源时传 `source_name`。从日志查类似 `../../src/DbHandle.cpp` 的路径时设置 `names_only=true`，再用返回的路径与修订调用 `read_code`。正则搜索需显式指定 `regex=true`。

## SVN 配置

在项目的 `sources` 下配置“模块名称 → 仓库中的分支或子目录 URL”。一个项目可配置多个模块，查询时单独指定修订。默认示例项目中的 file URL 用于演示配置格式，需要替换为可访问的仓库。各修订通过 svn export 获取，完整导出后才供查询复用。

服务使用容器内 `/data/svn-auth` 的 Subversion 客户端配置。可由部署人员用测试过的只读 SVN 账号预置认证缓存与受信 CA，也可以通过 Compose 覆盖将企业维护的 SVN 配置目录挂载至此。在上传容器里用 `svn info --config-dir /data/svn-auth --non-interactive -r 修订号 仓库地址` 验证连通和权限。生产凭据仅在虚拟机配置。代码源更新后再次查询所需修订即可。

## 备份、恢复与回退

在没有导入任务运行时暂停此项目，成对备份两份卷。备份目录使用新目录，保存在虚拟机外；另保存部署版本、镜像版本、项目配置和内网地址配置。备份中的源码与 SVN 配置应按现场原文相同的访问范围保管。

```sh
docker compose stop
sh scripts/volume-backup.sh save /path/to/new-backup
docker compose up -d --no-build --wait
```

恢复到空卷可以在另一台机器上用相同部署版本执行。也可以在本机使用新的 Compose 项目名和未占用的端口演练。

```sh
sh scripts/volume-backup.sh restore /path/to/new-backup field-restore
FIELD_PORT=18761 docker compose -p field-restore up -d --no-build --wait
```

恢复后打开备份前保存的批次链接，在恢复地址查询同一条记录并核对分卷版本、行号与正文。回退应用版本时恢复相同时间点的程序、配置与两份卷，检查完历史引用再开放内网入口。

## 验证

```sh
docker compose run --rm --no-deps -v "./tests:/srv/field/tests:ro" -v "./logs:/srv/field/logs:ro" app python -m unittest discover -s tests -v
docker compose run --rm --no-deps -e FIELD_TEST_INDEX=1 -v "./tests:/srv/field/tests:ro" app python -m unittest discover -s tests -p test_live_index.py -v
```

第二条命令需要检索节点在线，自建独立的临时索引和临时账本，覆盖索引提交中断、重试、重复交付、轮转和跨日到期。基准数据为四个真实 run 分卷，共 548,345 行、50,289 条时间戳记录，包含 1,202 个负线程号。独立的目标虚拟机应使用实际并发量和保留周期进行容量验收。

### 2026-12-10 本机验收

本次使用 Docker Desktop Linux 虚拟机，10 vCPU、15.6 GiB 可见内存，OpenSearch 堆 768 MiB。首轮从空项目卷启动。Chrome 上传实际样本后，在批次中按正文日期 2026-12-02 查询，四个分卷各返回 10,956、11,366、18,965 和 9,002 条。通过 Discover 的「查看原文」能打开工作台里的版本和行号。两个独立浏览器会话分别上传轮转样本、回读覆盖前后的原文。SVN 使用本地测试仓库的两个真实修订。

在同一台机器上，为基准批次另指定一个独立来源，导入时三个客户端持续交替查下列字面词，每次最多返回 10 条。可在测试环境重跑 `python scripts/benchmark.py --project 示例项目 --shop 一车间`，运行脚本的 Python 需要安装 httpx。每次执行都会新增一组测试来源。

| 指标 | 本次观测 |
| --- | --- |
| 文件、上传和索引 | 41,433,025 字节；上传预览 0.35 秒，确认到四卷均可查询 17.55 秒 |
| 命中数，与原文件逐条核对 | PITextCache 13,491，QueryWOList 772，CachedBatchRecord 756 |
| 导入期间查询 | 199 次成功响应，P95 为 217.2 毫秒 |
| 单次返回 JSON 正文字节 | 中位数 7,509，最大 9,138 |
| 独立来源首次导入的磁盘增量 | 原文增加 41,433,025 字节，主分片 store 增加 72,122,687 字节 |
| 对原来源原样重传整批 | 4 份均标记重复，13.8 秒完成，仍可按新批次查到 50,289 条。原文增量为 0 字节 |

重复导入会更新每条记录的批次关联。这次重复批次处理后主分片 store 比重传前增加 70,038,234 字节，该观测包含 Lucene 尚待合并的段。上述磁盘数据取自原文区段文件大小之和与 OpenSearch 主分片 store，账本、事务日志和备份另计。公司虚拟机的 90 天容量和高峰延迟仍需在当地磁盘、每日新增量和重传频率下测量。

中断验收在 OpenSearch 确认写入、SQLite 尚未提交时退出导入进程，再用同一队列恢复。两份同时交付的文件最终共一条记录，两个批次均可回读。备份验收将两份卷还原到另一套空卷，复查四卷数量、两个 MCP 入口的命中数和旧分卷第 903 行起的原文摘要，结果与备份前一致。
