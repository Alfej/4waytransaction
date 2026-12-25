(() => {
  const state = {
    batches: [],
    rules: [],
    runs: [],
    canonicalFields: [],
    activeSchemaBatchId: null,
    activeRunId: null,
  };

  function toast(msg, isError = false) {
    const el = document.getElementById("toast");
    el.textContent = msg;
    el.className = "toast" + (isError ? " err" : "");
    el.hidden = false;
    clearTimeout(toast._t);
    toast._t = setTimeout(() => { el.hidden = true; }, 4000);
  }

  async function api(path, options = {}) {
    const res = await fetch(path, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || `Request failed (${res.status})`);
    }
    return data;
  }

  function esc(v) {
    return String(v ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtMoney(v) {
    const n = Number(v ?? 0);
    return n.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function statusPill(status) {
    const map = {
      MATCH: "pill-ok",
      ACTIVE: "pill-ok",
      NORMALIZED: "pill-ok",
      COMPLETED: "pill-ok",
      PARTIAL_MATCH: "pill-warn",
      PENDING_APPROVAL: "pill-warn",
      SCHEMA_PROPOSED: "pill-info",
      UPLOADED: "pill-info",
      UNMATCH: "pill-bad",
      DUPLICATE_BLOCKED: "pill-bad",
      REJECTED: "pill-bad",
      SUPERSEDED: "pill-muted",
    };
    return `<span class="pill ${map[status] || "pill-muted"}">${esc(status)}</span>`;
  }

  // Tab switching
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((b) => {
        b.classList.remove("active");
        b.setAttribute("aria-selected", "false");
      });
      document.querySelectorAll(".panel").forEach((p) => {
        p.classList.remove("active");
        p.hidden = true;
      });
      btn.classList.add("active");
      btn.setAttribute("aria-selected", "true");
      const panel = document.getElementById(`panel-${btn.dataset.tab}`);
      panel.classList.add("active");
      panel.hidden = false;
      if (btn.dataset.tab === "audit") loadAudit();
    });
  });

  async function refreshAll() {
    const [contract, batches, rules, runs] = await Promise.all([
      state.canonicalFields.length ? Promise.resolve({ canonical_fields: state.canonicalFields }) : api("/api/contract"),
      api("/api/uploads"),
      api("/api/rules"),
      api("/api/runs"),
    ]);
    state.canonicalFields = contract.canonical_fields || [];
    state.batches = batches;
    state.rules = rules;
    state.runs = runs;
    if (!state.activeRunId && runs.length) {
      state.activeRunId = runs[0].id;
    }
    renderOverview();
    renderUploads();
    renderRules();
    renderRunSelectors();
    if (state.activeRunId) {
      await loadRunDetails(state.activeRunId);
      await loadClusters(state.activeRunId);
    }
  }

  function renderOverview() {
    const normFeeds = new Set(state.batches.filter((b) => b.status === "NORMALIZED").map((b) => b.feed_type));
    document.getElementById("kpi-feeds").textContent = `${normFeeds.size} / 4`;
    document.getElementById("kpi-batches-sub").textContent = `${state.batches.length} upload batch(es)`;

    const activeRule = state.rules.find((r) => r.status === "ACTIVE");
    if (activeRule) {
      const cfg = activeRule.config_json;
      document.getElementById("kpi-rule").textContent = `v${activeRule.version}`;
      document.getElementById("kpi-rule-sub").textContent = `${cfg.timing_window_days}d · ${cfg.fee_variance_pct}% fee · abs ${cfg.absolute_amount_tolerance}`;
    }

    const latest = state.runs[0];
    if (latest) {
      document.getElementById("kpi-match-rate").textContent = `${latest.match_rate_pct}%`;
      document.getElementById("kpi-match-sub").textContent = `${latest.matched_count} match / ${latest.total_groups} groups`;
      document.getElementById("kpi-exposure").textContent = fmtMoney(latest.total_variance_amount);
    }

    const tbody = document.getElementById("overview-runs-body");
    if (!state.runs.length) {
      tbody.innerHTML = '<tr><td colspan="9" class="empty">No reconciliation runs yet.</td></tr>';
      return;
    }
    tbody.innerHTML = state.runs.map((r) => `
      <tr>
        <td>${esc(r.run_label)}</td>
        <td>v${esc(r.summary_json?.rule_version ?? "?")}</td>
        <td>${r.total_groups}</td>
        <td>${r.matched_count}</td>
        <td>${r.partial_match_count}</td>
        <td>${r.unmatched_count}</td>
        <td><strong>${r.match_rate_pct}%</strong></td>
        <td class="mono">${fmtMoney(r.total_variance_amount)}</td>
        <td><button class="btn btn-ghost btn-sm" data-open-run="${r.id}">Inspect</button></td>
      </tr>
    `).join("");
    tbody.querySelectorAll("[data-open-run]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        state.activeRunId = btn.dataset.openRun;
        document.querySelector('[data-tab="recon"]').click();
        await loadRunDetails(state.activeRunId);
      });
    });
  }

  function renderUploads() {
    const tbody = document.getElementById("uploads-body");
    if (!state.batches.length) {
      tbody.innerHTML = '<tr><td colspan="8" class="empty">No files uploaded yet.</td></tr>';
      return;
    }
    tbody.innerHTML = state.batches.map((b) => `
      <tr>
        <td><code>${esc(b.feed_type)}</code></td>
        <td>${esc(b.original_filename)}</td>
        <td>${esc(b.file_format)}</td>
        <td class="mono">${esc(b.file_sha256.slice(0, 12))}…</td>
        <td>${b.row_count_valid} / <span class="${b.row_count_quarantined ? "pill pill-bad" : ""}">${b.row_count_quarantined}</span></td>
        <td>${statusPill(b.status)}</td>
        <td class="small">${esc(b.schema_llm_source || "—")}</td>
        <td class="action-cell">
          ${b.status !== "DUPLICATE_BLOCKED" ? `<button class="btn btn-ghost btn-sm" data-infer="${b.id}">Infer Schema</button>` : ""}
          ${b.proposed_mapping_json && b.status !== "DUPLICATE_BLOCKED" ? `<button class="btn btn-ok btn-sm" data-edit-schema="${b.id}">Review/Confirm</button>` : ""}
          ${b.row_count_quarantined > 0 ? `<button class="btn btn-bad btn-sm" data-quar="${b.id}">Quarantine</button>` : ""}
        </td>
      </tr>
    `).join("");

    tbody.querySelectorAll("[data-infer]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          const updated = await api(`/api/uploads/${btn.dataset.infer}/infer-schema`, { method: "POST" });
          toast(`Schema inferred (${updated.schema_llm_source}, conf=${updated.schema_confidence})`);
          await refreshAll();
          openSchemaEditor(updated);
        } catch (err) { toast(err.message, true); }
      });
    });

    tbody.querySelectorAll("[data-edit-schema]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const batch = state.batches.find((x) => x.id === btn.dataset.editSchema);
        if (batch) openSchemaEditor(batch);
      });
    });

    tbody.querySelectorAll("[data-quar]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          const q = await api(`/api/uploads/${btn.dataset.quar}/quarantine`);
          const card = document.getElementById("quarantine-card");
          document.getElementById("quarantine-title").textContent = `Quarantined Rows (${q.total})`;
          document.getElementById("quarantine-body").innerHTML = q.items.map((r) => `
            <tr>
              <td>${r.row_index}</td>
              <td><code>${esc(r.error_code)}</code></td>
              <td>${esc(r.error_reason)}</td>
              <td class="mono">${esc(r.raw_line)}</td>
            </tr>
          `).join("");
          card.hidden = false;
        } catch (err) { toast(err.message, true); }
      });
    });
  }

  async function openSchemaEditor(batch) {
    state.activeSchemaBatchId = batch.id;
    let detail = batch;
    try {
      detail = await api(`/api/uploads/${batch.id}`);
    } catch (_e) { /* fall back to list payload */ }
    const p = detail.proposed_mapping_json || detail.confirmed_mapping_json || {};
    const headers = detail.headers_json || [];
    const sampleRows = detail.sample_rows || [];
    const colMap = p.column_mapping || {};

    // Build reverse lookup: source_header -> canonical_field
    const srcToCanon = {};
    Object.entries(colMap).forEach(([canon, src]) => { srcToCanon[src] = canon; });

    document.getElementById("schema-editor-title").textContent = `Verify & Confirm Schema — ${detail.feed_type}: ${detail.original_filename}`;
    document.getElementById("schema-rationale").textContent = p.rationale || `Source: ${detail.schema_llm_source || "manual"}`;
    document.getElementById("schema-amount-unit").value = p.amount_unit || "major";
    document.getElementById("schema-rrn-col").value = p.rrn_source_column || "";
    document.getElementById("schema-rrn-regex").value = p.rrn_extraction_regex || "";

    const banner = document.getElementById("schema-header-banner");
    if (p.headers_detected === false) {
      banner.textContent = "No headers detected in this file — columns were inferred from sample cell values (col_1..col_N). Please verify each mapping below and override any dropdown before confirming.";
      banner.hidden = false;
    } else if (p.needs_manual_verification) {
      banner.textContent = "Low-confidence or incomplete mapping — please review and adjust the dropdowns below before normalizing.";
      banner.hidden = false;
    } else {
      banner.hidden = true;
    }

    const fieldOptions = state.canonicalFields.length
      ? state.canonicalFields
      : ["external_txn_id", "rrn", "amount", "fee_amount", "net_amount", "currency", "txn_timestamp", "value_date", "direction", "merchant_id", "branch_code", "account_code", "channel", "batch_ref", "card_pan_masked", "narrative", "status_raw"];

    const tbody = document.getElementById("schema-mapping-rows");
    tbody.innerHTML = headers.map((h) => {
      const samples = sampleRows.slice(0, 3).map((r) => r[h]).filter((v) => v !== null && v !== undefined && String(v).trim() !== "").slice(0, 3);
      const selectedCanon = srcToCanon[h] || "";
      return `
        <tr>
          <td><code>${esc(h)}</code></td>
          <td class="mono small">${samples.length ? samples.map((s) => esc(String(s).slice(0, 48))).join(" · ") : '<span class="muted">—</span>'}</td>
          <td>
            <select class="map-select" data-src-col="${esc(h)}">
              <option value="">(Ignore / Unmapped)</option>
              ${fieldOptions.map((f) => `<option value="${esc(f)}" ${f === selectedCanon ? "selected" : ""}>${esc(f)}</option>`).join("")}
            </select>
          </td>
        </tr>
      `;
    }).join("");

    const syncJsonFromDropdowns = () => {
      const nextMap = {};
      tbody.querySelectorAll(".map-select").forEach((sel) => {
        if (sel.value) nextMap[sel.value] = sel.dataset.srcCol;
      });
      document.getElementById("schema-mapping-json").value = JSON.stringify(nextMap, null, 2);
    };

    tbody.querySelectorAll(".map-select").forEach((sel) => {
      sel.addEventListener("change", syncJsonFromDropdowns);
    });
    document.getElementById("schema-mapping-json").value = JSON.stringify(colMap, null, 2);
    document.getElementById("schema-editor-card").hidden = false;
  }

  document.getElementById("btn-close-schema").addEventListener("click", () => {
    document.getElementById("schema-editor-card").hidden = true;
  });
  document.getElementById("btn-close-quarantine").addEventListener("click", () => {
    document.getElementById("quarantine-card").hidden = true;
  });

  document.getElementById("btn-confirm-schema").addEventListener("click", async () => {
    if (!state.activeSchemaBatchId) return;
    try {
      const mapping = JSON.parse(document.getElementById("schema-mapping-json").value);
      const res = await api(`/api/uploads/${state.activeSchemaBatchId}/confirm-schema`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          column_mapping: mapping,
          amount_unit: document.getElementById("schema-amount-unit").value,
          rrn_source_column: document.getElementById("schema-rrn-col").value || null,
          rrn_extraction_regex: document.getElementById("schema-rrn-regex").value || null,
          actor: document.getElementById("schema-actor").value || "analyst",
        }),
      });
      toast(`Normalized ${res.row_count_valid} canonical rows.`);
      document.getElementById("schema-editor-card").hidden = true;
      await refreshAll();
    } catch (err) { toast(err.message, true); }
  });

  document.getElementById("upload-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const form = e.currentTarget;
    const feedType = form.feed_type.value;
    const fd = new FormData();
    fd.append("file", form.file.files[0]);
    fd.append("uploaded_by", form.uploaded_by.value || "analyst");
    fd.append("allow_duplicate", form.allow_duplicate.checked ? "true" : "false");
    try {
      const batch = await api(`/api/uploads/${feedType}`, { method: "POST", body: fd });
      if (batch.status === "DUPLICATE_BLOCKED") {
        toast(`Duplicate blocked via SHA-256 (matches batch ${batch.duplicate_of_batch_id.slice(0, 8)}…)`, true);
      } else {
        toast(`Uploaded ${batch.row_count_valid} valid / ${batch.row_count_quarantined} quarantined rows.`);
      }
      form.file.value = "";
      await refreshAll();
    } catch (err) { toast(err.message, true); }
  });

  function renderRules() {
    const tbody = document.getElementById("rules-body");
    tbody.innerHTML = state.rules.map((r) => {
      const c = r.config_json;
      return `
        <tr>
          <td><strong>v${r.version}</strong></td>
          <td>${esc(r.name)}<br><span class="muted small">${esc(r.description_nl)}</span></td>
          <td>${statusPill(r.status)}</td>
          <td class="mono">${c.timing_window_days}d / ${c.fee_variance_pct}% / ${c.absolute_amount_tolerance}</td>
          <td class="small">${esc(r.created_by)} &rarr; ${esc(r.approved_by || r.rejected_by || "—")}</td>
          <td class="small">${esc(r.llm_source)}</td>
          <td class="small">${(r.validation_warnings_json || []).length ? esc(r.validation_warnings_json.join("; ")) : "—"}</td>
          <td class="action-cell">
            ${r.status === "PENDING_APPROVAL" ? `
              <button class="btn btn-ok btn-sm" data-approve="${r.id}">Approve</button>
              <button class="btn btn-bad btn-sm" data-reject="${r.id}">Reject</button>
            ` : ""}
          </td>
        </tr>
      `;
    }).join("");

    tbody.querySelectorAll("[data-approve]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const checker = document.getElementById("checker-id").value || "checker_lead";
        try {
          await api(`/api/rules/${btn.dataset.approve}/approve`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ approved_by: checker }),
          });
          toast(`Rule approved and promoted to ACTIVE by ${checker}.`);
          await refreshAll();
        } catch (err) { toast(err.message, true); }
      });
    });

    tbody.querySelectorAll("[data-reject]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const checker = document.getElementById("checker-id").value || "checker_lead";
        try {
          await api(`/api/rules/${btn.dataset.reject}/reject`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ rejected_by: checker, reason: "Rejected via UI review" }),
          });
          toast("Rule rejected.");
          await refreshAll();
        } catch (err) { toast(err.message, true); }
      });
    });
  }

  document.getElementById("nl-rule-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const form = e.currentTarget;
    try {
      const rule = await api("/api/rules/nl-parse", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: form.name.value || null,
          natural_language: form.natural_language.value,
          created_by: form.created_by.value || "maker_analyst",
        }),
      });
      toast(`Created Rule v${rule.version} in PENDING_APPROVAL (${rule.llm_source}).`);
      await refreshAll();
    } catch (err) { toast(err.message, true); }
  });

  function renderRunSelectors() {
    const ruleSel = document.getElementById("run-rule-select");
    ruleSel.innerHTML = '<option value="">Use ACTIVE rule</option>' + state.rules.map((r) =>
      `<option value="${r.id}">v${r.version} — ${esc(r.name)} (${r.status})</option>`
    ).join("");

    const opts = state.runs.map((r) =>
      `<option value="${r.id}" ${r.id === state.activeRunId ? "selected" : ""}>${esc(r.run_label)} (${r.match_rate_pct}%)</option>`
    ).join("");
    document.getElementById("active-run-select").innerHTML = opts || '<option value="">No runs</option>';
    document.getElementById("cluster-run-select").innerHTML = opts || '<option value="">No runs</option>';
  }

  document.getElementById("run-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const form = e.currentTarget;
    try {
      const run = await api("/api/reconcile/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          run_label: form.run_label.value || null,
          rule_revision_id: form.rule_revision_id.value || null,
          actor: form.actor.value || "analyst",
        }),
      });
      state.activeRunId = run.id;
      toast(`Run completed: ${run.matched_count}/${run.total_groups} matched (${run.match_rate_pct}%).`);
      await refreshAll();
    } catch (err) { toast(err.message, true); }
  });

  async function loadRunDetails(runId) {
    const run = await api(`/api/runs/${runId}`);
    const s = run.summary_json || {};
    const makeBox = (title, obj) => `
      <div class="summary-box">
        <h3>${esc(title)}</h3>
        ${Object.entries(obj || {}).map(([k, v]) => `
          <div class="bar-row"><span><code>${esc(k)}</code></span><strong>${v}</strong></div>
        `).join("") || '<span class="muted small">None</span>'}
      </div>
    `;
    document.getElementById("run-summary-bars").innerHTML =
      makeBox("By Status", s.by_status) +
      makeBox("By Engine Pass", s.by_pass) +
      makeBox("By Reason Code", s.by_reason);

    await loadResults(runId);
  }

  async function loadResults(runId) {
    const params = new URLSearchParams({ limit: "150" });
    const st = document.getElementById("filter-status").value;
    const rc = document.getElementById("filter-reason").value;
    const rrn = document.getElementById("filter-rrn").value.trim();
    if (st) params.set("match_status", st);
    if (rc) params.set("reason_code", rc);
    if (rrn) params.set("rrn", rrn);
    const data = await api(`/api/runs/${runId}/results?${params.toString()}`);
    const tbody = document.getElementById("results-body");
    if (!data.items.length) {
      tbody.innerHTML = '<tr><td colspan="9" class="empty">No matching rows for this filter.</td></tr>';
      return;
    }
    tbody.innerHTML = data.items.map((r) => `
      <tr>
        <td class="mono">${esc(r.rrn || "MISSING")}</td>
        <td>${esc(r.channel)}</td>
        <td>${statusPill(r.match_status)}</td>
        <td class="small">${esc(r.match_pass)}</td>
        <td><code>${esc(r.unmatch_reason_code)}</code></td>
        <td class="mono small">${r.gateway_amount ?? "—"} / ${r.core_amount ?? "—"} / ${r.gl_amount ?? "—"} / ${r.settlement_amount ?? "—"}</td>
        <td class="mono">${Number(r.variance_pct).toFixed(2)}%</td>
        <td class="mono">${Number(r.timing_diff_hours).toFixed(1)}</td>
        <td class="small">${esc(r.time_window)}</td>
      </tr>
    `).join("");
  }

  document.getElementById("active-run-select").addEventListener("change", async (e) => {
    state.activeRunId = e.target.value;
    if (state.activeRunId) await loadRunDetails(state.activeRunId);
  });
  document.getElementById("btn-filter-results").addEventListener("click", () => {
    if (state.activeRunId) loadResults(state.activeRunId);
  });

  document.getElementById("cluster-run-select").addEventListener("change", async (e) => {
    state.activeRunId = e.target.value;
    if (state.activeRunId) await loadClusters(state.activeRunId);
  });

  document.getElementById("btn-investigate").addEventListener("click", async () => {
    const runId = document.getElementById("cluster-run-select").value || state.activeRunId;
    if (!runId) return toast("Run reconciliation first.", true);
    try {
      const data = await api(`/api/runs/${runId}/investigate`, { method: "POST" });
      toast(`Investigated ${data.cluster_count} root-cause cluster(s).`);
      renderClusters(data.clusters);
      document.getElementById("kpi-cluster-sub").textContent = `${data.cluster_count} RCA cluster(s)`;
    } catch (err) { toast(err.message, true); }
  });

  async function loadClusters(runId) {
    const data = await api(`/api/runs/${runId}/clusters`);
    document.getElementById("kpi-cluster-sub").textContent = `${data.cluster_count} RCA cluster(s)`;
    renderClusters(data.clusters);
  }

  function renderClusters(clusters) {
    const box = document.getElementById("clusters-container");
    if (!clusters.length) {
      box.innerHTML = '<div class="card"><p class="empty">No exception clusters investigated yet for this run.</p></div>';
      return;
    }
    box.innerHTML = clusters.map((c) => `
      <div class="card cluster-card">
        <h3>
          <code>${esc(c.unmatch_reason_code)}</code>
          <span class="pill pill-bad">${c.record_count} rows · ${fmtMoney(c.total_financial_impact)}</span>
        </h3>
        <div class="cluster-meta">
          <span class="pill pill-muted">${esc(c.feed_gap)}</span>
          <span class="pill pill-muted">${esc(c.variance_bucket)}</span>
          <span class="pill pill-muted">${esc(c.time_window)}</span>
          <span class="pill pill-info">conf ${Math.round((c.confidence || 0) * 100)}%</span>
          <span class="pill pill-warn">${esc(c.llm_source)}</span>
        </div>
        <p>${esc(c.root_cause_hypothesis)}</p>
        <strong class="small">Recommended Actions</strong>
        <ul class="cluster-actions">
          ${(c.recommended_actions || []).map((a) => `
            <li><strong>[${esc(a.priority)}] ${esc(a.owner)}:</strong> ${esc(a.action)}</li>
          `).join("")}
        </ul>
        <div class="evidence-row">
          ${(c.evidence_refs || []).map((ref) => `<code class="pill pill-muted">${esc(ref)}</code>`).join("")}
        </div>
      </div>
    `).join("");
  }

  async function loadAudit() {
    const logs = await api("/api/audit-logs");
    document.getElementById("audit-body").innerHTML = logs.map((l) => `
      <tr>
        <td class="mono small">${esc(l.created_at.replace("T", " ").slice(0, 19))}</td>
        <td>${esc(l.actor)}</td>
        <td><code>${esc(l.action)}</code></td>
        <td class="small">${esc(l.entity_type)}:${esc(l.entity_id.slice(0, 8))}</td>
        <td class="mono small">${esc(JSON.stringify(l.details).slice(0, 140))}</td>
      </tr>
    `).join("");
  }

  document.getElementById("btn-refresh-overview").addEventListener("click", refreshAll);
  document.getElementById("btn-refresh-uploads").addEventListener("click", refreshAll);
  document.getElementById("btn-refresh-audit").addEventListener("click", loadAudit);

  refreshAll().catch((err) => toast(err.message, true));
})();
