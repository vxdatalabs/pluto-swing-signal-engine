"use strict";

const table = document.querySelector("#watchlist");
const detail = document.querySelector("#detail");
const scanButton = document.querySelector("#scan");
const notice = document.querySelector("#notice");
let snapshot;
let selected;
let timer;
const symbolForm = document.querySelector("#symbol-form");
const tickerInput = document.querySelector("#ticker");
const symbolButton = document.querySelector("#scan-symbol");
const clearSymbol = document.querySelector("#clear-symbol");
const symbolStatus = document.querySelector("#symbol-status");
const symbolResult = document.querySelector("#symbol-result");
let clearedId;
let symbolSubmitting = false;
let symbolError = "";
let symbolDisplayKey;

function element(tag, text, classes) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = text;
  if (classes) node.className = classes;
  return node;
}

function badge(label, state) {
  return element("span", label, "badge " + state.toLowerCase());
}

function biasClass(bias) {
  return bias?.includes("bullish") ? "bullish" : bias?.includes("bearish") ? "bearish" : "";
}

function label(name) {
  return name.replaceAll("_", " ").replace(/^./, letter => letter.toUpperCase());
}

function money(value) {
  return Number.isFinite(value) ? new Intl.NumberFormat("en-US", {
    style: "currency", currency: "USD"
  }).format(value) : "—";
}

function zone(level) {
  return level ? `${money(level.low)}–${money(level.high)}` : "—";
}

function stamp(time) {
  return time ? new Date(time).toLocaleString("en-US", {
    timeZone: snapshot.timezone, month: "short", day: "numeric",
    hour: "numeric", minute: "2-digit", timeZoneName: "short"
  }) : "—";
}

function metrics(fields) {
  const list = element("dl", null, "metrics");
  for (const [title, value, tone] of fields) {
    const item = element("div", null, "metric");
    item.append(element("dt", title), element("dd", value, tone));
    list.append(item);
  }
  return list;
}

function setupPanel(setup, open) {
  const panel = element("details", null, "setup");
  panel.open = open;
  const heading = element("summary");
  const title = element("span", null, "setup-title");
  title.append(element("span", `Setup ${setup.setup_type} · ${label(setup.direction)}${setup.countertrend ? " · Countertrend" : ""}`),
    badge(setup.status, setup.status));
  heading.append(title);
  const body = element("div", null, "setup-body");
  const ratio = setup.reward_risk_ratio;
  body.append(metrics([
    ["Reference close", money(setup.reference_price)],
    ["Reward / risk", Number.isFinite(ratio) ? `${ratio.toFixed(2)} : 1` : "—"],
    ["Entry zone", setup.entry_zone ? zone({low: setup.entry_zone[0], high: setup.entry_zone[1]}) : "—"],
    ["Invalidation", money(setup.invalidation_level)],
    ["Target 1", money(setup.target_1)],
    ["Target 2", money(setup.target_2)],
    ...(setup.breakout_level === null ? [] : [["Breakout level", money(setup.breakout_level)]])
  ]));
  const checks = element("ul", null, "checks");
  for (const [name, passed] of Object.entries(setup.confirmation_checks || {})) {
    const row = element("li");
    row.append(element("strong", passed ? "Passed" : "Pending", passed ? "passed" : ""), element("span", label(name)));
    checks.append(row);
  }
  body.append(checks);
  if (setup.status === "INVALIDATED" && setup.reason_codes?.length) {
    body.append(element("p", setup.reason_codes.map(label).join(" · "), "warning"));
  }
  if (setup.next_condition) body.append(element("p", setup.next_condition, "empty"));
  panel.append(heading, body);
  return panel;
}

function showDetail(row, target = detail) {
  target.replaceChildren();
  if (!row) return;
  const header = element("header", null, "detail-heading");
  const identity = element("div");
  identity.append(element("h2", row.symbol), element("p", row.category, "category"));
  header.append(identity, element("p", row.candle ? `4H close · ${stamp(row.candle)}` : "", "scan-time"));
  target.append(header);
  if (row.state !== "ok") target.append(element("p", label(row.state) +
    (row.candle ? ". Showing saved market context." : "."), "warning"));
  if (!row.context) return;
  const {daily, local, wyckoff, structure} = row.context;
  target.append(metrics([
    ["Daily bias", label(daily.bias), biasClass(daily.bias)],
    ["4H bias", label(local.bias), biasClass(local.bias)],
    ["200-day SMA", Number.isFinite(daily.slow_sma) ? money(daily.slow_sma) : "Unavailable"],
    ["Wyckoff phase", label(wyckoff.classification)],
    ...(target === symbolResult ? [
      ["50-day SMA", money(daily.fast_sma)],
      ["4H 10-bar SMA", money(local.fast_sma)],
      ["4H 30-bar SMA", money(local.slow_sma)],
      ["Daily ATR", money(daily.atr)],
      ["4H ATR", money(local.atr)],
      ["Daily relative volume", Number.isFinite(daily.relative_volume) ? `${daily.relative_volume.toFixed(2)}×` : "—"]
    ] : []),
    ["4H relative volume", Number.isFinite(row.context.volume?.relative_volume) ?
      `${row.context.volume.relative_volume.toFixed(2)}×` : "—"]
  ]));
  if (local.countertrend_rebound) target.append(element("p", "4H countertrend rebound", "empty"));
  if (row.state === "ok") {
    target.append(element("h3", "Setups", "section-title"));
    if (row.setups.length) row.setups.forEach((setup, i) => target.append(setupPanel(setup, i === 0)));
    else target.append(element("p", "No structural setup on this candle.", "empty"));
  }
  target.append(element("h3", "Support and resistance", "section-title"), metrics([
    ["Daily support", zone(structure.major_support)], ["Daily resistance", zone(structure.major_resistance)],
    ["4H support", zone(structure.immediate_support)], ["4H resistance", zone(structure.immediate_resistance)]
  ]));
}

function render() {
  const rows = snapshot.watchlist;
  selected = rows.find(row => row.symbol === selected)?.symbol ?? rows[0]?.symbol;
  const counts = rows.every(row => "data_current" in row)
    ? [
        ["data_current", "data-current"],
        ["history_ready", "history-ready"],
        ["insufficient_history", "insufficient history"],
        ["failed", "failed"]
      ].map(([key, title]) => `${rows.filter(row => row[key]).length} ${title}`).join(" · ")
    : `${rows.filter(row => row.state === "ok").length} of ${rows.length} symbols up to date`;
  const lastCandle = rows.map(row => row.candle).filter(Boolean).sort().at(-1);
  const provider = snapshot.provider === "schwab" ? "Schwab" : "CSV";
  document.querySelector("#snapshot").textContent = `${provider} · ${counts}` +
    (lastCandle ? ` · Latest saved 4H close ${stamp(lastCandle)}` : "");
  document.querySelector("#symbol-count").textContent = `${rows.length} symbols`;
  table.replaceChildren();
  for (const row of rows) {
    const active = row.symbol === selected;
    const tr = element("tr", null, active ? "selected" : "");
    const symbol = element("td");
    const button = element("button", row.symbol, "ticker");
    button.type = "button";
    button.dataset.symbol = row.symbol;
    button.setAttribute("aria-pressed", String(active));
    button.append(element("span", row.category, "category"));
    button.addEventListener("click", () => {
      selected = row.symbol;
      for (const ticker of table.querySelectorAll("button")) {
        const chosen = ticker.dataset.symbol === selected;
        ticker.setAttribute("aria-pressed", String(chosen));
        ticker.closest("tr").classList.toggle("selected", chosen);
      }
      showDetail(row);
      if (window.matchMedia("(max-width: 900px)").matches) {
        detail.scrollIntoView({block: "start"});
      }
    });
    symbol.append(button);
    const daily = row.context?.daily.bias;
    const fourHour = row.context?.local.bias;
    const statuses = element("td");
    const badges = element("div", null, "badges");
    if (row.state !== "ok") badges.append(badge(row.state.split(" (")[0].toUpperCase(), "stale"));
    else if (!row.setups.length) badges.append(element("span", "None", "muted"));
    else for (const setup of row.setups) badges.append(badge(`${setup.setup_type} ${setup.status}`, setup.status));
    statuses.append(badges);
    tr.append(symbol, element("td", daily ? label(daily) : "—", biasClass(daily)),
      element("td", fourHour ? label(fourHour) : "—", biasClass(fourHour)), statuses);
    table.append(tr);
  }
  showDetail(rows.find(row => row.symbol === selected));
}

function suspendResults(state) {
  if (!snapshot) return;
  snapshot.watchlist = snapshot.watchlist.map(row => ({...row, state, setups: [],
    data_current: false, history_ready: false, insufficient_history: false, failed: false}));
  render();
}

function renderOnDemand(connected = true) {
  const job = snapshot?.on_demand;
  const busy = snapshot?.job.running || job?.running || symbolSubmitting;
  symbolButton.disabled = !connected || !job || busy;
  clearSymbol.disabled = symbolSubmitting || job?.running || (!symbolError && (!job?.id || job.id === clearedId));
  const visible = connected && !symbolSubmitting && job?.id && job.id !== clearedId;
  const row = visible && !job.running ? job.result : null;
  let message = symbolError;
  if (!connected) message = "Dashboard connection interrupted. Retrying…";
  else if (symbolSubmitting) message = "Requesting history…";
  else if (visible && job.running) message = `Scanning ${job.symbol} with ${snapshot.provider === "schwab" ? "Schwab" : "CSV"}…`;
  else if (!message && visible && job.completed_at) message = `Completed ${stamp(job.completed_at)}`;
  symbolStatus.textContent = message;
  const displayKey = JSON.stringify(row);
  if (displayKey !== symbolDisplayKey) {
    symbolDisplayKey = displayKey;
    showDetail(row, symbolResult);
  }
}

async function refresh() {
  clearTimeout(timer);
  try {
    const response = await fetch("/api/results");
    if (!response.ok) throw new Error("Results unavailable");
    const updated = await response.json();
    if (JSON.stringify(updated.watchlist) !== JSON.stringify(snapshot?.watchlist)) {
      snapshot = updated;
      render();
    } else {
      snapshot = updated;
    }
    scanButton.disabled = snapshot.job.running || snapshot.on_demand?.running || symbolSubmitting;
    renderOnDemand();
    scanButton.textContent = snapshot.job.running ? "Scanning…" : "Run scan";
    notice.textContent = snapshot.job.running ? "Checking completed candles…" : snapshot.job.message || "";
    timer = setTimeout(refresh, snapshot.job.running || snapshot.on_demand?.running ? 1500 : 30000);
  } catch {
    suspendResults("Dashboard connection interrupted");
    renderOnDemand(false);
    notice.textContent = "Dashboard connection interrupted. Retrying…";
    scanButton.disabled = true;
    timer = setTimeout(refresh, 3000);
  }
}

scanButton.addEventListener("click", async () => {
  clearTimeout(timer);
  scanButton.disabled = true;
  scanButton.textContent = "Scanning…";
  symbolButton.disabled = true;
  suspendResults("Scan in progress");
  try {
    const response = await fetch("/api/scan", {method: "POST", headers: {"X-Pluto-Token": snapshot.token}});
    if (!response.ok) throw new Error((await response.json()).error || "Could not start a scan.");
    await refresh();
  } catch (error) {
    await refresh();
    notice.textContent = error.message;
  }
});

symbolForm.addEventListener("submit", async event => {
  event.preventDefault();
  if (symbolButton.disabled) return;
  tickerInput.value = tickerInput.value.trim().toUpperCase();
  if (!/^[A-Z0-9]+(?:[./-][A-Z0-9]+)*$/.test(tickerInput.value)) {
    symbolError = "Enter a valid Schwab equity or ETF ticker.";
    renderOnDemand();
    return;
  }
  clearTimeout(timer);
  symbolSubmitting = true;
  clearedId = snapshot?.on_demand?.id;
  symbolError = "";
  scanButton.disabled = true;
  renderOnDemand();
  try {
    const response = await fetch("/api/on-demand", {
      method: "POST",
      headers: {"X-Pluto-Token": snapshot.token, "Content-Type": "application/json"},
      body: JSON.stringify({symbol: tickerInput.value})
    });
    if (!response.ok) throw new Error((await response.json()).error || "Could not start the symbol scan.");
  } catch (error) {
    symbolError = error.message;
  } finally {
    symbolSubmitting = false;
    await refresh();
  }
});

clearSymbol.addEventListener("click", () => {
  clearedId = snapshot?.on_demand?.id;
  symbolError = "";
  tickerInput.value = "";
  renderOnDemand();
  tickerInput.focus();
});

refresh();
