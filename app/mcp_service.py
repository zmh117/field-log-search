"""Read-only MCP tools for the shared log and source repositories."""

import os
from functools import wraps
from importlib.metadata import version

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from . import index, labels, ledger, projects, settings as s, source

Filters = dict[str, str | list[str]]

mcp = MCPServer(
    "现场证据",
    version=version("mcp"),
    subscriptions=False,
    instructions=(
        "先用 list_import_batches、list_labels 确认范围，调用 get_log_overview 看时间和错误分布。"
        "get_log_anomalies 合并重复报错，aggregate_logs 分组统计，search_logs 定位，get_log_timeline 串联进程，"
        "get_log_context 查看相邻记录，read_log 按版本回读原文。代码查询要求 SVN 修订号。"
        "检索筛选字段 project/shop/tags/batches/process/instance/file/level/tid/source_path。"
        "MES 精确筛选和聚合支持 wo_code（工单号）、task_id、sub_type、actual_position、tag_id、station、lock_station、"
        "var_id、tag_code、rw_error_code、read_error、error_code、err_code、value_state、event、source_line、error_type、log_template。"
        "筛选值传字符串。只匹配记录内明确出现的字段。任务和控件时间线可带 include_related=true 查看同线程后续事件。"
        "车间用 shop，批次编号用 batches，process 列表取任一。tags 列表要求同一次文件交付全部匹配。"
        "如用官方 SearchIndexTool 组合筛选批次与标签，须在同一个 nested 查询下匹配 deliveries.batch 和 deliveries.tags。"
    ),
)


def read_tool(fn):
    # SDK 2 runs synchronous tools in a worker thread. Only expose expected
    # validation and expiry messages, keeping unexpected failures server-side.
    @wraps(fn)
    def query(**kwargs):
        try:
            return fn(**kwargs)
        except (ValueError, LookupError) as exc:
            if type(exc) not in (ValueError, LookupError):
                raise
            raise ToolError(str(exc)) from exc

    mcp.add_tool(query, annotations=ToolAnnotations(read_only_hint=True))
    return fn


@read_tool
def search_logs(
    terms: list[str],
    filters: Filters | None = None,
    limit: int = 15,
    after: list | None = None,
    since: str | None = None,
    until: str | None = None,
) -> dict:
    """查字面关键词（任一命中），空数组只筛选。shop 传车间名，tags 传字符串或列表，如 ["环境=生产","基地=深圳"]。
    每条结果展示一份匹配交付的 batch_id 和 tags。next 传给 after 翻页。
    """
    return index.search(terms, filters, limit, after, since, until)


@read_tool
def list_import_batches(
    project: str = "",
    shop: str = "",
    tags: list[str] | str | None = None,
    before: str = "",
    limit: int = 10,
) -> dict:
    """按上传时间倒序列批次、整批进度和每批最多三组匹配的标签样例。筛选项须同一文件满足。
    next 传给 before。批次历史包含待确认、失败及原文已过期的批次，实时可查数量用 get_log_overview。
    """
    return ledger.list_batches(project, shop, tags, before, limit)


@read_tool
def get_log_overview(
    filters: Filters | None = None,
    terms: list[str] | None = None,
    since: str | None = None,
    until: str | None = None,
) -> dict:
    """按 search_logs 条件统计可查记录数、正文时间范围、无时间记录、级别和前十进程。
    errors 统计 ERROR、FATAL、CRITICAL。时间范围传带时区的 ISO 8601。不会返回日志正文。
    """
    return index.overview(terms or [], filters, since, until)


@read_tool
def get_log_anomalies(
    filters: Filters | None = None,
    terms: list[str] | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 20,
    rare_first: bool = False,
) -> dict:
    """按打印位置、级别、模板汇总 ERROR/FATAL/CRITICAL，含样例 evidence（版本/行号）、首末时间。
    同分卷同线程原文行相邻才合为一段。runs 是连续段数，max_run 是最长段记录数。rare_first 优先低频。
    最多返回 25 组，最多分析 20000 条。truncated 时缩小时间或来源范围。业务返回码另用 aggregate_logs。
    """
    return index.anomalies(terms or [], filters, since, until, limit, rare_first)


@read_tool
def aggregate_logs(
    group_by: str,
    filters: Filters | None = None,
    terms: list[str] | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 10,
) -> dict:
    """按 search_logs 条件分组，最多 25 组。车间用 shop。支持 project/process/instance/level/tid/file/source_path/batches/tags 或 tag:环境 等标签名。
    也可按 wo_code（工单号）、task_id、actual_position、sub_type、station、source_line 等字段分组。
    error_type 和 log_template 限错误级别。返回码按 rw_error_code、error_code、read_error 分组，value_state 区分 empty/missing/present。
    每组按不同日志记录计数，同一记录可属于多个标签或批次。
    """
    return index.aggregate(group_by, terms or [], filters, since, until, limit)


@read_tool
def get_log_context(version: str, line: int, before: int = 3, after: int = 3) -> dict:
    """用搜索返回的 version 和 line 查看同一分卷版本的相邻完整记录位置及短预览。前后各最多 10 条。
    focus 表示目标记录，truncated 为真时用 read_log 从该条的 line 继续读原文。
    """
    return ledger.context(version, line, before, after)


@read_tool
def get_log_timeline(
    filters: Filters | None = None,
    terms: list[str] | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 20,
    after: list | None = None,
    include_related: bool = False,
) -> dict:
    """按正文时间升序串联进程。与 search_logs 共用筛选，process 可传多个进程，排除没有时间的记录。
    since/until 传带时区的 ISO 8601，next 原样传回 after。相同时间只保证稳定顺序。
    可按 wo_code、task_id、actual_position、station、tag_id 等筛选。include_related 返回精简字段，命令请求附带同分卷同线程 30 秒内的相关事件。
    related 是上下文，不计入直接命中数。遇到下一命令、不同对象或返回即停止。每页至多 10 条命中，每条至多 10 组关联事件。
    """
    return index.search(
        terms or [],
        filters,
        limit,
        after,
        since,
        until,
        timeline=True,
        include_related=include_related,
    )


@read_tool
def read_log(
    version: str, line: int = 1, count: int = 20, offset: int | None = None
) -> dict:
    """按不变的分卷版本和行号读原文。下一页使用返回的 next。"""
    return ledger.read_raw(version, line, count, offset)


@read_tool
def list_projects(include_deleted: bool = False) -> dict:
    """列出项目、固定标识、共享车间和 SVN 代码源。查历史可设 include_deleted=true。"""
    with s.database() as db:
        return projects.catalog(db, include_deleted)


@read_tool
def list_labels(project: str = "", environment: str = "", base: str = "") -> dict:
    """按项目、环境、基地依次缩小候选范围。未指定的上级不限。检索时用 tags 中的 环境=值、基地=值 和 shop。"""
    with s.database() as db:
        return labels.catalog(db, projects.resolve(db, project), environment, base)


@read_tool
def search_code(
    project: str,
    revision: str,
    term: str,
    source_name: str = "",
    directory: str = ".",
    extension: str = "",
    regex: bool = False,
    builds: bool = False,
    names_only: bool = False,
) -> dict:
    """在指定 SVN 修订中搜代码；names_only=true 按文件路径片段查找候选。"""
    return source.search_code(
        project,
        revision,
        term,
        source_name,
        directory,
        extension,
        regex,
        builds,
        names_only,
    )


@read_tool
def read_code(
    project: str,
    revision: str,
    path: str,
    source_name: str = "",
    line: int = 1,
    count: int = 30,
    offset: int = 0,
) -> dict:
    """读取特定 SVN 修订和路径的源码片段。"""
    return source.read_code(project, revision, path, source_name, line, count, offset)


def mcp_transport_security():
    # Nginx forwards the original Host, including the published port.
    hosts = {"localhost", "127.0.0.1", "[::1]", "web", "app", "host.docker.internal"}
    hosts.add(os.getenv("FIELD_BIND", ""))
    hosts.update(h.strip() for h in os.getenv("MCP_ALLOWED_HOSTS", "").split(","))
    allowed = [
        address for host in sorted(hosts) if host for address in (host, host + ":*")
    ]
    return TransportSecuritySettings(
        allowed_hosts=allowed,
        allowed_origins=[
            scheme + host for host in allowed for scheme in ("http://", "https://")
        ],
    )


http_app = mcp.streamable_http_app(
    stateless_http=True,
    json_response=True,
    streamable_http_path="/",
    transport_security=mcp_transport_security(),
)
