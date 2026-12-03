/* Tallymark 控制台：无框架、无构建，直接消费 JSON API。 */
(() => {
  "use strict";

  const state = { token: null, accounts: [], meters: [], books: [], period: null };
  const $ = (id) => document.getElementById(id);
  const MICRO = 1e6;

  function money(micro, currency) {
    const value = Number(micro || 0) / MICRO;
    const text = value.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 4 });
    return `${text} ${currency || "CNY"}`;
  }

  function num(value) {
    return Number(value || 0).toLocaleString("zh-CN");
  }

  function toast(message, isError) {
    const node = $("toast");
    node.textContent = message;
    node.className = "toast show" + (isError ? " err" : "");
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => (node.className = "toast"), 3200);
  }

  async function api(path, options = {}) {
    if (!state.token) throw new Error("请先输入访问令牌");
    const response = await fetch(path, {
      ...options,
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${state.token}`,
        ...(options.headers || {}),
      },
    });
    const text = await response.text();
    let body = null;
    try { body = text ? JSON.parse(text) : null; } catch (err) { body = { message: text }; }
    if (!response.ok) {
      const message = (body && (body.message || body.error)) || `HTTP ${response.status}`;
      const error = new Error(message);
      error.status = response.status;
      error.body = body;
      throw error;
    }
    return body;
  }

  function table(node, headers, rows, numericColumns = []) {
    node.textContent = "";
    const thead = document.createElement("thead");
    const headRow = document.createElement("tr");
    headers.forEach((label, index) => {
      const th = document.createElement("th");
      th.textContent = label;
      if (numericColumns.includes(index)) th.className = "num";
      headRow.appendChild(th);
    });
    thead.appendChild(headRow);
    node.appendChild(thead);
    const tbody = document.createElement("tbody");
    if (!rows.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = headers.length;
      td.className = "hint";
      td.textContent = "暂无数据";
      tr.appendChild(td);
      tbody.appendChild(tr);
    }
    rows.forEach((cells) => {
      const tr = document.createElement("tr");
      cells.forEach((cell, index) => {
        const td = document.createElement("td");
        if (numericColumns.includes(index)) td.className = "num";
        if (cell instanceof Node) td.appendChild(cell);
        else td.textContent = cell === null || cell === undefined ? "-" : String(cell);
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
    node.appendChild(tbody);
  }

  function pill(text, kind) {
    const span = document.createElement("span");
    span.className = "pill " + (kind || "");
    span.textContent = text;
    return span;
  }

  function ts(iso) {
    if (!iso) return "-";
    return iso.replace("T", " ").replace("Z", "");
  }

  function setConnected(ok) {
    const node = $("conn");
    node.textContent = ok ? "已连接" : "未连接";
    node.className = "pill " + (ok ? "ok" : "muted");
  }

  /* ---------------- 概览 ---------------- */

  async function loadOverview() {
    const data = await api("/api/v1/overview");
    state.period = data.latest_period;
    const kpis = [
      ["账户", num(data.accounts), `活跃 ${num(data.active_accounts)}`],
      ["事件总量", num(data.events), `迟到 ${num(data.events_late)}`],
      ["窗口", num(data.windows_open + data.windows_closed + data.windows_frozen), `开放 ${num(data.windows_open)} · 冻结 ${num(data.windows_frozen)}`],
      ["本期账单", num(data.invoices), money(data.billed_micro)],
      ["配额越限", num(data.breaches), "累计告警"],
      ["任务", num(data.jobs_pending), `死信 ${num(data.jobs_dead)}`],
    ];
    const box = $("kpis");
    box.textContent = "";
    kpis.forEach(([label, value, sub]) => {
      const card = document.createElement("div");
      card.className = "kpi";
      const l = document.createElement("div"); l.className = "label"; l.textContent = label;
      const v = document.createElement("div"); v.className = "value"; v.textContent = value;
      const s = document.createElement("div"); s.className = "sub"; s.textContent = sub;
      card.append(l, v, s);
      box.appendChild(card);
    });

    const revenue = $("revenue");
    revenue.textContent = "";
    const top = Math.max(1, ...data.revenue_by_meter.map((r) => r.amount_micro));
    if (!data.revenue_by_meter.length) {
      revenue.innerHTML = '<p class="hint">本期还没有已发出的账单</p>';
    }
    data.revenue_by_meter.forEach((row) => {
      const wrap = document.createElement("div");
      wrap.className = "bar-row";
      const name = document.createElement("div"); name.className = "name"; name.textContent = row.meter;
      const track = document.createElement("div"); track.className = "bar-track";
      const fill = document.createElement("div");
      fill.className = "bar-fill";
      fill.style.width = Math.max(2, (row.amount_micro / top) * 100) + "%";
      track.appendChild(fill);
      const amount = document.createElement("div");
      amount.className = "num";
      amount.textContent = money(row.amount_micro);
      wrap.append(name, track, amount);
      revenue.appendChild(wrap);
    });

    const facts = $("facts");
    facts.textContent = "";
    const pairs = [
      ["审计链", data.audit.ok ? `完整（${num(data.audit.entries)} 条）` : `断裂于 #${data.audit.broken_at}`],
      ["价格手册", num(data.price_books) + " 个版本"],
      ["任务队列", `待执行 ${num(data.jobs_pending)} · 运行中 ${num(data.jobs_running)}`],
      ["死信", num(data.jobs_dead)],
      ["服务端时间", ts(data.server_time)],
    ];
    pairs.forEach(([key, value]) => {
      const dt = document.createElement("dt"); dt.textContent = key;
      const dd = document.createElement("dd"); dd.textContent = value;
      facts.append(dt, dd);
    });

    $("latest-run").textContent = data.latest_run
      ? JSON.stringify(data.latest_run, null, 2)
      : "暂无结算记录";
  }

  /* ---------------- 计量 ---------------- */

  function fillSelect(node, items, valueKey, labelKey, preferred) {
    node.textContent = "";
    items.forEach((item) => {
      const option = document.createElement("option");
      option.value = item[valueKey];
      option.textContent = item[labelKey];
      node.appendChild(option);
    });
    if (preferred) node.value = preferred;
  }

  async function loadCatalog() {
    const [accounts, meters, books] = await Promise.all([
      api("/api/v1/accounts"),
      api("/api/v1/meters"),
      api("/api/v1/pricebooks"),
    ]);
    state.accounts = accounts.items;
    state.meters = meters.items;
    state.books = books.items;
    ["ev-account", "usage-account"].forEach((id) =>
      fillSelect($(id), state.accounts, "id", "name")
    );
    ["ev-meter", "usage-meter", "quote-meter"].forEach((id) =>
      fillSelect($(id), state.meters, "name", "name")
    );
    const versions = state.books.map((b) => ({ version: b.version, label: `${b.version}（${b.status}）` }));
    fillSelect($("quote-version"), versions, "version", "label");
    const active = state.books.find((b) => b.status === "active");
    if (active) $("quote-version").value = active.version;
  }

  async function loadEvents() {
    const data = await api("/api/v1/events/recent?limit=12");
    const rows = data.items.map((item) => [
      ts(item.occurred_at),
      item.account_id,
      item.meter,
      num(item.quantity),
      ts(item.window_start),
      item.late ? pill(item.late_reason || "迟到", "warn") : pill("正常", "ok"),
    ]);
    table($("events-table"), ["发生时间", "账户", "计量项", "数量", "计费窗口", "状态"], rows, [3]);
  }

  async function submitEvent(formEvent) {
    formEvent.preventDefault();
    try {
      const payload = {
        event_id: $("ev-id").value.trim(),
        account_id: $("ev-account").value,
        meter: $("ev-meter").value,
        quantity: Number($("ev-qty").value),
        occurred_at: $("ev-at").value.trim(),
      };
      const result = await api("/api/v1/events", { method: "POST", body: JSON.stringify(payload) });
      toast(result.duplicate ? "事件已存在，幂等吸收" : "事件已写入");
      $("ev-id").value = "evt-" + Math.random().toString(36).slice(2, 12);
      await Promise.all([loadEvents(), loadOverview()]);
    } catch (error) {
      toast(error.message, true);
    }
  }

  /* ---------------- 用量 ---------------- */

  async function loadUsage() {
    const account = $("usage-account").value;
    const meter = $("usage-meter").value;
    const start = $("usage-start").value.trim();
    if (!account || !meter) return;
    try {
      const query = new URLSearchParams({ account, meter });
      if (start) query.set("start", start);
      const data = await api("/api/v1/usage/series?" + query.toString());
      const box = $("usage-bars");
      box.textContent = "";
      const top = Math.max(1, ...data.items.map((r) => r.quantity));
      if (!data.items.length) {
        box.innerHTML = '<p class="hint">该区间没有用量</p>';
      }
      data.items.forEach((row) => {
        const wrap = document.createElement("div");
        wrap.className = "bar-row";
        const name = document.createElement("div");
        name.className = "name";
        name.textContent = ts(row.window_start).slice(5, 16);
        const track = document.createElement("div");
        track.className = "bar-track";
        const fill = document.createElement("div");
        fill.className = "bar-fill";
        fill.style.width = Math.max(2, (row.quantity / top) * 100) + "%";
        fill.style.opacity = row.state === "open" ? "0.55" : "1";
        track.appendChild(fill);
        const value = document.createElement("div");
        value.className = "num";
        value.textContent = `${num(row.quantity)} · ${row.state}`;
        wrap.append(name, track, value);
        box.appendChild(wrap);
      });

      const quota = await api("/api/v1/quota?account=" + encodeURIComponent(account));
      const rows = quota.items.map((item) => [
        item.meter,
        item.period === "day" ? "日" : "月",
        `${num(item.used_qty)} / ${num(item.limit_qty)}`,
        (item.utilization * 100).toFixed(1) + "%",
        item.enforcement === "hard" ? "硬限" : "软限",
        item.breached ? pill("已越限", "danger") : pill("正常", "ok"),
      ]);
      table($("quota-table"), ["计量项", "周期", "已用 / 上限", "水位", "执行", "状态"], rows, [2, 3]);
    } catch (error) {
      toast(error.message, true);
    }
  }

  /* ---------------- 计费 ---------------- */

  async function loadBilling() {
    await loadCatalog();
    const box = $("books");
    box.textContent = "";
    state.books.forEach((book) => {
      const card = document.createElement("div");
      card.className = "book";
      const header = document.createElement("header");
      const title = document.createElement("h3");
      title.textContent = book.version;
      header.append(title, pill(book.status, book.status === "active" ? "ok" : "muted"));
      const meta = document.createElement("div");
      meta.className = "meta";
      meta.textContent = `生效 ${ts(book.effective_from)} · ${book.rule_count} 条规则 · ${book.currency}`;
      card.append(header, meta);
      box.appendChild(card);
    });
    if (!state.books.length) box.innerHTML = '<p class="hint">还没有价格手册</p>';

    const invoices = await api("/api/v1/invoices?limit=20");
    const rows = invoices.items.map((item) => {
      const link = document.createElement("button");
      link.className = "btn";
      link.textContent = "查看";
      link.addEventListener("click", () => showInvoice(item.id));
      return [
        item.id,
        item.period,
        item.price_book_version,
        money(item.total_micro, item.currency),
        item.status === "issued" ? pill("已发出", "ok") : pill("已作废", "danger"),
        link,
      ];
    });
    table($("invoices-table"), ["账单号", "账期", "价目表", "金额", "状态", ""], rows, [3]);
  }

  async function showInvoice(id) {
    try {
      const detail = await api("/api/v1/invoices/" + encodeURIComponent(id));
      const lines = detail.lines.map((line) => ({
        meter: line.meter,
        quantity: line.quantity,
        billable: line.billable_qty,
        amount: line.amount,
        model: line.pricing_snapshot.model,
        tiers: line.pricing_snapshot.tiers,
      }));
      $("invoice-detail").textContent = JSON.stringify(
        { invoice: detail.id, period: detail.period, total: detail.total, lines },
        null,
        2
      );
    } catch (error) {
      toast(error.message, true);
    }
  }

  async function runQuote() {
    try {
      const version = $("quote-version").value;
      const body = { meter: $("quote-meter").value, quantity: Number($("quote-qty").value) };
      const result = await api(`/api/v1/pricebooks/${encodeURIComponent(version)}/quote`, {
        method: "POST",
        body: JSON.stringify(body),
      });
      $("quote-result").textContent = JSON.stringify(
        {
          计量项: result.meter,
          版本: result.price_book_version,
          模型: result.model,
          免费额度: result.included_qty,
          计费数量: result.billable_qty,
          金额: money(result.amount_micro) + `（${result.amount_micro} micro）`,
          阶梯: result.tiers,
          触发最低消费: result.min_commit_applied,
        },
        null,
        2
      );
    } catch (error) {
      toast(error.message, true);
    }
  }

  async function runSettle() {
    const period = $("settle-period").value.trim();
    try {
      const result = await api("/api/v1/settlements", {
        method: "POST",
        body: JSON.stringify({ period }),
      });
      $("settle-msg").textContent =
        `账期 ${period} 完成：新开 ${result.stats.invoices_created} 张，复用 ${result.stats.invoices_reused} 张，合计 ${money(result.stats.total_micro)}`;
      toast("结算完成");
      await Promise.all([loadBilling(), loadOverview()]);
    } catch (error) {
      $("settle-msg").textContent = `结算未完成：${error.message}`;
      toast(error.message, true);
    }
  }

  async function closeWindows() {
    try {
      const result = await api("/api/v1/jobs/close-windows", { method: "POST" });
      toast(result.deduplicated ? "已有同类任务在队列中" : "关闭任务已入队");
    } catch (error) {
      toast(error.message, true);
    }
  }

  /* ---------------- 对账 ---------------- */

  async function runReconcile() {
    const period = $("rec-period").value.trim();
    try {
      const data = await api("/api/v1/reconcile?period=" + encodeURIComponent(period));
      const verdict = $("rec-verdict");
      verdict.textContent = data.ok ? "一致" : "存在差异";
      verdict.className = "pill " + (data.ok ? "ok" : "danger");

      const checks = $("rec-checks");
      checks.textContent = "";
      data.checks.forEach((check) => {
        const row = document.createElement("div");
        row.className = "check" + (check.ok ? "" : " bad");
        const dot = document.createElement("span"); dot.className = "dot";
        const title = document.createElement("span"); title.className = "title"; title.textContent = check.name;
        const detail = document.createElement("span"); detail.className = "detail";
        const violations = Array.isArray(check.violations) ? check.violations.length : 0;
        detail.textContent = check.ok ? "通过" : `违规 ${violations} 项`;
        row.append(dot, title, detail);
        checks.appendChild(row);
      });

      const rows = data.rows.map((row) => [
        row.account_id,
        row.meter,
        num(row.events_qty),
        num(row.windows_qty),
        row.invoiced_qty === null ? "-" : num(row.invoiced_qty),
        row.delta === 0 ? "0" : String(row.delta),
        row.status === "ok" ? pill("一致", "ok") : row.status === "unbilled" ? pill("未开票", "warn") : pill("差异", "danger"),
      ]);
      table($("rec-table"), ["账户", "计量项", "事件量", "窗口量", "账单量", "偏差", "结论"], rows, [2, 3, 4, 5]);
      $("rec-late").textContent = data.cross_period_late_events.length
        ? "跨期补记事件：\n" + JSON.stringify(data.cross_period_late_events, null, 2)
        : "没有跨期补记事件";
    } catch (error) {
      toast(error.message, true);
    }
  }

  /* ---------------- 运维 ---------------- */

  async function loadOps() {
    try {
      const jobsData = await api("/api/v1/jobs?limit=15");
      const rows = jobsData.items.map((job) => {
        const cells = [
          job.id,
          job.kind,
          JSON.stringify(job.payload),
          job.status,
          job.attempts,
          job.last_error || "-",
        ];
        if (job.status === "dead") {
          const button = document.createElement("button");
          button.className = "btn";
          button.textContent = "重放";
          button.addEventListener("click", async () => {
            try {
              await api(`/api/v1/jobs/${job.id}/retry`, { method: "POST" });
              toast("已重新入队");
              loadOps();
            } catch (error) { toast(error.message, true); }
          });
          cells.push(button);
        } else {
          cells.push("-");
        }
        return cells;
      });
      table($("jobs-table"), ["#", "类型", "载荷", "状态", "尝试", "最近错误", ""], rows, [0, 4]);

      const auditData = await api("/api/v1/audit?limit=12");
      $("audit-state").textContent = auditData.chain.ok
        ? `哈希链完整，共 ${auditData.chain.entries} 条`
        : `哈希链在 #${auditData.chain.broken_at} 处断裂`;
      const auditRows = auditData.items.map((item) => [
        ts(item.ts),
        item.actor,
        item.action,
        item.subject,
        item.hash.slice(0, 12),
      ]);
      table($("audit-table"), ["时间", "操作者", "动作", "对象", "摘要"], auditRows);
    } catch (error) {
      toast(error.message, true);
    }
  }

  /* ---------------- 引导 ---------------- */

  function isoLocal(date) {
    return date.toISOString().replace(/\.\d{3}Z$/, "Z");
  }

  async function connect(token) {
    state.token = token;
    localStorage.setItem("tallymark_token", token);
    $("token").value = token;
    try {
      await loadCatalog();
      await loadOverview();
      setConnected(true);
      await loadEvents();
      toast("已连接");
    } catch (error) {
      setConnected(false);
      toast(error.message, true);
    }
  }

  function showPanel(name) {
    document.querySelectorAll("#tabs button").forEach((button) => {
      button.classList.toggle("active", button.dataset.panel === name);
    });
    document.querySelectorAll(".panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === "panel-" + name);
    });
    location.hash = "#panel/" + name;
    if (!state.token) return;
    const loaders = {
      overview: loadOverview,
      ingest: loadEvents,
      usage: loadUsage,
      billing: loadBilling,
      reconcile: runReconcile,
      ops: loadOps,
    };
    if (loaders[name]) loaders[name]().catch((error) => toast(error.message, true));
  }

  function init() {
    const params = new URLSearchParams(location.search);
    const stored = params.get("token") || localStorage.getItem("tallymark_token") || "";
    const now = new Date();
    $("ev-at").value = isoLocal(new Date(now.getTime() - 60 * 1000));
    $("ev-id").value = "evt-" + Math.random().toString(36).slice(2, 12);
    $("usage-start").value = isoLocal(new Date(now.getTime() - 2 * 24 * 3600 * 1000));
    const period = params.get("period") || now.toISOString().slice(0, 7);
    $("settle-period").value = period;
    $("rec-period").value = period;

    $("save-token").addEventListener("click", () => {
      const token = $("token").value.trim();
      if (token) connect(token);
    });
    $("event-form").addEventListener("submit", submitEvent);
    $("ev-random").addEventListener("click", () => {
      $("ev-qty").value = 1 + Math.floor(Math.random() * 200);
      $("ev-at").value = isoLocal(new Date());
      $("ev-id").value = "evt-" + Math.random().toString(36).slice(2, 12);
    });
    $("usage-load").addEventListener("click", () => loadUsage().catch((e) => toast(e.message, true)));
    $("quote-run").addEventListener("click", runQuote);
    $("settle-run").addEventListener("click", runSettle);
    $("close-windows").addEventListener("click", closeWindows);
    $("rec-run").addEventListener("click", runReconcile);

    document.querySelectorAll("#tabs button").forEach((button) => {
      button.addEventListener("click", () => showPanel(button.dataset.panel));
    });

    const hash = (location.hash || "").replace("#", "").replace("panel/", "");
    const initial = ["overview", "ingest", "usage", "billing", "reconcile", "ops"].includes(hash)
      ? hash
      : "overview";
    if (stored) {
      connect(stored).then(() => showPanel(initial));
    } else {
      showPanel("overview");
      setConnected(false);
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
