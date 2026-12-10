(() => {
  const state = {
    currentEventIds: [],
    eventsById: new Map(),
    enrichmentFailedMap: new Map(),
    abortController: null,
  };

  const els = {
    dbStatusPill: document.getElementById("db-status-pill"),
    pipelineForm: document.getElementById("pipeline-form"),
    urlsInput: document.getElementById("urls-input"),
    descriptionInput: document.getElementById("description-input"),
    topicFilterCheckbox: document.getElementById("topic-filter-checkbox"),
    startBtn: document.getElementById("start-btn"),
    refreshDbBtn: document.getElementById("refresh-db-btn"),
    pipelineError: document.getElementById("pipeline-error"),
    panelProgress: document.getElementById("panel-progress"),
    extractPct: document.getElementById("extract-pct"),
    extractBar: document.getElementById("extract-bar"),
    extractMsg: document.getElementById("extract-msg"),
    metricExtracted: document.getElementById("metric-extracted"),
    metricInserted: document.getElementById("metric-inserted"),
    metricDuplicates: document.getElementById("metric-duplicates"),
    enrichPct: document.getElementById("enrich-pct"),
    enrichBar: document.getElementById("enrich-bar"),
    enrichMsg: document.getElementById("enrich-msg"),
    metricAwaiting: document.getElementById("metric-awaiting"),
    metricEnriched: document.getElementById("metric-enriched"),
    metricFailedSkipped: document.getElementById("metric-failed-skipped"),
    siteStatusList: document.getElementById("site-status-list"),
    enrichmentFailures: document.getElementById("enrichment-failures"),
    panelResults: document.getElementById("panel-results"),
    resultsCount: document.getElementById("results-count"),
    resultsSubtitle: document.getElementById("results-subtitle"),
    resultsTableWrap: document.getElementById("results-table-wrap"),
    exportModeSelect: document.getElementById("export-mode-select"),
    exportLoading: document.getElementById("export-loading"),
    exportError: document.getElementById("export-error"),
  };

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function isHttpUrl(value) {
    return /^https?:\/\/\S+$/i.test(String(value ?? "").trim());
  }

  function formatCell(value) {
    const text = String(value ?? "").trim();
    if (!text) return '<span style="color:#94a3b8">-</span>';
    if (isHttpUrl(text)) {
      const safe = escapeHtml(text);
      return `<a href="${safe}" target="_blank" rel="noopener noreferrer">${safe}</a>`;
    }
    return escapeHtml(text);
  }

  function formatEventInfoCell(ev) {
    const info = (ev.event_information || "").trim();
    if (info) {
      const firstLine = info.split("\n")[0].slice(0, 70);
      return `
        <details class="info-toggle">
          <summary>${escapeHtml(firstLine)}${info.length > 70 ? "..." : ""}</summary>
          <div class="info-pre">${escapeHtml(info)}</div>
        </details>
      `;
    }
    const failMsg = state.enrichmentFailedMap.get(ev.id);
    if (failMsg) {
      return `<span class="status-pill failed" title="${escapeHtml(failMsg)}">${escapeHtml(failMsg)}</span>`;
    }
    if (!ev.registration_link) {
      return '<span class="status-pill pending">Skipped (no link)</span>';
    }
    return '<span class="status-pill pending">Pending enrichment</span>';
  }

  function showBanner(el, msg) {
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  function hideBanner(el) {
    el.textContent = "";
    el.classList.add("hidden");
  }

  function renderEventsTable(events) {
    state.eventsById.clear();
    for (const ev of events) {
      state.eventsById.set(ev.id, ev);
    }
    els.resultsCount.textContent = String(events.length);
    els.panelResults.classList.remove("hidden");

    if (!events.length) {
      els.resultsTableWrap.innerHTML = '<p style="padding:14px;margin:0;color:#475569;">No events stored in database yet.</p>';
      return;
    }

    const rowsHtml = events
      .map((ev) => {
        return `
          <tr id="event-row-${ev.id}">
            <td>${escapeHtml(ev.id)}</td>
            <td>${formatCell(ev.event_date)}</td>
            <td>${formatCell(ev.event_time)}</td>
            <td><strong>${formatCell(ev.event_name)}</strong></td>
            <td>${formatCell(ev.host_name)}</td>
            <td>${formatCell(ev.host_link)}</td>
            <td>${formatCell(ev.registration_status)}</td>
            <td>${formatCell(ev.location)}</td>
            <td>${formatCell(ev.region)}</td>
            <td>${formatCell(ev.registration_link)}</td>
            <td>${formatCell(ev.source_website)}</td>
            <td class="col-info" id="event-info-${ev.id}">${formatEventInfoCell(ev)}</td>
          </tr>
        `;
      })
      .join("");

    els.resultsTableWrap.innerHTML = `
      <table>
        <thead>
          <tr>
            <th>ID</th>
            <th>Date</th>
            <th>Time</th>
            <th>Name</th>
            <th>Host</th>
            <th>Host Link</th>
            <th>Status</th>
            <th>Location</th>
            <th>Region</th>
            <th>Registration Link</th>
            <th>Source Website</th>
            <th>Event Information</th>
          </tr>
        </thead>
        <tbody>${rowsHtml}</tbody>
      </table>
    `;
  }

  async function refreshHealth() {
    try {
      const resp = await fetch("/api/health");
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || "DB error");
      els.dbStatusPill.textContent = `PostgreSQL: ${data.database} (${data.total_events} events)`;
      els.dbStatusPill.className = "db-pill ok";
    } catch (err) {
      els.dbStatusPill.textContent = `PostgreSQL offline: ${err.message}`;
      els.dbStatusPill.className = "db-pill err";
    }
  }

  async function loadStoredEvents() {
    hideBanner(els.pipelineError);
    try {
      const resp = await fetch("/api/events?limit=500");
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || "Failed to load events.");
      state.currentEventIds = data.events.map((e) => e.id);
      els.resultsSubtitle.textContent = `Showing ${data.events.length} of ${data.total} stored events in PostgreSQL.`;
      renderEventsTable(data.events);
    } catch (err) {
      showBanner(els.pipelineError, err.message || "Could not load stored events.");
    }
  }

  function resetProgressUI() {
    state.enrichmentFailedMap.clear();
    els.panelProgress.classList.remove("hidden");
    els.extractPct.textContent = "0%";
    els.extractBar.style.width = "0%";
    els.extractMsg.textContent = "Starting Data-Extractor...";
    els.metricExtracted.textContent = "0";
    els.metricInserted.textContent = "0";
    els.metricDuplicates.textContent = "0";

    els.enrichPct.textContent = "0%";
    els.enrichBar.style.width = "0%";
    els.enrichMsg.textContent = "Waiting for database insertion...";
    els.metricAwaiting.textContent = "0";
    els.metricEnriched.textContent = "0";
    els.metricFailedSkipped.textContent = "0";

    els.siteStatusList.innerHTML = "";
    els.siteStatusList.classList.add("hidden");
    els.enrichmentFailures.innerHTML = "";
    els.enrichmentFailures.classList.add("hidden");
  }

  async function handleRunPipeline(e) {
    e.preventDefault();
    hideBanner(els.pipelineError);
    hideBanner(els.exportError);

    const urls = els.urlsInput.value.trim();
    const description = els.descriptionInput.value.trim();
    if (!urls || !description) {
      showBanner(els.pipelineError, "Please enter both listing URLs and a description.");
      return;
    }

    if (state.abortController) {
      state.abortController.abort();
    }
    const controller = new AbortController();
    state.abortController = controller;

    resetProgressUI();
    els.startBtn.disabled = true;

    let skippedNoLink = 0;

    try {
      const resp = await fetch("/api/pipeline/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          urls,
          description,
          apply_topic_filter: els.topicFilterCheckbox.checked,
        }),
        signal: controller.signal,
      });

      if (!resp.ok) {
        const errPayload = await resp.json().catch(() => ({}));
        throw new Error(errPayload.detail || "Pipeline request failed.");
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\n");
        buffer = lines.pop() || "";

        for (const line of lines) {
          const trimmed = line.trim();
          if (!trimmed) continue;
          const ev = JSON.parse(trimmed);

          if (ev.type === "extraction_progress") {
            const pct = Math.round((ev.progress || 0) * 100);
            els.extractPct.textContent = `${pct}%`;
            els.extractBar.style.width = `${pct}%`;
            els.extractMsg.textContent = ev.message || "";
          } else if (ev.type === "extraction_complete") {
            els.extractPct.textContent = "100%";
            els.extractBar.style.width = "100%";
            const calFound = ev.calendars_found_count || 0;
            const calInserted = ev.calendars_inserted_count || 0;
            const calChecked = ev.calendar_urls_checked || 0;
            const calEvExtracted = ev.calendar_events_extracted || 0;
            const calEvInserted = ev.calendar_events_inserted || 0;
            const calEvUpdated = ev.calendar_events_updated || 0;
            const calEvDups = ev.calendar_events_duplicates || 0;
            const parts = [];
            if (calFound) parts.push(`${calFound} calendar(s) found, ${calInserted} new`);
            if (calChecked) {
              parts.push(
                `${calChecked} calendar URL(s) checked: ${calEvExtracted} detected, ${calEvInserted} new, ${calEvUpdated} updated, ${calEvDups} dup`
              );
            }
            els.extractMsg.textContent = parts.length
              ? `Extraction & PostgreSQL insert complete (${parts.join("; ")}).`
              : "Extraction & PostgreSQL insert complete.";
            els.metricExtracted.textContent = String(ev.extracted_count || 0);
            els.metricInserted.textContent = String(ev.inserted_count || 0);
            els.metricDuplicates.textContent = String(ev.db_duplicate_count || 0);

            skippedNoLink = (ev.skipped_no_link_count || 0) + (ev.skipped_no_date_count || 0);
            const awaiting = ev.awaiting_enrichment_count || 0;
            els.metricAwaiting.textContent = String(awaiting);
            els.metricFailedSkipped.textContent = String(skippedNoLink);
            els.enrichMsg.textContent = awaiting
              ? `Enriching ${awaiting} event(s) from registration links...`
              : "No pending links to enrich.";

            if (ev.site_results && ev.site_results.length) {
              els.siteStatusList.classList.remove("hidden");
              els.siteStatusList.innerHTML = ev.site_results
                .map((s) => {
                  const cls = s.status === "success" ? "ok" : "fail";
                  const label = s.status === "success"
                    ? `${s.url}: ${s.rows_found} rows (${s.strategy})`
                    : `${s.url}: ${s.error || "failed"}`;
                  return `<span class="site-badge ${cls}">${escapeHtml(label)}</span>`;
                })
                .join("");
            }

            if (ev.events) {
              state.currentEventIds = ev.events.map((row) => row.id);
              els.resultsSubtitle.textContent = "Events saved to PostgreSQL (enrichment running live)...";
              renderEventsTable(ev.events);
            }
          } else if (ev.type === "enrichment_progress") {
            const pct = ev.total ? Math.round((ev.completed / ev.total) * 100) : 100;
            els.enrichPct.textContent = `${pct}%`;
            els.enrichBar.style.width = `${pct}%`;
            const label = ev.name || ev.url || "";
            els.enrichMsg.textContent = ev.retry
              ? `Retrying failed or skipped events (${ev.completed} of ${ev.total})${label ? ` · ${label}` : ""}`
              : `Enriched ${ev.completed} of ${ev.total}: ${label}`;
            els.metricEnriched.textContent = String(ev.enriched_count || 0);
            els.metricFailedSkipped.textContent = String((ev.failed_count || 0) + (ev.skipped_count || 0) + skippedNoLink);

            const rowObj = state.eventsById.get(ev.event_id);
            if (rowObj) {
              if (ev.status === "enriched" || ev.status === "skipped") {
                state.enrichmentFailedMap.delete(ev.event_id);
                if (ev.status === "enriched" && ev.event_information) {
                  rowObj.event_information = ev.event_information;
                }
              } else if (ev.status === "failed" && ev.error) {
                state.enrichmentFailedMap.set(ev.event_id, ev.error);
              }
              const cell = document.getElementById(`event-info-${ev.event_id}`);
              if (cell) {
                cell.innerHTML = formatEventInfoCell(rowObj);
              }
            }
          } else if (ev.type === "done") {
            const summary = ev.enrichment_summary || {};
            els.enrichPct.textContent = "100%";
            els.enrichBar.style.width = "100%";
            els.enrichMsg.textContent = "All extraction and enrichment steps finished.";
            els.metricEnriched.textContent = String(summary.enriched_count || 0);
            els.metricFailedSkipped.textContent = String(
              (summary.failed_count || 0) + (summary.skipped_count || 0) + skippedNoLink
            );

            if (summary.failures && summary.failures.length) {
              els.enrichmentFailures.classList.remove("hidden");
              els.enrichmentFailures.innerHTML =
                `<strong>Enrichment warnings (${summary.failures.length}):</strong> ` +
                summary.failures
                  .map((f) => `${escapeHtml(f.name || f.url)} (${escapeHtml(f.error)})`)
                  .join("; ");
            }

            if (ev.calendar_results && ev.calendar_results.length) {
              const calBadges = ev.calendar_results
                .map((c) => {
                  const cls = c.status === "success" || c.status === "empty" ? "ok" : "fail";
                  const label = c.status === "unreachable" || c.status === "error"
                    ? `${c.url}: ${c.error || c.status}`
                    : `${c.url}: ${c.detected_on_page || 0} detected (${c.inserted_count || 0} new, ${c.updated_count || 0} updated, ${c.duplicate_count || 0} dup, ${c.failed_count || 0} failed)`;
                  return `<span class="site-badge ${cls}">${escapeHtml(label)}</span>`;
                })
                .join("");
              els.siteStatusList.classList.remove("hidden");
              els.siteStatusList.innerHTML = `${els.siteStatusList.innerHTML}${calBadges}`;
            }

            if (ev.events) {
              state.currentEventIds = ev.events.map((row) => row.id);
              els.resultsSubtitle.textContent = `Final PostgreSQL results (${ev.events.length} events).`;
              renderEventsTable(ev.events);
            }
            refreshHealth();
          } else if (ev.type === "error") {
            throw new Error(ev.message || "Pipeline error.");
          }
        }
      }
    } catch (err) {
      if (err.name === "AbortError") return;
      showBanner(els.pipelineError, err.message || "Pipeline failed.");
    } finally {
      els.startBtn.disabled = false;
    }
  }

  function extractDownloadFilename(headerValue, fallback) {
    if (!headerValue) return fallback;
    const match = /filename="([^"]+)"/i.exec(headerValue);
    return match ? match[1] : fallback;
  }

  async function handleExport(fmt) {
    hideBanner(els.exportError);
    els.exportLoading.classList.remove("hidden");
    const buttons = document.querySelectorAll(".btn-export");
    buttons.forEach((b) => (b.disabled = true));

    try {
      const mode = els.exportModeSelect.value;
      const resp = await fetch(`/api/export/${encodeURIComponent(fmt)}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          event_ids: state.currentEventIds.length ? state.currentEventIds : null,
          mode,
        }),
      });
      if (!resp.ok) {
        const errPayload = await resp.json().catch(() => ({}));
        throw new Error(errPayload.detail || "Export failed.");
      }

      const blob = await resp.blob();
      const filename = extractDownloadFilename(
        resp.headers.get("Content-Disposition"),
        `unified_events.${fmt}`
      );
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      showBanner(els.exportError, err.message || "Could not export records.");
    } finally {
      els.exportLoading.classList.add("hidden");
      buttons.forEach((b) => (b.disabled = false));
    }
  }

  els.pipelineForm.addEventListener("submit", handleRunPipeline);
  els.refreshDbBtn.addEventListener("click", loadStoredEvents);
  document.querySelectorAll(".btn-export").forEach((btn) => {
    btn.addEventListener("click", () => handleExport(btn.dataset.format));
  });

  refreshHealth();
  loadStoredEvents();
})();
