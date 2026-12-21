/* 科技成果评估平台前端（纯静态，由 FastAPI 直接托管在 /ui/）。
 * 流程：提交表单 → POST /api/v1/agent/runs → 轮询 GET /api/v1/agent/runs/{run_id} → 渲染结果与报告下载链接。
 * 所有动态文本使用 textContent 写入，避免 XSS。 */
(() => {
  const $ = (sel) => document.querySelector(sel);
  const form = $("#eval-form");
  const tokenInput = $("#token");
  const submitBtn = form.querySelector('[data-testid="submit-btn"]');
  const statusBadge = $("#status-badge");
  const resultCard = $("#result-card");
  const formError = $("#form-error");

  const NUMERIC_FIELDS = ["life_years", "staff_count", "items_count", "spec_pages", "implementation_times"];
  const DECIMAL_FIELDS = [
    "rd_expense", "material_cost", "travel_cost", "depreciation", "other_cost", "staff_total",
    "staff_months", "staff_monthly_salary", "contract_price", "agent_fee",
    "co_investment_total", "co_investment_self",
  ];

  function collectInput() {
    const fd = new FormData(form);
    const out = {};
    for (const [k, raw] of fd.entries()) {
      const v = String(raw).trim();
      if (k === "has_review") { out[k] = v === "true"; continue; }
      if (k === "contract_date") { if (v) out[k] = v; continue; }
      if (NUMERIC_FIELDS.includes(k)) { out[k] = v === "" ? 0 : parseInt(v, 10); continue; }
      if (DECIMAL_FIELDS.includes(k)) { out[k] = v === "" ? "0" : v; continue; }
      out[k] = v;
    }
    out.ownership = "所有权";
    out.planned_license_count = 1;
    out.planned_plant_count = 0;
    out.allow_stale = false;
    return out;
  }

  function authHeaders(extra) {
    return Object.assign({ "Authorization": "Bearer " + tokenInput.value.trim() }, extra || {});
  }

  function setBadge(status) {
    statusBadge.textContent = status || "—";
    statusBadge.className = "badge " + (status || "");
  }

  function clear(tbody) { while (tbody.firstChild) tbody.removeChild(tbody.firstChild); }

  function fillTable(tbody, rows, cols) {
    clear(tbody);
    for (const r of rows || []) {
      const tr = document.createElement("tr");
      for (const c of cols) {
        const td = document.createElement("td");
        const val = typeof c === "function" ? c(r) : r[c];
        td.textContent = val === null || val === undefined ? "" : String(val);
        if (c === "severity" && val) td.className = "sev-" + val;
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }
  }

  function renderResult(data) {
    resultCard.hidden = false;
    setBadge(data.status);
    $("#eval-value").textContent = data.eval_value ?? "—";
    $("#run-id").textContent = data.run_id || "—";
    $("#latency").textContent = data.latency_ms !== null && data.latency_ms !== undefined ? Number(data.latency_ms).toFixed(1) + " ms" : "—";
    const blocked = $("#blocked-box");
    if (data.status === "blocked" || data.status === "rejected") {
      blocked.hidden = false;
      blocked.textContent = (data.error && data.error.message) || (data.status === "rejected" ? "人工复核已退回" : "反思自检未通过，已阻断出具");
    } else if (data.status === "waiting_human") {
      blocked.hidden = false;
      blocked.textContent = "等待人工复核（human_gate）：" + ((data.human_payload && data.human_payload.reason) || "需要确认");
    } else {
      blocked.hidden = true;
    }
    const link = $("#report-link");
    if (data.report_download_url) {
      link.href = data.report_download_url;
      link.hidden = false;
    } else {
      link.hidden = true;
    }
    const findings = data.findings || ((data.detail && data.reflection && data.reflection.findings) || []);
    fillTable($("#findings-body"), findings, ["rule_id", "layer", "severity", "issue"]);
    $("#phase-ms").textContent = data.phase_ms && Object.keys(data.phase_ms).length
      ? Object.entries(data.phase_ms).map(([k, v]) => k + ": " + v + " ms").join("  |  ") : "—";
    const detail = data.detail || {};
    const pricing = detail.pricing || data.pricing;
    if (pricing) $("#pricing").textContent = JSON.stringify(pricing);
  }

  async function poll(runId) {
    for (let i = 0; i < 120; i++) {
      const resp = await fetch("/api/v1/agent/runs/" + encodeURIComponent(runId), { headers: authHeaders() });
      const data = await resp.json();
      if (!resp.ok) throw new Error((data.error && data.error.message) || ("查询失败：" + resp.status));
      renderResult(data);
      if (data.status !== "running" && data.status !== "queued") return data;
      await new Promise((r) => setTimeout(r, 250));
    }
    return null;
  }

  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    formError.textContent = "";
    submitBtn.disabled = true;
    resultCard.hidden = false;
    setBadge("running");
    window.__ac06_click_ts = performance.now();
    try {
      const resp = await fetch("/api/v1/agent/runs", {
        method: "POST",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ input: collectInput() }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        const msg = (data.error && data.error.message) || ("提交失败：" + resp.status);
        formError.textContent = msg;
        setBadge("failed");
        return;
      }
      renderResult(data);
      let finalData = data;
      if (data.status === "running") finalData = await poll(data.run_id);
      if (finalData && finalData.ev_id && !(finalData.detail && finalData.detail.calc_steps)) {
        try {
          const ev = await fetch("/api/v1/evaluations/" + encodeURIComponent(finalData.ev_id), { headers: authHeaders() });
          if (ev.ok) {
            const evData = await ev.json();
            const steps = (evData.result && evData.result.steps) || [];
            fillTable($("#calc-body"), steps, ["label", "formula", "value", "unit"]);
            if (evData.result && evData.result.pricing && !(finalData.detail || {}).pricing) {
              $("#pricing").textContent = JSON.stringify(evData.result.pricing);
            }
          }
        } catch (e) { /* 结果面板的明细属于增强信息，失败不影响主流程 */ }
      }
      const finalSteps = (finalData && finalData.detail && finalData.detail.steps) || (finalData && finalData.steps) || [];
      fillTable($("#steps-body"), finalSteps, [
        "seq",
        (r) => r.tool || r.tool_name || "",
        "status",
        "latency_ms",
        (r) => r.thought || r.thought_summary || "",
      ]);
      renderResult(finalData || data);
      fillTable($("#steps-body"), finalSteps, [
        "seq",
        (r) => r.tool || r.tool_name || "",
        "status",
        "latency_ms",
        (r) => r.thought || r.thought_summary || "",
      ]);
      if (finalData && finalData.report_download_url) {
        window.__ac06_done_ts = performance.now();
        document.body.dataset.done = "1";
      }
    } catch (err) {
      formError.textContent = String(err && err.message ? err.message : err);
      setBadge("failed");
    } finally {
      submitBtn.disabled = false;
    }
  });

  $("#load-meta").addEventListener("click", async () => {
    const resp = await fetch("/api/v1/meta", { headers: authHeaders() });
    const data = await resp.json();
    $("#meta").textContent = resp.ok
      ? "引擎 " + data.engine_version + " · 数据 " + data.data_version + " · 角色 " + data.role
      : ((data.error && data.error.message) || "读取失败");
  });
})();
