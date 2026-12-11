const $ = (id) => document.getElementById(id);
const esc = (v) =>
  String(v ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
let catalog = {},
  current = "",
  timer,
  rawCursor = null,
  rawVersion = "",
  searchAfter = null,
  lastQuery,
  renderId = 0;
const labels = {
  upload: "上传日志",
  history: "导入记录",
  search: "查询日志",
  detail: "导入批次",
  raw: "原文证据",
};
const statuses = {
  done: "完成",
  queued: "正在导入",
  publishing: "正在发布索引",
  preview: "待确认",
  failed: "失败",
  rejected: "无法解包",
};
const filterNames = {
  project: "项目",
  shop: "车间",
  process: "进程",
  instance: "实例",
  tags: "标签",
  batches: "上传批次",
};
const opts = (values) =>
  values.map((v) => "<option>" + esc(v) + "</option>").join("");
function notice(msg = "") {
  $("notice").textContent = msg;
  $("notice").hidden = !msg;
}
async function api(path, options = {}) {
  const res = await fetch(path, options);
  if (!res.ok) {
    let d;
    try {
      d = await res.json();
    } catch {}
    throw Error(
      d?.detail && typeof d.detail === "string"
        ? d.detail
        : "请求失败 " + res.status,
    );
  }
  return res.json();
}
function post(path, body) {
  return api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}
function guard(fn) {
  return async (...args) => {
    try {
      await fn(...args);
    } catch (e) {
      notice(e.message);
    }
  };
}
function navigate(page, params = {}) {
  const url = new URL("/", location.origin);
  url.searchParams.set("page", page);
  for (const [k, v] of Object.entries(params)) url.searchParams.set(k, v);
  history.pushState({}, "", url);
  route();
}
function renderList(rows) {
  return rows.length
    ? '<div class="list">' +
        rows
          .map(
            (r) =>
              '<div class="entry"><div><b>' +
              esc(r.project) +
              '</b>　<span class="muted">' +
              new Date(r.created * 1000).toLocaleString() +
              '</span><div class="small mono">' +
              esc(r.id) +
              '</div></div><div><span class="tag">' +
              r.done +
              " / " +
              r.files +
              ' 完成</span> <button data-batch="' +
              esc(r.id) +
              '">查看</button></div></div>',
          )
          .join("") +
        "</div>"
    : '<div class="list empty">还没有上传记录</div>';
}
async function route() {
  const token = ++renderId;
  clearTimeout(timer);
  notice();
  const p = new URLSearchParams(location.search);
  let page = p.has("ref") ? "raw" : p.get("page") || "upload";
  if (!labels[page]) page = "upload";
  document
    .querySelectorAll("main section")
    .forEach((el) => (el.hidden = el.id !== page));
  document
    .querySelectorAll("nav button")
    .forEach((b) => b.classList.toggle("active", b.dataset.page === page));
  $("title").textContent = $("crumb").textContent = labels[page];
  current = p.get("batch") || "";
  try {
    if (page === "upload" || page === "history") {
      const rows = await api("/api/batches");
      if (token === renderId)
        $(page === "upload" ? "recent" : "history-list").innerHTML = renderList(
          page === "upload" ? rows.slice(0, 4) : rows,
        );
    }
    if (page === "detail") await detail(token);
    if (page === "search") {
      for (const k in filterNames) $("f-" + k).value = p.get(k) || "";
      $("query").value = p.get("q") || "";
      await runSearch(false);
    }
    if (page === "raw") {
      const [v, l] = (p.get("ref") || "").split("/");
      rawVersion = v;
      await showRaw(Number(l) || 1, null, false);
    }
  } catch (e) {
    notice(e.message);
  }
}
function batchSearch() {
  navigate("search", { batches: current });
}
function tags(value) {
  return value
    .split(/[,，]/)
    .map((x) => x.trim())
    .filter(Boolean);
}
async function detail(token) {
  let b;
  try {
    b = await api("/api/batches/" + current);
  } catch (e) {
    if (token === renderId) {
      notice(e.message);
      timer = setTimeout(
        guard(() => detail(token)),
        3000,
      );
    }
    return;
  }
  if (token !== renderId) return;
  notice();
  const shops = catalog[b.project].workshops,
    pending = b.files.filter((f) => f.status === "preview");
  const file = (f) =>
    '<div class="file"><div class="path"><b>' +
    esc(f.path) +
    '</b> <span class="tag">' +
    esc(f.kind || statuses[f.status]) +
    '</span></div><small class="muted">' +
    (f.size / 1024).toFixed(1) +
    " KB　" +
    esc(f.shop) +
    "　" +
    esc(f.tags.join(" · ")) +
    "</small>" +
    (f.error || f.note
      ? '<p class="hint">' + esc(f.error || f.note) + "</p>"
      : "") +
    (f.status === "failed"
      ? '<button data-retry="' + esc(f.id) + '">重试此文件</button>'
      : "") +
    (f.status === "preview"
      ? '<div class="grid" data-file="' +
        esc(f.id) +
        '" data-path="' +
        esc(f.path) +
        '"><label>车间<select class="shop">' +
        opts(shops) +
        '</select></label><label>文件标签<input class="tags" placeholder="逗号分隔"></label><label>来源标识（可选）<input class="source" placeholder="未知命名文件跨批复用"></label></div>'
      : "") +
    "</div>";
  $("batch").innerHTML =
    '<div class="card"><div class="row"><h2>' +
    esc(b.project) +
    '</h2><button id="batch-search">查看本批日志 →</button></div><p class="mono small">' +
    esc(b.id) +
    '</p><p class="muted">' +
    Object.entries(b.summary)
      .map(([k, v]) => esc(statuses[k] || k) + " " + v)
      .join("　") +
    "</p>" +
    (pending.length
      ? '<div class="grid"><label>目录范围<input id="dir" placeholder="留空应用到整批"></label><label>批量车间<select id="bulk-shop">' +
        opts(shops) +
        '</select></label><label>批量标签<input id="bulk-tags" placeholder="逗号分隔"></label></div><button id="bulk-set">应用到文件</button>'
      : "") +
    b.files.map(file).join("") +
    (pending.length
      ? '<button class="primary" id="confirm">确认导入</button>'
      : "") +
    (b.files.some((f) => f.status === "failed")
      ? '<button id="retry">重试失败项</button>'
      : "") +
    "</div>";
  $("batch-search").onclick = batchSearch;
  $("batch")
    .querySelectorAll("[data-retry]")
    .forEach((button) => {
      button.onclick = guard(async () => {
        await post(
          "/api/batches/" +
            current +
            "/retry?file_id=" +
            encodeURIComponent(button.dataset.retry),
          {},
        );
        await detail(token);
      });
    });
  if (pending.length) {
    $("bulk-set").onclick = () => {
      const dir = $("dir").value.trim().replace(/\/$/, "");
      document.querySelectorAll("[data-file]").forEach((el) => {
        if (!dir || el.dataset.path.startsWith(dir + "/")) {
          el.querySelector(".shop").value = $("bulk-shop").value;
          el.querySelector(".tags").value = $("bulk-tags").value;
        }
      });
    };
    $("confirm").onclick = guard(async () => {
      const rows = Array.from(
        document.querySelectorAll("[data-file]"),
        (el) => ({
          id: el.dataset.file,
          shop: el.querySelector(".shop").value,
          tags: tags(el.querySelector(".tags").value),
          source_hint: el.querySelector(".source").value,
        }),
      );
      await post("/api/batches/" + current + "/confirm", rows);
      await detail(token);
    });
  }
  if ($("retry"))
    $("retry").onclick = guard(async () => {
      await post("/api/batches/" + current + "/retry", {});
      await detail(token);
    });
  if (b.files.some((f) => ["queued", "publishing"].includes(f.status)))
    timer = setTimeout(
      guard(() => detail(token)),
      1200,
    );
}
async function runSearch(more) {
  if (!more) {
    searchAfter = null;
    lastQuery = {
      terms: $("query").value.split(/\r?\n/).filter(Boolean),
      since: $("from-time").value
        ? new Date($("from-time").value).toISOString()
        : null,
      until: $("to-time").value
        ? new Date($("to-time").value).toISOString()
        : null,
      filters: {},
    };
    for (const k in filterNames)
      if ($("f-" + k).value) lastQuery.filters[k] = $("f-" + k).value;
    $("results").textContent = "正在查询…";
    $("discover").href =
      "/discover?batch_id=" +
      encodeURIComponent(lastQuery.filters.batches || "");
  }
  const r = await post("/api/search", {
    ...lastQuery,
    after: more ? searchAfter : null,
  });
  searchAfter = r.next;
  if (!more)
    $("results").innerHTML =
      '<h2>查询结果 <span class="muted">' +
      r.total +
      ' 条</span></h2><div class="card" id="hits"></div>';
  $("hits").insertAdjacentHTML(
    "beforeend",
    r.hits
      .map(
        (h) =>
          '<article class="hit"><div class="row"><b>' +
          esc(h.process) +
          "　" +
          esc(h.shop) +
          '</b><span class="muted">' +
          esc(h.event_time || "时间未知") +
          "</span></div><pre>" +
          esc(h.preview) +
          '</pre><a href="/?ref=' +
          encodeURIComponent(h.evidence) +
          '">' +
          esc(h.file) +
          " · 第 " +
          h.line +
          " 行 ↗</a></article>",
      )
      .join("") || "<p>当前条件没有匹配记录</p>",
  );
  if ($("more")) $("more").remove();
  if (searchAfter) {
    $("results").insertAdjacentHTML(
      "beforeend",
      '<button id="more">下一页</button>',
    );
    $("more").onclick = guard(() => runSearch(true));
  }
}
async function showRaw(line, offset, append) {
  const r = await api(
    "/api/raw/" +
      encodeURIComponent(rawVersion) +
      "?line=" +
      line +
      (offset === null ? "" : "&offset=" + offset),
  );
  $("raw-ref").textContent = rawVersion + " · 第 " + line + " 行";
  $("raw-body").textContent =
    (append ? $("raw-body").textContent : "") + r.text;
  rawCursor = r.next;
  $("next-raw").hidden = !rawCursor;
}
$("next-raw").onclick = guard(() =>
  showRaw(rawCursor.line, rawCursor.offset, true),
);
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-page],[data-batch]");
  if (b?.dataset.page) navigate(b.dataset.page);
  if (b?.dataset.batch) navigate("detail", { batch: b.dataset.batch });
});
$("files").onchange = () => {
  $("selection").textContent =
    Array.from($("files").files, (f) => f.name).join("、") || "尚未选择文件";
};
$("upload-form").onsubmit = guard(async (e) => {
  e.preventDefault();
  const fd = new FormData();
  fd.set("project", $("project").value);
  for (const f of $("files").files) fd.append("files", f);
  $("preview-btn").disabled = true;
  try {
    const b = await api("/api/batches", { method: "POST", body: fd });
    $("files").value = "";
    $("files").onchange();
    navigate("detail", { batch: b.id });
  } finally {
    $("preview-btn").disabled = false;
  }
});
$("search-form").onsubmit = guard(async (e) => {
  e.preventDefault();
  await runSearch(false);
});
window.onpopstate = route;
guard(async () => {
  catalog = await api("/api/projects");
  $("project").innerHTML = opts(Object.keys(catalog));
  $("filters").innerHTML = Object.entries(filterNames)
    .map(([k, v]) => "<label>" + v + '<input id="f-' + k + '"></label>')
    .join("");
  await route();
  try {
    await api("/api/health");
    $("health").textContent = "● 检索服务在线";
  } catch {
    $("health").textContent = "检索服务连接中";
  }
})();
