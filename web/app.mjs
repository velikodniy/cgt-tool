/* CGT Calculator WASM Demo - Application Logic */

const TOAST_DURATION = 3000;
const TOAST_ANIMATION_DURATION = 300;

function showLoading(document, show) {
  const overlay = document.getElementById("loadingOverlay");
  if (show) {
    overlay.classList.add("active");
  } else {
    overlay.classList.remove("active");
  }
}

function showToast(document, message, type = "info") {
  const container = document.getElementById("toastContainer");
  const toast = document.createElement("div");
  toast.className = `toast ${type}`;
  toast.setAttribute("role", "alert");

  const icons = {
    success: "✓",
    error: "✕",
    info: "ℹ",
  };

  const icon = document.createElement("span");
  icon.className = "toast-icon";
  icon.setAttribute("aria-hidden", "true");
  icon.textContent = icons[type] || icons.info;

  const text = document.createElement("span");
  text.className = "toast-message";
  text.textContent = message;
  toast.append(icon, text);

  container.appendChild(toast);

  document.defaultView.setTimeout(() => {
    toast.classList.add("removing");
    document.defaultView.setTimeout(() => {
      if (toast.parentNode) {
        container.removeChild(toast);
      }
    }, TOAST_ANIMATION_DURATION);
  }, TOAST_DURATION);
}

function toggleHelp(document, event) {
  event.preventDefault();
  const helpBox = document.getElementById("helpBox");
  const toggle = document.getElementById("helpToggle");

  const isVisible = helpBox.classList.contains("visible");

  if (isVisible) {
    helpBox.classList.remove("visible");
    toggle.textContent = "Show Syntax Help";
    toggle.setAttribute("aria-expanded", "false");
  } else {
    helpBox.classList.add("visible");
    toggle.textContent = "Hide Syntax Help";
    toggle.setAttribute("aria-expanded", "true");
  }
}

function toggleYearInput(document) {
  const checkbox = document.getElementById("yearCheckbox");
  const yearInput = document.getElementById("taxYear");

  yearInput.disabled = !checkbox.checked;
  if (!checkbox.checked) {
    yearInput.value = "";
  } else if (!yearInput.value) {
    yearInput.value = "2024";
  }
}

const HTML_TEXT_ENTITIES = { "&": "&amp;", "<": "&lt;", ">": "&gt;" };

function escapeHtml(text) {
  return String(text ?? "").replace(/[&<>]/g, (char) => HTML_TEXT_ENTITIES[char]);
}

const ReportBuilder = {
  header: () => `
        <div class="report-header">
            <h2>UK Capital Gains Tax Report</h2>
        </div>
    `,

  summaryTable: (taxYears) => {
    const rows = taxYears
      .map(
        (ty) => `
            <tr>
                <td>${escapeHtml(ty.period || "Unknown")}</td>
                <td class="number">${escapeHtml(ty.net_gain)}</td>
                <td class="number">${escapeHtml(ty.gross_proceeds)}</td>
                <td class="number">${escapeHtml(ty.exempt_amount)}</td>
                <td class="number">${escapeHtml(ty.taxable_gain)}</td>
            </tr>
        `,
      )
      .join("");

    return `
            <h3 style="margin: 20px 0 10px 0; color: var(--color-text);">Summary</h3>
            <table class="data-table">
                <thead>
                    <tr>
                        <th>Tax Year</th>
                        <th class="number">Gain</th>
                        <th class="number">Proceeds</th>
                        <th class="number">Exemption</th>
                        <th class="number">Taxable Gain</th>
                    </tr>
                </thead>
                <tbody>${rows}</tbody>
            </table>
            <h3 style="margin: 30px 0 10px 0; color: var(--color-text);">Tax Year Details</h3>
        `;
  },

  matchItem: (match) => {
    const ruleName = escapeHtml(match.rule_label);
    const badgeClass =
      match.rule === "SameDay"
        ? "same-day"
        : match.rule === "BedAndBreakfast"
          ? "bed-breakfast"
          : "section-104";
    return `
            <div class="match-item">
                <span class="badge ${badgeClass}">${ruleName}</span>
                <span style="color: #374151;">${escapeHtml(match.quantity)} shares @ ${escapeHtml(match.unit_cost.money)}</span>
                <span style="margin-left: auto; font-weight: 600; color: var(--color-text-dark);">${escapeHtml(match.allowable_cost)}</span>
            </div>
        `;
  },

  disposalCard: (disp, index) => {
    const isGain = disp.result.kind === "Gain";
    const gainLossClass = isGain ? "positive" : "negative";
    const gainLossLabel = isGain ? "GAIN" : "LOSS";
    const resultBadgeClass = isGain ? "gain" : "loss";

    const matchesHtml =
      disp.matches && disp.matches.length > 0
        ? `
            <div class="match-section">
                <div class="match-title">Matching Rules Applied</div>
                ${disp.matches.map(ReportBuilder.matchItem).join("")}
            </div>
            <div class="disposal-metrics">
                <div class="metric-item">
                    <span class="metric-label">Gross Proceeds</span>
                    <span class="metric-value">${escapeHtml(disp.gross_proceeds)}</span>
                </div>
                <div class="metric-item">
                    <span class="metric-label">Net Proceeds</span>
                    <span class="metric-value">${escapeHtml(disp.proceeds)}</span>
                </div>
                <div class="metric-item">
                    <span class="metric-label">Allowable Cost</span>
                    <span class="metric-value">${escapeHtml(disp.allowable_cost)}</span>
                </div>
                ${disp.rounding_adjustment ? `<div class="metric-item">
                    <span class="metric-label">Rounding adjustment</span>
                    <span class="metric-value">${escapeHtml(disp.rounding_adjustment)}</span>
                </div>` : ""}
                <div class="metric-item">
                    <span class="metric-label">Gain/Loss</span>
                    <span class="metric-value ${gainLossClass}">${escapeHtml(disp.result.signed)}</span>
                </div>
            </div>
        `
        : "";

    return `
            <div class="disposal-card">
                <div class="disposal-header">
                    <div class="disposal-title">
                        <div class="disposal-number">${index + 1}</div>
                        <div>
                            <div class="disposal-action">SELL ${escapeHtml(disp.quantity)} <span class="disposal-ticker">${escapeHtml(disp.ticker)}</span></div>
                            <div class="disposal-date">${escapeHtml(disp.date.iso)}</div>
                        </div>
                    </div>
                    <div class="disposal-result">
                        <span class="badge ${resultBadgeClass}">${gainLossLabel}</span>
                        <span class="${gainLossClass}">${escapeHtml(disp.result.magnitude)}</span>
                    </div>
                </div>
                <div class="disposal-body">
                    ${matchesHtml}
                </div>
            </div>
        `;
  },

  taxYear: (ty) => {
    const yearLabel = escapeHtml(ty.period || "Unknown");
    const disposalsHtml =
      ty.disposals && ty.disposals.length > 0
        ? ty.disposals.map((disp, idx) => ReportBuilder.disposalCard(disp, idx)).join("")
        : "";

    return `
            <div class="tax-year-section">
                <div class="tax-year-header">
                    <span class="tax-year-badge">${yearLabel}</span>
                    <span class="tax-year-title">Disposals & Summary</span>
                </div>
                <div>
                    ${disposalsHtml}
                    <div class="subsection-title">Summary</div>
                    <div class="summary-grid">
                        <div class="summary-item">
                            <span class="summary-label">Total Proceeds</span>
                            <span class="summary-value">${escapeHtml(ty.gross_proceeds)}</span>
                        </div>
                        <div class="summary-item">
                            <span class="summary-label">Allowable Costs</span>
                            <span class="summary-value">${escapeHtml(ty.total_allowable_cost)}</span>
                        </div>
                        <div class="summary-item">
                            <span class="summary-label">Total Gains</span>
                            <span class="summary-value positive">${escapeHtml(ty.total_gain)}</span>
                        </div>
                        <div class="summary-item">
                            <span class="summary-label">Total Losses</span>
                            <span class="summary-value negative">${escapeHtml(ty.total_loss)}</span>
                        </div>
                        <div class="summary-item">
                            <span class="summary-label">Net Gain/Loss</span>
                            <span class="summary-value">${escapeHtml(ty.net_gain)}</span>
                        </div>
                        <div class="summary-item">
                            <span class="summary-label">Annual Exemption</span>
                            <span class="summary-value">${escapeHtml(ty.exempt_amount)}</span>
                        </div>
                        <div class="summary-item">
                            <span class="summary-label">Taxable Gain</span>
                            <span class="summary-value">${escapeHtml(ty.taxable_gain)}</span>
                        </div>
                        ${ty.dividend ? `<div class="summary-item">
                            <span class="summary-label">Dividend Income</span>
                            <span class="summary-value">${escapeHtml(ty.dividend.income)}</span>
                        </div>
                        ${ty.dividend.tax_paid ? `<div class="summary-item">
                            <span class="summary-label">Dividend Tax Paid</span>
                            <span class="summary-value">${escapeHtml(ty.dividend.tax_paid)}</span>
                        </div>` : ""}` : ""}
                    </div>
                </div>
            </div>
        `;
  },

  notes: (notes) => notes?.length ? `
        <div class="note info">
            <strong>Notes:</strong>
            <ul>${notes.map((note) => `<li>${escapeHtml(note.text)}</li>`).join("")}</ul>
        </div>
    ` : "",

  holdings: (holdings) => {
    if (!holdings?.length) return "";

    const rows = holdings
      .map((h) => {
        return `
                <tr>
                    <td><strong>${escapeHtml(h.ticker)}</strong></td>
                    <td class="number">${escapeHtml(h.quantity)}</td>
                    <td class="number">${escapeHtml(h.total_cost)}</td>
                    <td class="number">${escapeHtml(h.unit_cost.money)}</td>
                </tr>
            `;
      })
      .join("");

    return `
            <div class="holdings-section">
                <div class="holdings-header">
                    <span class="holdings-badge">Holdings</span>
                    <span class="holdings-title">Current Positions</span>
                </div>
                <table class="data-table">
                    <thead>
                        <tr>
                            <th>Ticker</th>
                            <th class="number">Quantity</th>
                            <th class="number">Total Cost</th>
                            <th class="number">Avg Cost/Unit</th>
                        </tr>
                    </thead>
                    <tbody>${rows}</tbody>
                </table>
            </div>
        `;
  },
};

function selectedYear(document) {
  if (!document.getElementById("yearCheckbox").checked) return null;

  const value = document.getElementById("taxYear").value;
  const year = Number(value);
  if (!/^[0-9]{4}$/.test(value) || year < 1900 || year > 2100) {
    return undefined;
  }
  return year;
}

function showText(output, text) {
  output.classList.remove("html-mode");
  output.textContent = text;
}

function showJson(output, data) {
  showText(output, JSON.stringify(data, null, 2));
}

function showReport(output, data) {
  const parts = [
    ReportBuilder.header(),
    data.tax_years?.length > 1 ? ReportBuilder.summaryTable(data.tax_years) : "",
    ...(data.tax_years?.map((ty) => ReportBuilder.taxYear(ty)) || []),
    ReportBuilder.notes(data.notes),
    ReportBuilder.holdings(data.holdings),
  ];
  output.innerHTML = parts.filter(Boolean).join("");
  output.classList.add("html-mode");
}

function showValidation(output, data, notify) {
  showJson(output, data);
  if (!data.is_valid) {
    notify(`Validation failed with ${data.errors.length} error(s)`, "error");
  } else if (data.warnings.length > 0) {
    notify(`Valid with ${data.warnings.length} warning(s)`, "info");
  } else {
    notify("Validation passed!", "success");
  }
}

export async function startApp(document, wasm) {
  let wasmReady = false;
  let isProcessing = false;
  const notify = (message, type) => showToast(document, message, type);

  const actions = {
    btnReport: {
      run: wasm.calculate_display,
      usesYear: true,
      render: showReport,
      success: "Report generated successfully!",
      failure: "Failed to generate report",
    },
    btnCalculate: {
      run: wasm.calculate_tax,
      usesYear: true,
      success: "Calculation complete!",
      failure: "Failed to calculate report",
    },
    btnParse: {
      run: wasm.parse_transactions,
      success: "Transactions parsed successfully!",
      failure: "Failed to parse",
    },
    btnValidate: {
      run: wasm.validate_dsl,
      render: (output, data) => showValidation(output, data, notify),
      failure: "Failed to validate",
    },
  };

  function runAction({ run, usesYear, render = showJson, success, failure }) {
    if (!wasmReady) {
      notify("WASM module not ready yet", "error");
      return;
    }
    if (isProcessing) {
      notify("Already processing a request", "info");
      return;
    }

    const input = document.getElementById("input").value;
    if (!input.trim()) {
      notify("Please enter transaction DSL", "error");
      return;
    }

    const year = usesYear ? selectedYear(document) : undefined;
    if (usesYear && year === undefined) {
      notify("Enter a whole tax year from 1900 to 2100, or uncheck Specific year.", "error");
      return;
    }

    const output = document.getElementById("output");
    try {
      isProcessing = true;
      showLoading(document, true);
      const result = usesYear ? run(input, year) : run(input);
      render(output, JSON.parse(result));
      if (success) notify(success, "success");
    } catch (error) {
      const message = error?.message || error;
      showText(output, `Error: ${message}`);
      notify(`${failure}: ${message}`, "error");
      console.error(failure, error);
    } finally {
      isProcessing = false;
      showLoading(document, false);
    }
  }

  async function loadExample(event) {
    event.preventDefault();
    try {
      const response = await fetch(new URL("./example.cgt", import.meta.url));
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      document.getElementById("input").value = await response.text();
      notify("Example loaded!", "info");
    } catch (error) {
      notify(`Failed to load example: ${error.message}`, "error");
    }
  }

  document.getElementById("helpToggle").addEventListener("click", (event) => toggleHelp(document, event));
  document.getElementById("yearCheckbox").addEventListener("change", () => toggleYearInput(document));
  for (const [id, action] of Object.entries(actions)) {
    document.getElementById(id).addEventListener("click", () => runAction(action));
  }
  document.getElementById("exampleLink").addEventListener("click", loadExample);

  try {
    showLoading(document, true);
    await wasm.default();
    wasmReady = true;
    notify("WASM module loaded successfully!", "success");
  } catch (error) {
    notify(`Failed to load WASM module: ${error.message}`, "error");
    console.error("WASM initialization error:", error);
  } finally {
    showLoading(document, false);
  }
}
