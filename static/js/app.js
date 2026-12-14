(() => {
  const state = {
    insertedEventIds: new Set(),
    running: false,
  };

  const els = {
    dbStatusPill: document.getElementById("db-status-pill"),
    pipelineForm: document.getElementById("pipeline-form"),
    urlsInput: document.getElementById("urls-input"),
    descriptionInput: document.getElementById("description-input"),
    topicFilterCheckbox: document.getElementById("topic-filter-checkbox"),
    startBtn: document.getElementById("start-btn"),
    fetchBtn: document.getElementById("fetch-btn"),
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
    labelAwaiting: document.getElementById("label-awaiting"),
    labelEnriched: document.getElementById("label-enriched"),
    labelFailedSkipped: document.getElementById("label-failed-skipped"),
    metricAwaiting: document.getElementById("metric-awaiting"),
    metricEnriched: document.getElementById("metric-enriched"),
    metricFailedSkipped: document.getElementById("metric-failed-skipped"),
    siteStatusList: document.getElementById("site-status-list"),
    enrichmentFailures: document.getElementById("enrichment-failures"),
    panelSourceSummary: document.getElementById("panel-source-summary"),
    sourceSummaryRows: document.getElementById("source-summary-rows"),
    sourceSummaryExtracted: document.getElementById("source-summary-extracted"),
    sourceSummaryInserted: document.getElementById("source-summary-inserted"),
    panelLiveExtraction: document.getElementById("panel-live-extraction"),
    liveExtractionCount: document.getElementById("live-extraction-count"),
    liveExtractionStatus: document.getElementById("live-extraction-status"),
    liveExtractionTableWrap: document.getElementById("live-extraction-table-wrap"),
    liveExtractionRows: document.getElementById("live-extraction-rows"),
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

  function showBanner(el, msg) {
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  function hideBanner(el) {
    el.textContent = "";
    el.classList.add("hidden");
  }

  function renderSourceSummary(sources) {
    let extractedTotal = 0;
    let insertedTotal = 0;
    els.sourceSummaryRows.innerHTML = sources.map((source) => {
      const extracted = Number(source.extracted_count) || 0;
      const inserted = Number(source.inserted_count) || 0;
      extractedTotal += extracted;
      insertedTotal += inserted;
      return `<tr><td>${formatCell(source.url ?? source.label)}</td><td>${extracted}</td><td>${inserted}</td></tr>`;
    }).join("");
    els.sourceSummaryExtracted.textContent = String(extractedTotal);
    els.sourceSummaryInserted.textContent = String(insertedTotal);
  }

  function insertedEventCells(ev) {
    return `
          <td><strong>${formatCell(ev.event_name)}</strong></td>
          <td>${formatCell(ev.event_date)}</td>
          <td>${formatCell(ev.event_time)}</td>
          <td>${formatCell(ev.location)}</td>
          <td>${formatCell(ev.registration_link)}</td>
          <td>${formatCell(ev.source_website)}</td>
    `;
  }

  function appendInsertedEvents(events) {
    const rows = [];
    for (const ev of events) {
      if (state.insertedEventIds.has(ev.id)) continue;
      state.insertedEventIds.add(ev.id);
      rows.push(`<tr data-event-id="${escapeHtml(ev.id)}">${insertedEventCells(ev)}</tr>`);
    }
    if (!rows.length) return;
    els.liveExtractionRows.insertAdjacentHTML("beforeend", rows.join(""));
    els.liveExtractionCount.textContent = String(state.insertedEventIds.size);
    els.liveExtractionStatus.textContent = "Events newly inserted into PostgreSQL during this run.";
    els.liveExtractionTableWrap.classList.remove("hidden");
  }

  function refreshInsertedEvents(events) {
    const byId = new Map(events.map((event) => [String(event.id), event]));
    for (const row of els.liveExtractionRows.rows) {
      const event = byId.get(row.dataset.eventId);
      if (event) row.innerHTML = insertedEventCells(event);
    }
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

  function resetProgressUI() {
    state.insertedEventIds.clear();
    els.liveExtractionRows.innerHTML = "";
    els.liveExtractionCount.textContent = "0";
    els.liveExtractionStatus.textContent = "Events will appear here as they are saved to PostgreSQL.";
    els.liveExtractionTableWrap.classList.add("hidden");
    els.panelLiveExtraction.classList.remove("hidden");
    els.panelProgress.classList.remove("hidden");
    renderSourceSummary([]);
    els.panelSourceSummary.classList.remove("hidden");
    els.extractPct.textContent = "0%";
    els.extractBar.style.width = "0%";
    els.extractMsg.textContent = "Starting Data-Extractor...";
    els.metricExtracted.textContent = "0";
    els.metricInserted.textContent = "0";
    els.metricDuplicates.textContent = "0";

    resetEnrichmentUI("Waiting for database insertion...");
    els.siteStatusList.innerHTML = "";
    els.siteStatusList.classList.add("hidden");
  }

  function resetEnrichmentUI(message, manual = false) {
    els.enrichPct.textContent = "0%";
    els.enrichBar.style.width = "0%";
    els.enrichMsg.textContent = message;
    els.labelAwaiting.textContent = manual ? "Candidates" : "Awaiting Enrichment";
    els.labelEnriched.textContent = manual ? "Updated" : "Enriched";
    els.labelFailedSkipped.textContent = manual ? "Failed" : "Failed / Skipped";
    els.metricAwaiting.textContent = "0";
    els.metricEnriched.textContent = "0";
    els.metricFailedSkipped.textContent = "0";
    els.enrichmentFailures.innerHTML = "";
    els.enrichmentFailures.classList.add("hidden");
  }

  function showEnrichmentCounts(counts, manual) {
    els.metricEnriched.textContent = String((manual ? counts.updated_count : counts.enriched_count) || 0);
    const failed = counts.failed_count || 0;
    els.metricFailedSkipped.textContent = String(manual ? failed : failed + (counts.skipped_count || 0));
  }

  function handleRunPipeline(e) {
    e.preventDefault();

    const urls = els.urlsInput.value.trim();
    const description = els.descriptionInput.value.trim();
    if (!urls || !description) {
      showBanner(els.pipelineError, "Please enter both listing URLs and a description.");
      return;
    }

    runPipeline({ urls, description, apply_topic_filter: els.topicFilterCheckbox.checked });
  }

  async function runPipeline(extraction = null) {
    if (state.running) return;
    hideBanner(els.pipelineError);
    state.running = true;
    els.startBtn.disabled = true;
    els.fetchBtn.disabled = true;

    if (extraction) {
      resetProgressUI();
    } else {
      els.panelProgress.classList.remove("hidden");
      if (els.panelLiveExtraction.classList.contains("hidden")) {
        els.extractMsg.textContent = "Fetch uses events already saved in PostgreSQL.";
      }
      resetEnrichmentUI("Checking PostgreSQL for events to enrich...", true);
    }

    let preEnrichmentNote = "";
    let extractionFinished = false;
    let workflowFinished = false;

    try {
      const options = { method: "POST" };
      if (extraction) {
        options.headers = { "Content-Type": "application/json" };
        options.body = JSON.stringify(extraction);
      }
      const endpoint = extraction ? "/api/pipeline/run" : "/api/pipeline/enrich-pending";
      const resp = await fetch(endpoint, options);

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
            if (Array.isArray(ev.detail?.source_summary)) renderSourceSummary(ev.detail.source_summary);
            if (Array.isArray(ev.detail?.inserted_events)) appendInsertedEvents(ev.detail.inserted_events);
          } else if (ev.type === "extraction_complete") {
            extractionFinished = true;
            if (!state.insertedEventIds.size) {
              els.liveExtractionStatus.textContent = "No new events were inserted during this run.";
            }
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
            if (Array.isArray(ev.source_summary)) renderSourceSummary(ev.source_summary);

            const exclusions = [];
            if (ev.skipped_no_link_count) exclusions.push(`${ev.skipped_no_link_count} without a usable registration link`);
            if (ev.skipped_no_date_count) exclusions.push(`${ev.skipped_no_date_count} without an event date`);
            preEnrichmentNote = exclusions.length ? ` Skipped before enrichment: ${exclusions.join(", ")}.` : "";
            const awaiting = ev.awaiting_enrichment_count || 0;
            els.metricAwaiting.textContent = String(awaiting);
            els.enrichMsg.textContent = (awaiting
              ? `Checking registration links and details for ${awaiting} event(s)...`
              : "No pending events to enrich.") + preEnrichmentNote;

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
          } else if (ev.type === "enrichment_progress") {
            if (!extraction && !ev.retry) els.metricAwaiting.textContent = String(ev.total || 0);
            const pct = ev.total ? Math.round((ev.completed / ev.total) * 100) : 100;
            els.enrichPct.textContent = `${pct}%`;
            els.enrichBar.style.width = `${pct}%`;
            const label = ev.name || ev.url;
            const step = ev.retry ? "Retrying" : "Checked";
            els.enrichMsg.textContent = `${step} ${ev.completed} of ${ev.total} events${label ? ` · ${label}` : ""}`;
            showEnrichmentCounts(ev, !extraction);
          } else if (ev.type === "done") {
            workflowFinished = true;
            const summary = ev.enrichment_summary || {};
            els.enrichPct.textContent = "100%";
            els.enrichBar.style.width = "100%";
            if (extraction) {
              const withoutLink = summary.skipped_no_link_count || 0;
              const linkNote = withoutLink ? ` ${withoutLink} without a verified registration link.` : "";
              els.enrichMsg.textContent = "All extraction and enrichment steps finished." + preEnrichmentNote + linkNote;
            } else {
              els.metricAwaiting.textContent = String(summary.total || 0);
              const updated = summary.updated_count || 0;
              const unchanged = Math.max(0, (summary.enriched_count || 0) - updated);
              const withoutLink = summary.skipped_no_link_count || 0;
              const otherSkipped = (summary.skipped_count || 0) - withoutLink;
              const outcomes = [`${updated} updated`];
              if (unchanged) outcomes.push(`${unchanged} checked with no new details`);
              if (withoutLink) outcomes.push(`${withoutLink} without a verified registration link`);
              if (otherSkipped) outcomes.push(`${otherSkipped} skipped`);
              if (summary.failed_count) outcomes.push(`${summary.failed_count} failed`);
              els.enrichMsg.textContent = summary.total ? `Fetch complete. ${outcomes.join(", ")}.` : "No pending events to enrich.";
            }
            showEnrichmentCounts(summary, !extraction);
            if (Array.isArray(ev.events)) refreshInsertedEvents(ev.events);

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

            refreshHealth();
          } else if (ev.type === "error") {
            throw new Error(ev.message || "Pipeline error.");
          }
        }
      }
      if (!workflowFinished) {
        throw new Error("The progress stream ended before the run finished.");
      }
    } catch (err) {
      if (!extraction || extractionFinished) {
        els.enrichMsg.textContent = "Detail enrichment stopped.";
      } else if (!state.insertedEventIds.size) {
        els.liveExtractionStatus.textContent = "Extraction stopped before any new events were saved.";
      }
      showBanner(els.pipelineError, err.message || "Pipeline failed.");
    } finally {
      state.running = false;
      els.startBtn.disabled = false;
      els.fetchBtn.disabled = false;
    }
  }

  els.pipelineForm.addEventListener("submit", handleRunPipeline);
  els.fetchBtn.addEventListener("click", () => runPipeline());

  refreshHealth();
})();
