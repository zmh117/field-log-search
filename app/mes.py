"""Extract explicit MES fields from a single retained record. Never infer ownership from a thread."""

import json
import re

VERSION = 1
ERRORS = ("ERROR", "FATAL", "CRITICAL")
ALIASES = {
    "task_id": ("taskId", "task_id"),
    "sub_type": ("subType", "sub_type"),
    "actual_position": ("actualPosition", "actual_position"),
    "tag_id": ("tagId", "tag_id"),
    "station": ("station", "workStation", "station_name", "WS"),
    "lock_station": ("lockWS",),
    "var_id": ("var_id", "varId"),
    "wo_code": (
        "woCode",
        "wo_code",
        "C_WO_CODE",
        "C_WO_NUM",
        "workOrderNo",
        "workOrderCode",
        "work_order_no",
        "work_order_code",
        "工单号",
    ),
    "tag_code": ("tag_code", "tagCode"),
    "rw_error_code": ("rw_error_code",),
    "error_code": ("error_code",),
    "err_code": ("err_code",),
    "read_error": ("read_error",),
}
NAMES = {alias.lower(): key for key, names in ALIASES.items() for alias in names}
KEYS = set(ALIASES) | {"value_state", "event", "error_type", "log_template"}
VALUE = re.compile(r"[\w./:@+-]{1,128}")
PAIR = re.compile(
    r"(?<!\w)("
    + "|".join(map(re.escape, NAMES))
    + r""")\s*[:：=]\s*(?:'([^']{1,128})'|"([^"]{1,128})"|([\w./:@+-]{1,128})(?![\w./:@+-]))""",
    re.I,
)
HEADER = re.compile(r"^\[[^]\n]{1,80} tid=-?\d+\] \[[A-Z]+\]\s*")
JSON = json.JSONDecoder()
# Read command envelopes, not lists of candidate tasks, work orders or historical cell values.
CHILDREN = {
    "basic_info",
    "cmdParam",
    "amend_info",
    "customPropObj",
    "cell_show",
    "data",
    "params",
    "param",
    "strFilter",
    "request",
}
EVENTS = (
    ("ExecuteTaskCmd protocol", "命令请求"),
    ("ExecuteCmd returnData", "命令返回"),
    ("CachedTrack::AddTrack succeed", "轨迹写入成功"),
    ("TextTask:_TaskRead:ReadEquipSelect", "设备选择读取"),
    ("[OPC] GetVqt", "设备取值"),
    ("Target key does not exist", "缓存键缺失"),
    ("UAGetVQT ptr is null", "设备返回类型异常"),
    ("[VarMgr] Default value disabled", "默认值禁用"),
)
# Ordered, disjoint categories. Keep the printing location independent of the message.
RULES = (
    ("设备条件不匹配", ("checkequipcondition check not same",)),
    ("变量写入失败", ("updatevarvalafteramend setvalue failed",)),
    ("变量读取未命中", ("getvarvaluehget",)),
    ("任务加锁失败", ("failed to lock task",)),
    ("控件已完成", ("has been finished",)),
    ("工序结束检查", ("控件尚未执行",)),
    ("控件数量异常", ("initexecinfo _tag_count <= 0",)),
    ("身份校验失败", ("authcheck data return failed",)),
    ("电子签名校验失败", ("auth esign failed",)),
    ("设备取值失败", ("failed to _readoutput",)),
    ("唯一键冲突", ("duplicate entry", "duplicate key", "唯一键冲突")),
    ("死锁", ("deadlock", "死锁")),
    ("超时", ("timeout", "timed out", "超时")),
    (
        "连接异常",
        (
            "connection refused",
            "connection reset",
            "connect failed",
            "连接失败",
            "连接断开",
        ),
    ),
)


def fields(text):
    values = {}
    conflicts = set()

    def add(key, value):
        if type(value) not in (int, str):
            return
        value = str(value).strip()
        if not VALUE.fullmatch(value) or value.lower() in {"null", "none", "undefined"}:
            return
        if key in values and values[key] != value:
            conflicts.add(key)
        values[key] = value

    def extract(obj, depth=0):
        if not isinstance(obj, dict) or depth > 5:
            return
        for name, value in obj.items():
            key = NAMES.get(name.lower())
            if key:
                add(key, value)
            elif name in CHILDREN:
                extract(value, depth + 1)
        if "read_error" in obj:
            state = (
                "missing"
                if "value" not in obj
                else "empty"
                if obj["value"] in (None, "")
                else "present"
            )
            add("value_state", state)
        tags = obj.get("tags")
        if (
            obj.get("subType") == "get_vqt"
            and isinstance(tags, list)
            and len(tags) == 1
            and isinstance(tags[0], dict)
        ):
            add("tag_code", tags[0].get("name"))

    start = text.find("{")
    if start >= 0 and not text[:start].rstrip().endswith("["):
        try:
            obj, _ = JSON.raw_decode(text, start)
        except (ValueError, RecursionError):
            pass
        else:
            extract(obj)
    # Exclude JSON strings from key/value matching, e.g. arbitrary text in remarks.
    prefix = text if start < 0 else text[:start]
    for m in PAIR.finditer(prefix):
        name = m[1].lower()
        key = NAMES[name]
        value = m[2] or m[3] or m[4]
        if key == "wo_code" and (
            name.startswith("c_wo_")
            and m[4]
            and not (
                value.isdigit() or value.upper().startswith("WO") and "." not in value
            )
        ):
            continue  # SQL column joins, not literal order numbers
        add(key, value)
    return {key: v for key, v in values.items() if key not in conflicts}


def template(text):
    # Avoid indexing arbitrary request data, SQL arguments and identities as templates.
    msg = re.split(
        r" - \.\.|[\n{]|(?i:\b(?:select|update|insert|delete|password|token|session|user\w*)\b)",
        text[:200],
        maxsplit=1,
    )[0]
    msg = re.sub(r"""(["']).*?\1|0x[0-9a-fA-F]+|[\d]+(?:[.-]\d+)*""", "?", msg)
    msg = re.sub(r"=\s*\S+", "=?", msg)
    return " ".join(msg.split())[:100] or "未分类"


def analyze(text, level):
    body = HEADER.sub("", text)
    out = fields(body)
    out["mes_version"] = VERSION
    if level in ERRORS:
        lower = body.lower()
        kind = next(
            (label for label, words in RULES if any(word in lower for word in words)),
            "未分类",
        )
        out["error_type"] = kind
        out["log_template"] = template(body) if kind == "未分类" else kind
        out["event"] = kind
    else:
        for prefix, event in EVENTS:
            if body.startswith(prefix):
                out["event"] = event
                break
    return out
