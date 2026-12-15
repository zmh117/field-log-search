# 现场日志工作台

同事用内网浏览器上传日志包，按项目、车间、进程、标签和正文时间查日志。Agent 可以通过 MCP 搜索证据、展开原文，再查指定 SVN 修订的代码。

## 在虚拟机启动

准备 Linux、Docker Engine、Compose v2 或更新版本，以及本地 SSD。可在工作台直接新建项目，也可在 `config/projects.json` 预设项目和 SVN 代码源。首次启用共享标签时，系统从配置的 `workshops` 和历史批次读取车间候选。之后在工作台维护，重启不会恢复已删除的选项。保留期默认 90 个自然日，时区默认 Asia/Shanghai。运行目录包含本仓库全部文件。

```sh
sudo sysctl -w vm.max_map_count=262144
cp -n .env.example .env
sh scripts/build.sh
docker compose up -d --no-build --wait --wait-timeout 300
docker compose ps
```

本机访问 `http://127.0.0.1:18760/`。在公司虚拟机的 `.env` 中将 `FIELD_BIND` 改成虚拟机内网 IPv4 地址，重新运行上述启动命令，同事即可打开 `http://虚拟机内网地址:18760/`。开放该端口给公司内网，搜索节点、导入账本及原文卷只供内部服务使用。Linux 重启后需保持上述内核设置，按运维习惯写入 sysctl 配置。服务启用自动重启。

Compose 部署一个单节点 OpenSearch 2.19.3、同版 Dashboards、官方 MCP 0.9.0、上传应用和内网代理。首次构建和拉取镜像需要联网。单机部署的停机会同时影响上传和查询。

### 设置日志保留天数

在项目根目录的 `.env` 中设置 `RETENTION_DAYS=90`。单位为自然日，填正整数。留空或省略时默认 90 天。例如保留 30 天可改为 `RETENTION_DAYS=30`。修改后运行以下命令让应用重新读取配置，无需重建镜像。

```sh
docker compose up -d --no-deps --no-build --wait app
```

首次成功导入当天算第 1 天，按部署时区在最后一天结束时到期。修改只影响新导入和新追加的内容，已导入部分沿用原到期日，重复上传不会续期。待确认或导入失败的暂存文件也按这个天数清理，从上传时间起计，调短前请先处理需要保留的暂存文件。

## 工作台界面开发

工作台使用 React、TypeScript、Vite、Tailwind CSS 和 shadcn/ui。组件源码在 `frontend/src/components/ui`，主题和响应式布局在 `frontend/src/style.css`。Docker 构建时编译前端，由应用直接提供静态文件。虚拟机只需要 Docker，浏览器不依赖外部 CDN。

在本地开发界面时，先按上面的步骤启动服务。使用 Node.js 22.14 或更高版本，在 `frontend` 目录运行 `npm ci` 和 `npm run dev`，开发服务器会将接口请求转发到本机 18760 端口。运行 `npm run build` 可检查类型并生成 `frontend/dist`。本机直接启动 FastAPI 时需先完成这一步。

## 上传和排查

1. 进入「上传日志」，选项目，选择一个或多个 .log、.zip、.tar、.tar.gz 或 .tgz。现场总包可以直接上传。点击「上传并预览」后会逐层展开内包，例如清单中的 `提取车间/进程.tar.gz/logs/run.log`。损坏或没有日志的内包会单列原因，同批其他有效文件仍可确认。
2. 按「项目 → 环境 → 基地 → 车间」选择或输入。项目和车间必填，环境和基地可留空。上传页填写的值会带入整批预览。混装包可在预览页输入包内目录后点击「应用到文件」。修改上级会清空未重新指定的下级，其他字段保留。展开文件可逐个调整。对于无法从名称识别实例的文件，要跨批次识别同一来源，可填写现场一直沿用的来源标识。
3. 点击「确认导入」。批次地址可分享，队列在虚拟机后台运行。文件状态显示新增、追加、重复或失败。损坏的归档应重新上传；暂时无法完成索引的文件可以单独重试。
4. 点击「查看本批日志」，搜索批次号或 SQL 片段。每行填写一个候选词时取任一命中。打开命中旁的文件和行号查看原文，长记录可以继续读取。「日志探索」打开 Dashboards 的 Discover 页面，供同事进一步筛选或保存查询，安装时会创建 `field-logs` 数据视图。
5. 「导入记录」每页列出 50 批，可继续加载更早的批次。每个批次都保留确认时的车间和文件标签。正文时间用于排查故障，首次成功导入日用于计算到期日。轮转后的同名分卷有独立引用。已经确认的前缀追加按字节范围分别到期。完整重复交付沿用原文引用，每次上传的标签分别保存。需要区分来源时请保持项目、车间和来源标识准确。

### 管理项目

- 在「上传日志」中点「管理项目」。新建或恢复后会选中该项目。所有同事共用项目列表，再次展开项目下拉框即可看到最新选项。
- 编辑名称后，历史批次、工作台查询和项目 MCP 显示新名称。原文、去重、到期日和 SVN 绑定保持不变。
- 删除后，该项目停止接收上传和确认导入。保留期内仍可在「查询日志」中选择它。要继续上传，请展开「管理项目」中的「已删除」并恢复。重启服务会补充配置中的新项目，保留工作台中的改名和删除状态。
- 项目创建时的名称用作固定标识，不能分配给其他项目。改名后在「管理项目」中可查看该标识。配置 `config/projects.json` 的 SVN 代码源、直接查询 OpenSearch 或使用 Dashboards 的 `project` 字段时沿用固定标识。

### 项目联动与共享标签

- 在上传页或批次预览页点「管理标签」，可以增加标签名、预设选项或删除选项。默认有「环境」和「基地」，都可删除。「车间」参与来源识别，必须保留这个字段，候选值可自由增删。
- 在上传页选好项目，再打开「管理标签」。例如给「三九」添加测试环境、生产环境、验证环境。点选测试环境，给它添加枣庄和郴州。点选枣庄，再添加提取车间。每栏标题旁显示所属路径，再次点击已选项可以取消选择。删除一个选项会连同它的下级候选一起移除，其他分支中的同名值不受影响。删除整个标签影响所有项目。
- 也可在上传时直接输入，确认导入后按每个文件的实际组合记住候选。只做预览不会记录新值。团队共享同一分支的选项，其他自定义标签仍由所有项目共享。「文件标签」可用逗号分隔多个自由标记。
- 旧版候选根据配置中的车间和已确认文件恢复归属。无法确定项目的旧预设需在对应项目下重新添加。没有环境或基地的车间保留在相应的空白分支中。查询日志时，留空的上级条件表示不限，支持只按车间筛选。
- 删除只影响今后的候选。历史日志仍可按原车间名筛选。若整个「环境」标签已删除，在查询页的「标签」框输入 `环境=生产` 仍可查到保留期内的记录。重新输入已删除的候选值并确认导入，会将该值再次加入共享列表。
- 标签名最长 32 字，不能含等号。每份文件最多 25 个标签，命名标签和自由标记合计，每个标签含名称和等号最多 80 字。车间单独保存。
- 工作台和项目 MCP 要求批次号、标签同时出现在同一次上传的同一份文件上。同一份日志首次标记「生产、深圳」，再次上传标记「测试、东莞」，查「生产、东莞」不会命中。命中只计一条，展示其中一组匹配标签及对应批次。

默认最多展开 5 层压缩包，最外层算第 1 层，可在 `.env` 调整 `MAX_ARCHIVE_DEPTH`。包内单文件最大 256 MiB。每批上传和累计展开量分别限 2 GiB，各层共享 2,000 个归档条目的额度，内包本身及其内容都计入展开量。应用配置项见 `app/settings.py`。调整上传上限时同步调整内网代理的 `client_max_body_size`。持久卷 `app-data` 保存 SQLite 和证据字节，`search-data` 保存 OpenSearch 数据及 Dashboards 配置。

Dashboards 默认使用简体中文。Compose 挂载 `config/dashboards-i18n`，由 Dashboards 同时加载镜像自带的中文词库和本项目补充的日志探索译文。索引字段名保持查询时使用的拼写，例如 `event_time`、`shop`。

## Agent 接入

支持 Streamable HTTP 的客户端可连接同一个入口下的两个地址。

| 地址 | 工具 |
| --- | --- |
| `/mcp` | 项目 MCP。查询项目和标签、上传批次、日志统计、时间线和证据原文，以及指定 SVN 修订的代码。 |
| `/opensearch/mcp` | 官方 MCP。通过只读代理使用 `SearchIndexTool`、`IndexMappingTool` 查询 `field-logs`。可用工具以客户端实际列表为准。 |

以 Codex 客户端为例，将下面的主机地址替换为内网地址。

```sh
codex mcp add field-evidence --url http://127.0.0.1:18760/mcp
codex mcp add field-opensearch --url http://127.0.0.1:18760/opensearch/mcp
```

### Agent 如何排查

用 `list_projects` 和 `list_labels` 查看当前选项。向 `list_projects` 传入 `{"include_deleted":true}` 可查看已删除的项目。`project` 筛选支持当前名称和固定标识 `project_key`。调用 `list_labels` 时可逐级传入 `project`、`environment`、`base` 来查看该路径下的候选。实际检索日志用 `project`、`tags` 和 `shop`。查历史标签时可以先看批次。下面以观澜001的生产环境为例，批次号和版本号用上一步返回的实际值替换。

| 工具 | 参数示例 | 用途 |
| --- | --- | --- |
| `list_import_batches` | `{"shop":"观澜001","tags":"环境=生产","limit":5}` | 按上传时间倒序返回整批进度、最多三组匹配的文件标签。用 `next` 作为下一页的 `before`。历史批次可能已过期或尚未导入。 |
| `get_log_overview` | `{"filters":{"batches":"批次号"}}` | 查询可见记录总数、正文时间范围、无时间记录数、错误数、级别和前十个进程。 |
| `get_log_anomalies` | `{"filters":{"shop":"观澜001"},"rare_first":true}` | 按打印位置、级别和模板合并重复错误。优先查看低频异常时打开 `rare_first`。 |
| `aggregate_logs` | `{"group_by":"tag:基地","filters":{"shop":"观澜001","tags":"环境=生产"}}` | 按自定义标签分组。车间用 `shop`，进程用 `process`，错误类型用 `error_type`。每组内同一条记录只计一次，跨组可能重叠。 |
| `search_logs` | `{"terms":["GetLastErr","Duplicate"],"filters":{"shop":"观澜001","tags":["环境=生产","基地=深圳"]},"limit":10}` | 任一关键词字面命中，返回匹配的 `batch_id`、标签、版本、行号和片段。空关键词列表可只按字段筛选。 |
| `get_log_timeline` | `{"filters":{"batches":"批次号","process":["run","cfg"]},"since":"2026-12-02T08:00:00+08:00","until":"2026-12-02T08:05:00+08:00"}` | 按正文时间合并多个进程，跳过无时间记录。同一时间的排列只用于稳定翻页。 |
| `get_log_context` | `{"version":"版本号","line":903,"before":2,"after":3}` | 定位行号所属记录，前后各最多 10 条，保留多行记录边界。只读指定版本尚未到期的内容。 |
| `read_log` | `{"version":"版本号","line":903,"count":20}` | 查看原文，预览标注 `truncated` 时可从该记录起始行读起。继续读时传回 `next.line`、`next.offset`。 |

总览、分组、异常、搜索和时间线共用 `filters`、`terms`、`since` 和 `until`。批次用 `batches` 传一个编号，进程列表取任一，标签列表须全部匹配。搜索和时间线用 `next` 作为下一页的 `after`。错误数统计 ERROR、FATAL、CRITICAL。根因需结合上下文与源码核实。

`search_code` 需要项目、修订号和搜索词。多个代码源时传 `source_name`。从日志查类似 `../../src/DbHandle.cpp` 的路径时设置 `names_only=true`，再用返回的路径与修订调用 `read_code`。正则搜索需显式指定 `regex=true`。

### 按工单与任务核对现场操作

工作台的「查询日志」支持按工单号、任务 ID、表单位置和工位精确筛选。工单号来自正文的 `woCode`、`wo_code` 或明确的 SQL 工单条件等，独立于上传标签。字段冲突、列表中的候选工单、表连接中的列名不会自动分配给整条记录。字段缺失时仍可查字面关键词。升级应用首次启动，系统会对保留期内的索引补充字段。完成前健康检查会等待，无需重新上传原文。

1. 先按工单找同时出现的任务。调用 `aggregate_logs`，传 `{"group_by":"task_id","filters":{"project":"示例项目","wo_code":"WO001"}}`。分组的 `total` 是筛选范围内记录数，`with_field` 是含该业务字段的记录数。筛选值用字符串，保留前导零。
2. 然后以同一项目、车间、时间范围内的任务和控件串联操作。例如 `get_log_timeline` 传 `{"filters":{"project":"示例项目","task_id":"42","actual_position":"Sheet6_H17"},"include_related":true}`。同时指定工单号会要求直接命中记录也明确包含该工单号。只在邻近行出现的工单号不会写回当前记录。
3. 精简时间线最多每页 10 个命中。命令请求的 `related` 提供同一分卷、同线程、时间窗内最多 30 秒的后续事件，保留批次和标签范围。遇到响应、下一个命令、冲突对象或数量上限即停止。关联事件单独展示，不计为直接命中，也不证明因果。按 `evidence` 的版本和行号调用 `get_log_context` 或 `read_log` 核对。
4. 查看 `get_log_anomalies` 的 `count`、连续段数 `runs`、最长连续段 `max_run` 和样例 `evidence`。只有同分卷同线程的相邻原文才合为一段。一次最多分析 20,000 条，返回最多 25 组。`scanned < total` 时缩小范围，`truncated` 表示有记录或分组未展示。错误分类依据已知日志模式，未识别的消息保留归一化模板。

其余可筛选或分组字段包括操作 `sub_type`、控件 `tag_id`、工位 `station`、持锁工位 `lock_station`、变量 `var_id`、设备点位 `tag_code`、事件 `event`、打印位置 `source_path` 与 `source_line`、错误类型 `error_type`、错误模板 `log_template`。核对返回值时分别统计 `rw_error_code`、`error_code` 和 `read_error`。日志提示中的 `err_code` 单列，避免把提示和响应合计。可用 `{"group_by":"value_state","filters":{"read_error":"0"}}` 区分空值 `empty`、缺失 `missing` 和有值 `present`。

### 官方 MCP 的组合查询

使用 `SearchIndexTool` 时选 `field-logs` 别名，它应用保留期与导入发布条件。多行记录使用 `message` 搜索，单个字面关键词最多 256 字符。顶层 `tags`、`batches` 汇集历次上传的值，供 Discover 展示和单项筛选。要组合多个标签或批次与标签，请将所有关联条件放入同一个 `nested` 查询。下面的 `query_dsl` 只返回数量。

```json
{
  "size": 0,
  "track_total_hits": true,
  "query": {
    "nested": {
      "path": "deliveries",
      "query": {
        "bool": {
          "filter": [
            {"term": {"deliveries.batch": "批次号"}},
            {"term": {"deliveries.tags": "环境=生产"}},
            {"term": {"deliveries.tags": "基地=深圳"}}
          ]
        }
      }
    }
  }
}
```

## SVN 配置

在项目的 `sources` 下配置“模块名称 → 仓库中的分支或子目录 URL”。一个项目可配置多个模块，查询时单独指定修订。默认示例项目中的 file URL 用于演示配置格式，需要替换为可访问的仓库。各修订通过 svn export 获取，完整导出后才供查询复用。

服务使用容器内 `/data/svn-auth` 的 Subversion 客户端配置。可由部署人员用测试过的只读 SVN 账号预置认证缓存与受信 CA，也可以通过 Compose 覆盖将企业维护的 SVN 配置目录挂载至此。在上传容器里用 `svn info --config-dir /data/svn-auth --non-interactive -r 修订号 仓库地址` 验证连通和权限。生产凭据仅在虚拟机配置。代码源更新后再次查询所需修订即可。

## 备份、恢复与回退

从只有顶层批次和标签的版本升级时，先按下文备份。新版首次启动会根据导入账本逐批补齐索引中的文件标签组合，完成后应用才就绪。这个过程可中断后继续，保留原文引用和到期日。等待时间取决于现有索引大小，必要时增加 Compose 的等待时长。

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

### 对比两版 MCP

在本地测试环境安装 `tiktoken==0.12.0`。使用同一份索引和相同参数，在升级前后分别执行 `scripts/compare_mcp.py before` 与 `scripts/compare_mcp.py after`。测试不写入日志。分词器首次使用会下载公开词表，日志文本在本地计数。示例参数需替换为实际存在的任务、表单位置和工单。

```sh
python scripts/compare_mcp.py after --project 示例项目 --shop 一车间 \
  --task 42 --cell Sheet6_H17 --work-order WO001 \
  --since 2026-12-02T23:22:50+08:00 --until 2026-12-02T23:23:40+08:00
```

脚本重放本项目四分卷样本的固定问题。按项目和车间统计全部 ERROR 打印位置、连续次数和接口返回分布，指定时间窗只作用于后两项业务追踪。先核对两次输出的 `answers`，包括证据引用摘要，再比较 `budget` 和 `total`。旧版通过分页取回记录后在客户端汇总，新版在服务端分组。使用 `o200k_base` 计数工具名、参数和返回文本，不含握手、工具定义、推理、对话历史及最终回复。毫秒数为串行工具调用耗时之和。脚本的旧版解析针对该样本的日志格式，不能据此估算任意查询或实际账单。

### 自动化回归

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
