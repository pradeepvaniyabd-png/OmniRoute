// Strategy Lab: backtest the live strategy on history, stress-test it (Monte Carlo) and check go-live readiness.

import { api, qs } from "../api.js";
import { MiniChart, chartsAvailable, toChartTime } from "../chart.js";
import { fmtDate, fmtDateTime, fmtDuration, fmtMoney, fmtNum, fmtPct, fmtPrice, tone } from "../format.js";
import { digitsOf } from "../store.js";
import {
  DataTable, badge, card, confirmDialog, dirBadge, downloadFile, emptyState, errorState, field, gradeBadge, h, icon, kpi,
  numberInput, progress, replace, searchInput, selectInput, setText, statusBadge, tabs, toCSV, toast, toastError, toggleSwitch,
} from "../ui.js";

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const FORM_KEY = "qst.lab.form.v1";
const STATUS_ICON = { pass: "checkCircle", warn: "alert", fail: "xCircle", todo: "clock" };
const STATUS_TONE = { pass: "up", warn: "warn", fail: "down", todo: "" };
const SETUP_SHORT = { sweep_mss_fvg: "Sweep → MSS → FVG", order_block: "Order Block", time_candle_breakout: "Time-Candle" };
const PAGE_SIZE = 25;
const MAX_UPLOAD = 64 * 1024 * 1024;
const ADVANCED = [
  ["tp1_rr", "TP1 (R)", { step: 0.1, min: 0.1, max: 20 }], ["tp2_rr", "TP2 (R)", { step: 0.1, min: 0.2, max: 50 }],
  ["tp1_close_percent", "TP1 close", { step: 5, min: 0, max: 100, suffix: "%" }],
  ["breakeven_trigger_r", "Breakeven at", { step: 0.1, min: 0, max: 50, suffix: "R" }],
  ["trailing_start_r", "Trail from", { step: 0.1, min: 0, max: 50, suffix: "R" }],
  ["trailing_atr_mult", "Trail ATR ×", { step: 0.1, min: 0.1, max: 20 }],
  ["max_daily_loss_percent", "Daily loss limit", { step: 0.5, min: 0.1, max: 100, suffix: "%" }],
  ["max_positions_per_symbol", "Max per symbol", { step: 1, min: 1, max: 100 }],
  ["max_open_positions", "Max open", { step: 1, min: 1, max: 100 }],
  ["max_trades_per_day", "Trades / day", { step: 1, min: 1, max: 1000 }],
  ["loss_cooldown_minutes", "Loss cool-down", { step: 5, min: 0, max: 100000, suffix: "min" }],
  ["spread_points", "Spread", { step: 1, min: 0, max: 1000000, suffix: "pts" }],
  ["slippage_points", "Slippage", { step: 1, min: 0, max: 100000, suffix: "pts" }],
  ["commission_per_lot", "Commission / lot", { step: 0.5, min: 0, max: 1000, prefix: "$" }],
  ["monte_carlo_runs", "Monte Carlo runs", { step: 100, min: 0, max: 20000 }],
  ["csv_utc_offset_hours", "CSV time offset", { step: 1, min: -14, max: 14, suffix: "h" }],
];

let active = null;

export function update(params) {
  active?.openFromParams(params);
}

export function unmount() {
  active = null;
}

export async function mount(root, { scope, params }) {
  let sources = null;
  let runs = [];
  let running = null;
  let selected = null;
  let tradeQuery = "";
  let tradePage = 0;
  let breakdownTab = "grade";
  let wasRunning = null;
  let idleTicks = 0;
  const charts = {};
  scope.add(() => Object.values(charts).forEach((c) => c?.destroy()));

  // ------------------------------------------------------------ form --
  const form = loadForm();
  const symbolSel = h("select", { class: "select", id: "lab-symbol" });
  const sourceSel = h("select", { class: "select", id: "lab-source" });
  const customSource = h("input", { class: "input mono", placeholder: "binance:ETHUSDT · yahoo:GC=F · mt5:XAUUSDm", spellcheck: "false", autocomplete: "off" });
  const customWrap = h("div", { hidden: true }, field("Custom source", customSource, { hint: "csv:<file> · mt5[:symbol] · binance:<pair> · yahoo:<ticker> · synthetic[:seed]" }));
  const startInput = h("input", { class: "input", type: "date", id: "lab-start" });
  const endInput = h("input", { class: "input", type: "date", id: "lab-end" });
  const balanceInput = numberInput({ step: 100, min: 100, prefix: "$", onInput: (v) => { form.starting_balance = v; saveForm(form); } });
  const riskInput = numberInput({ step: 0.05, min: 0.01, max: 10, suffix: "%", onInput: (v) => { form.risk_percent = v; saveForm(form); } });
  const scoreInput = numberInput({ step: 0.1, min: 0, max: 10, onInput: (v) => { form.min_score = v; saveForm(form); } });
  const killzoneSwitch = toggleSwitch({ label: "Killzones only", onChange: (v) => { form.require_killzone = v; saveForm(form); } });
  const hedgeSwitch = toggleSwitch({ label: "Allow hedging", onChange: (v) => { form.allow_hedging = v; saveForm(form); } });
  const trailSel = selectInput([{ value: "atr", label: "ATR trail" }, { value: "points", label: "Fixed points" }, { value: "structure", label: "Swing structure" }],
    form.trailing_mode || "atr", (v) => { form.trailing_mode = v; saveForm(form); });
  const setupBox = h("div", { class: "stack", style: { gap: "6px" } });
  const advancedInputs = {};
  const advancedGrid = h("div", { class: "fields lab-adv" }, ADVANCED.map(([key, label, opts]) => {
    const control = numberInput({ ...opts, onInput: (v) => { form[key] = v; saveForm(form); } });
    advancedInputs[key] = control.input || control;
    return field(label, control);
  }), field("Trailing", trailSel), h("div", { class: "field lab-switch" }, hedgeSwitch));
  const advanced = h("details", { class: "lab-details" }, h("summary", null, icon("sliders", 14), "Advanced — exits, limits & costs"), advancedGrid);
  const runBtn = h("button", { class: "btn btn-primary btn-block", id: "lab-run", onClick: startRun }, icon("play", 15), "Run backtest");
  const fileInput = h("input", { type: "file", accept: ".csv,.txt,text/csv", hidden: true });
  const importBtn = h("button", { class: "btn btn-sm", onClick: () => fileInput.click() }, icon("download", 14), "Import CSV");
  const refreshBtn = h("button", { class: "btn btn-sm", onClick: () => refreshAll(true) }, icon("refresh", 14), "Refresh");
  scope.listen(fileInput, "change", () => uploadFile(fileInput.files?.[0]));
  scope.listen(symbolSel, "change", () => { form.symbol = symbolSel.value; saveForm(form); renderSources(); });
  scope.listen(sourceSel, "change", () => { form.source = sourceSel.value; saveForm(form); syncSource(true); });
  scope.listen(customSource, "input", () => { form.custom_source = customSource.value.trim(); saveForm(form); });
  scope.listen(startInput, "change", () => { form.start = startInput.value; saveForm(form); });
  scope.listen(endInput, "change", () => { form.end = endInput.value; saveForm(form); });

  const formCard = card({ title: "New backtest", iconName: "play", sub: "Replays the live engine: same signals, gates, sizing and trade management",
    body: h("div", { class: "stack", style: { gap: "12px" } },
      h("div", { class: "fields" }, field("Symbol", symbolSel), field("Data", sourceSel)), customWrap,
      h("div", { class: "fields" }, field("From", startInput), field("To", endInput)),
      h("div", { class: "fields" }, field("Starting balance", balanceInput), field("Risk per trade", riskInput)),
      field("Setups", setupBox),
      h("div", { class: "fields" }, field("Min score", scoreInput, { hint: "Lower-scored setups are rejected" }), h("div", { class: "field lab-switch" }, killzoneSwitch)),
      advanced, runBtn,
      h("div", { class: "small dim" }, "Signals are scanned on all CPU cores; repeat runs with new risk settings reuse the scan.")) });

  // ------------------------------------------------------- run panel --
  const runPanel = h("div");
  const runCard = card({ title: "Backtest", iconName: "activity", body: runPanel });

  // ---------------------------------------------------------- results --
  const resultsEl = h("div", { class: "stack", id: "lab-results" });
  const k = {
    net: kpi({ label: "Net profit", iconName: "wallet", toneName: "up" }),
    win: kpi({ label: "Win rate", iconName: "target", toneName: "brand" }),
    pf: kpi({ label: "Profit factor", iconName: "scale", toneName: "violet" }),
    exp: kpi({ label: "Expectancy", iconName: "sigma", toneName: "info" }),
    dd: kpi({ label: "Max drawdown", iconName: "trendDown", toneName: "down" }),
    trades: kpi({ label: "Trades", iconName: "layers", toneName: "warn" }),
  };
  const equityBox = h("div", { class: "chart-area" });
  const ddBox = h("div", { class: "chart-area xs" });
  const statList = h("div", { class: "stat-list" });
  const mcBody = h("div");
  const heatmap = h("div", { class: "table-wrap" });
  const funnelBody = h("div");
  const notesBody = h("div");
  const breakdown = breakdownTable();
  const breakdownTabs = tabs([{ id: "grade", label: "Grade" }, { id: "setup", label: "Setup" }, { id: "exit", label: "Exit" }, { id: "session", label: "Killzone" }],
    breakdownTab, (id) => { breakdownTab = id; renderBreakdown(); });
  const tradeTable = new DataTable({
    rowKey: (r) => r.id, empty: "No trades in this run.", sortBy: "opened_at",
    columns: [
      { key: "opened_at", label: "Opened", render: (r) => h("span", { class: "small nowrap" }, fmtDateTime(r.opened_at)) },
      { key: "direction", label: "Side", render: (r) => dirBadge(r.direction) },
      { key: "setup", label: "Setup", render: (r) => h("span", { class: "small" }, SETUP_SHORT[r.setup] || r.setup) },
      { key: "grade", label: "Grade", render: (r) => gradeBadge(r.grade) },
      { key: "fill_price", label: "Entry", align: "right", render: (r) => h("span", { class: "num" }, fmtPrice(r.fill_price, digitsOf(r.symbol))) },
      { key: "sl_initial", label: "SL", align: "right", render: (r) => h("span", { class: "num dim" }, fmtPrice(r.sl_initial, digitsOf(r.symbol))) },
      { key: "exit_price", label: "Exit", align: "right", render: (r) => h("span", { class: "num" }, fmtPrice(r.exit_price, digitsOf(r.symbol))) },
      { key: "close_reason", label: "Exit reason", render: (r) => statusBadge(r.close_reason) },
      { key: "r_multiple", label: "R", align: "right", render: (r) => h("span", { class: `num ${tone(r.r_multiple)}` }, r.r_multiple === null ? "—" : `${fmtNum(r.r_multiple, 2, { sign: true })}R`) },
      { key: "pnl", label: "P&L", align: "right", render: (r) => h("span", { class: `num strong ${tone(r.pnl)}` }, fmtMoney(r.pnl, { sign: true })) },
      { key: "mfe_r", label: "MFE / MAE", align: "right", sortValue: (r) => r.mfe_r, render: (r) => h("span", { class: "num small dim" }, `${fmtNum(r.mfe_r, 1)} / ${fmtNum(r.mae_r, 1)}`) },
      { key: "bars_held", label: "Held", align: "right", render: (r) => h("span", { class: "small dim" }, fmtDuration(heldMinutes(r))) },
    ],
  });
  const tradeSearch = searchInput({ placeholder: "Filter by side, setup, grade, reason…", onInput: (v) => { tradeQuery = v.toLowerCase(); tradePage = 0; renderTrades(); } });
  const pagerInfo = h("span");
  const prevBtn = h("button", { class: "btn btn-xs", onClick: () => { tradePage = Math.max(0, tradePage - 1); renderTrades(); } }, icon("chevronLeft", 13), "Prev");
  const nextBtn = h("button", { class: "btn btn-xs", onClick: () => { tradePage += 1; renderTrades(); } }, "Next", icon("chevronRight", 13));
  const exportBtn = h("button", { class: "btn btn-sm", onClick: exportTrades }, icon("download", 14), "Export CSV");

  // ---------------------------------------------------- history/ready --
  const runsTable = new DataTable({
    rowKey: (r) => r.id, empty: "No backtests yet — run your first one above.", sortBy: "id",
    onRowClick: (r) => open(r.id), rowClass: (r) => (selected?.id === r.id ? "selected" : ""),
    columns: [
      { key: "id", label: "#", render: (r) => h("span", { class: "num dim" }, `#${r.id}`) },
      { key: "created_at", label: "Run", render: (r) => h("span", { class: "small nowrap" }, fmtDateTime(r.created_at)) },
      { key: "symbol", label: "Symbol", render: (r) => h("span", { class: "strong" }, r.symbol) },
      { key: "source", label: "Data", render: (r) => h("span", { class: "small ellipsis lab-src", title: r.source }, sourceLabel(r.source)) },
      { key: "start_at", label: "Period", render: (r) => h("span", { class: "small nowrap" }, `${fmtDate(r.start_at, { year: true })} → ${fmtDate(shiftDay(r.end_at, -1), { year: true })}`) },
      { key: "trades", label: "Trades", align: "right", sortValue: (r) => r.summary?.trades ?? -1, render: (r) => h("span", { class: "num" }, r.summary ? String(r.summary.trades) : "—") },
      { key: "net", label: "Net", align: "right", sortValue: (r) => r.summary?.net_profit ?? 0, render: (r) => r.summary ? h("span", { class: `num strong ${tone(r.summary.net_profit)}` }, fmtMoney(r.summary.net_profit, { sign: true, compact: true })) : h("span", { class: "dim" }, "—") },
      { key: "pf", label: "PF", align: "right", sortValue: (r) => r.summary?.profit_factor ?? 0, render: (r) => h("span", { class: "num" }, r.summary ? pfText(r.summary.profit_factor, r.summary.trades) : "—") },
      { key: "dd", label: "Max DD", align: "right", sortValue: (r) => r.summary?.max_dd_pct ?? 0, render: (r) => h("span", { class: "num" }, r.summary ? fmtPct(r.summary.max_dd_pct, 1, { sign: false }) : "—") },
      { key: "status", label: "Status", render: (r) => r.progress ? badge(`${fmtNum(r.progress.pct, 0)}%`, "warn", { sm: true }) : statusBadge(r.status) },
      { key: "actions", label: "", sort: false, align: "right", render: (r) => h("button", { class: "btn btn-xs btn-ghost btn-icon", title: "Delete run", onClick: (e) => { e.stopPropagation(); removeRun(r); } }, icon("trash", 13)) },
    ],
  });
  const readyBody = h("div", { id: "lab-readiness" });

  root.append(h("div", { class: "stack" },
    h("div", { class: "page-head" }, h("div", null, h("h2", null, "Strategy Lab"),
      h("p", null, "Backtest the exact live rules on history, stress-test the results and see if you are ready to go live.")),
    h("div", { class: "toolbar" }, importBtn, refreshBtn, fileInput)),
    h("div", { class: "grid" }, h("div", { class: "span-4" }, formCard),
      h("div", { class: "span-8 stack" }, runCard,
        card({ title: "Go-live readiness", iconName: "shieldCheck", sub: "Real-data backtest + forward test + risk checks", body: readyBody }))),
    resultsEl,
    card({ title: "Run history", iconName: "book", sub: "Click a run to open it · the newest 200 runs are kept", body: runsTable.el, flush: true })));

  active = { openFromParams: (p) => { const id = Number(p.get("run")); if (id) open(id, { push: false }); } };

  // ----------------------------------------------------------- render --
  function renderSources() {
    if (!sources) return;
    const symbols = sources.symbols.length ? sources.symbols : [sources.symbol];
    if (!symbols.includes(form.symbol)) form.symbol = symbols[0];
    replace(symbolSel, symbols.map((s) => h("option", { value: s, selected: s === form.symbol }, s)));
    const options = sourceOptions(sources, form.symbol);
    const values = options.filter((o) => !o.disabled).map((o) => o.value);
    if (!values.includes(form.source)) form.source = values.includes(sources.default_source) && form.symbol === sources.symbol ? sources.default_source : defaultFor(options);
    replace(sourceSel, options.map((o) => h("option", { value: o.value, selected: o.value === form.source, disabled: o.disabled || null }, o.label)));
    syncSource(false);
    const d = sources.defaults;
    setValue(balanceInput, form.starting_balance ?? d.starting_balance);
    setValue(riskInput, form.risk_percent ?? d.risk_percent);
    setValue(scoreInput, form.min_score ?? d.min_score);
    killzoneSwitch.set(form.require_killzone ?? d.require_killzone);
    hedgeSwitch.set(form.allow_hedging ?? d.allow_hedging);
    trailSel.value = form.trailing_mode || d.trailing_mode;
    for (const [key] of ADVANCED) {
      const fallback = key === "spread_points" ? d.spread_points?.[form.symbol] : d[key];
      advancedInputs[key].placeholder = fallback === undefined || fallback === null ? "" : String(fallback);
      advancedInputs[key].value = form[key] ?? "";
    }
    const chosen = new Set(form.setups || sources.setups.filter((s) => s.enabled).map((s) => s.code));
    replace(setupBox, sources.setups.map((s) => {
      const input = h("input", { type: "checkbox", checked: chosen.has(s.code) });
      input.addEventListener("change", () => {
        const now = new Set(form.setups || sources.setups.filter((x) => x.enabled).map((x) => x.code));
        if (input.checked) now.add(s.code); else now.delete(s.code);
        form.setups = [...now];
        saveForm(form);
      });
      return h("label", { class: "checkbox" }, input, h("span", null, s.name));
    }));
    if (!form.start || !form.end) applyDefaultDates();
    startInput.value = form.start;
    endInput.value = form.end;
  }

  function syncSource(adjustDates) {
    const custom = form.source === "__custom";
    customWrap.hidden = !custom;
    customSource.value = form.custom_source || "";
    if (adjustDates && /^yahoo:/i.test(currentSource())) {
      const maxDays = (sources?.yahoo_max_days || 59) - 2;
      const earliest = isoDate(Date.now() - maxDays * 86400000);
      if (!form.start || form.start < earliest) { form.start = earliest; startInput.value = earliest; saveForm(form); }
    }
  }

  function applyDefaultDates() {
    const today = Date.now();
    form.end = isoDate(today - 86400000);
    const yahoo = /^yahoo:/i.test(currentSource());
    form.start = isoDate(today - (yahoo ? (sources?.yahoo_max_days || 59) - 2 : 92) * 86400000);
    saveForm(form);
  }

  function currentSource() {
    return form.source === "__custom" ? (form.custom_source || "").trim() : form.source;
  }

  function renderRunPanel() {
    if (running) {
      const bar = progress(running.pct, "brand", { lg: true });
      const cancelBtn = h("button", { class: "btn btn-sm btn-danger", disabled: running.cancelling || null, onClick: cancelRun }, icon("x", 14), running.cancelling ? "Cancelling…" : "Cancel");
      setRunTitle(`Backtest #${running.id} running`);
      replace(runPanel, h("div", { class: "stack lab-running", style: { gap: "12px" } },
        h("div", { class: "row-between" }, h("div", null, h("div", { class: "strong" }, `${running.symbol} · ${sourceLabel(running.source)}`),
          h("div", { class: "small dim" }, running.message)), h("div", { class: "num lab-pct" }, `${fmtNum(running.pct, 0)}%`)),
        bar,
        h("div", { class: "row-between small dim" }, h("span", null, `Phase: ${running.phase} · elapsed ${fmtSeconds(running.elapsed_s)}`),
          h("span", null, running.eta_s ? `about ${fmtSeconds(running.eta_s)} left` : "estimating…")),
        h("div", { class: "row-wrap" }, cancelBtn, h("span", { class: "small dim" }, "You can leave this page — the run continues on the server."))));
      runBtn.disabled = true;
      return;
    }
    runBtn.disabled = false;
    setRunTitle(selected ? `Backtest #${selected.id}` : "Backtest");
    if (!selected) {
      replace(runPanel, emptyState({ iconName: "activity", title: runs.length ? "Select a run below" : "No backtests yet",
        text: "Pick the data, dates and risk on the left and press Run. Use MT5 or imported CSV history for a real test — synthetic data is only a demo." }));
      return;
    }
    const s = selected.summary || {};
    const p = selected.params || {};
    const status = selected.status;
    const reuse = h("button", { class: "btn btn-sm", onClick: () => reuseSettings(selected) }, icon("copy", 14), "Use these settings");
    const del = h("button", { class: "btn btn-sm btn-ghost", onClick: () => removeRun(selected) }, icon("trash", 14), "Delete");
    const chips = [
      ["Risk", `${fmtNum(p.risk_percent, 2)}%`], ["TP1 / TP2", `${fmtNum(p.tp1_rr, 1)}R / ${fmtNum(p.tp2_rr, 1)}R`],
      ["Min score", fmtNum(p.min_score, 1)], ["Killzones", p.require_killzone ? "on" : "off"],
      ["Spread", `${fmtNum(p.spread_points, 0)} pts`], ["Slippage", `${fmtNum(p.slippage_points, 0)} pts`],
      ["Commission", fmtMoney(p.commission_per_lot)], ["Setups", (p.setups || []).map((c) => SETUP_SHORT[c] || c).join(", ")],
    ];
    replace(runPanel, h("div", { class: "stack", style: { gap: "12px" } },
      h("div", { class: "row-between" }, h("div", null,
        h("div", { class: "row-wrap" }, h("span", { class: "strong lab-title" }, `${selected.symbol} · ${sourceLabel(selected.source)}`), statusBadge(status), s.synthetic ? badge("SYNTHETIC", "warn", { sm: true }) : null),
        h("div", { class: "small dim mt-4" }, `${fmtDate(selected.start_at, { year: true })} → ${fmtDate(shiftDay(selected.end_at, -1), { year: true })} · started ${fmtDateTime(selected.created_at)}`
          + (selected.result?.timing ? ` · ${fmtSeconds(selected.result.timing.total_s)} on ${selected.result.timing.workers} core${selected.result.timing.workers > 1 ? "s" : ""}` : ""))),
      h("div", { class: "row-wrap" }, reuse, del)),
      status === "FAILED" || status === "CANCELLED" ? h("div", { class: `info-box ${status === "FAILED" ? "danger" : "warn"}` }, icon("alert", 16), h("div", null, selected.error || status)) : null,
      h("div", { class: "lab-chips" }, chips.map(([label, value]) => h("div", { class: "lab-chip" }, h("span", { class: "dim" }, label), h("b", null, value))))));
  }

  function setRunTitle(text) {
    replace(runCard.querySelector(".card-title"), icon("activity", 16), text);
  }

  function renderResults() {
    const result = selected?.status === "DONE" ? selected.result : null;
    if (!result) {
      Object.keys(charts).forEach((key) => { charts[key]?.destroy(); charts[key] = null; });
      replace(resultsEl);
      return;
    }
    const st = result.stats;
    k.net.set({ value: fmtMoney(st.net_profit, { sign: true }), valueTone: tone(st.net_profit), sub: `${fmtPct(st.return_pct)} · final ${fmtMoney(st.final_equity, { digits: 0 })}` });
    k.win.set({ value: `${fmtNum(st.win_rate, 1)}%`, sub: `${st.wins} won · ${st.losses} lost${st.breakeven ? ` · ${st.breakeven} flat` : ""}` });
    k.pf.set({ value: pfText(st.profit_factor, st.total_trades), sub: `gross ${fmtMoney(st.gross_profit, { compact: true })} / ${fmtMoney(-st.gross_loss, { compact: true })}` });
    k.exp.set({ value: `${fmtNum(st.avg_r, 2, { sign: true })}R`, valueTone: tone(st.avg_r), sub: `${fmtMoney(st.expectancy, { sign: true })} per trade · median ${fmtNum(st.median_r, 2, { sign: true })}R` });
    k.dd.set({ value: fmtPct(st.max_dd_pct, 2, { sign: false }), sub: st.breaker_days ? `${st.breaker_days} circuit-breaker day${st.breaker_days > 1 ? "s" : ""}` : "no circuit-breaker days" });
    k.trades.set({ value: String(st.total_trades), sub: st.trades_per_week !== null ? `${fmtNum(st.trades_per_week, 1)} per week · ${fmtNum(st.exposure_pct, 0)}% in market` : "" });
    replace(resultsEl,
      h("div", { class: "kpis k6" }, Object.values(k)),
      h("div", { class: "grid" },
        h("div", { class: "span-8" }, card({ title: "Equity curve", iconName: "analytics", sub: "Equity after every candle (dashed: balance) and the underwater drawdown", body: [equityBox, h("div", { class: "mt-8" }, ddBox)] })),
        h("div", { class: "span-4" }, card({ title: "Statistics", iconName: "sigma", body: statList }))),
      h("div", { class: "grid" },
        h("div", { class: "span-6" }, card({ title: "Monte Carlo stress test", iconName: "spiral", sub: "1,000 reshuffled trade sequences — how bad could it get?", body: mcBody })),
        h("div", { class: "span-6" }, card({ title: "Breakdown", iconName: "layers", actions: breakdownTabs, body: breakdown.el, flush: true }))),
      card({ title: "Monthly returns", iconName: "grid", sub: "Return % vs the balance at the start of each month", body: heatmap }),
      h("div", { class: "grid" },
        h("div", { class: "span-6" }, card({ title: "Signal funnel", iconName: "filter", sub: "What happened to every setup the engine found", body: funnelBody })),
        h("div", { class: "span-6" }, card({ title: "Assumptions & notes", iconName: "info", body: notesBody }))),
      card({ title: "Trades", iconName: "book", sub: "Every simulated trade (worst-case intrabar path)", actions: h("div", { class: "row-wrap" }, tradeSearch, exportBtn), flush: true,
        body: [tradeTable.el, h("div", { class: "pager" }, pagerInfo, h("div", { class: "row" }, prevBtn, nextBtn))] }));
    renderStats(result);
    drawEquity(result);
    renderMonteCarlo(result.monte_carlo);
    renderBreakdown();
    drawHeatmap(result.monthly || []);
    renderFunnel(result.funnel);
    renderNotes(result);
    tradePage = 0;
    renderTrades();
  }

  function renderStats(result) {
    const st = result.stats;
    const rows = [
      ["Sharpe", st.sharpe === null ? "—" : fmtNum(st.sharpe, 2)], ["Sortino", st.sortino === null ? "—" : fmtNum(st.sortino, 2)],
      ["CAGR", st.cagr_pct === null ? "—" : fmtPct(st.cagr_pct, 1)], ["Return", fmtPct(st.return_pct, 2)],
      ["Avg win", fmtMoney(st.avg_win)], ["Avg loss", fmtMoney(st.avg_loss)],
      ["Best trade", fmtMoney(st.best_trade, { sign: true })], ["Worst trade", fmtMoney(st.worst_trade, { sign: true })],
      ["Win streak", String(st.max_consecutive_wins ?? "—")], ["Loss streak", String(st.max_consecutive_losses ?? "—")],
      ["Avg hold", fmtDuration(st.avg_minutes)], ["Exposure", `${fmtNum(st.exposure_pct, 1)}%`],
      ["Long", `${result.long.trades} · ${fmtNum(result.long.win_rate, 0)}% · ${fmtMoney(result.long.pnl, { sign: true, compact: true })}`],
      ["Short", `${result.short.trades} · ${fmtNum(result.short.win_rate, 0)}% · ${fmtMoney(result.short.pnl, { sign: true, compact: true })}`],
    ];
    replace(statList, rows.map(([label, value]) => h("div", { class: "stat" }, h("span", { class: "stat-label" }, label), h("span", { class: "stat-value" }, value))));
  }

  function chartSlot(key, box, factory) {
    if (!chartsAvailable()) { replace(box, errorState("Chart library failed to load.")); return null; }
    if (!charts[key]) { box.replaceChildren(); charts[key] = factory(box); }
    return charts[key];
  }

  function dropChart(key, box, empty) {
    charts[key]?.destroy();
    charts[key] = null;
    replace(box, empty);
  }

  function series(points, key) {
    const out = [];
    for (const p of points) {
      const time = toChartTime(p.ts);
      const value = p[key];
      if (time === null || value === null || value === undefined) continue;
      if (out.length && time <= out[out.length - 1].time) out[out.length - 1] = { time: out[out.length - 1].time, value };
      else out.push({ time, value });
    }
    return out;
  }

  function drawEquity(result) {
    const pts = result.equity || [];
    if (pts.length < 2) {
      dropChart("equity", equityBox, emptyState({ iconName: "analytics", title: "Not enough candles to draw a curve" }));
      dropChart("dd", ddBox, h("div"));
      return;
    }
    const chart = chartSlot("equity", equityBox, (box) => new MiniChart(box, { valueFormatter: (v) => fmtMoney(v, { digits: 0 }) }));
    if (chart) {
      chart.clear();
      chart.add("area", series(pts, "equity"), { color: pts.at(-1).equity >= pts[0].equity ? "up" : "down" });
      chart.add("line", series(pts, "balance"), { color: "brand", dashed: true, width: 1 });
      chart.fit();
    }
    const dd = chartSlot("dd", ddBox, (box) => new MiniChart(box, { valueFormatter: (v) => `${fmtNum(v, 1)}%`, rightScale: true }));
    if (dd) {
      dd.clear();
      dd.add("area", series(result.drawdown || [], "dd_pct"), { color: "down", lastValue: false });
      dd.fit();
    }
  }

  function renderMonteCarlo(mc) {
    if (!mc?.available) { replace(mcBody, emptyState({ iconName: "spiral", title: "Monte Carlo unavailable", text: mc?.reason || "" })); return; }
    const row = (label, d, fmt) => h("tr", null, h("td", { class: "small" }, label), ["p5", "p25", "p50", "p75", "p95"].map((q) => h("td", { class: "num right" }, fmt(d[q]))));
    const table = h("table", { class: "table lab-mc-table" },
      h("thead", null, h("tr", null, h("th", null, ""), ["5%", "25%", "Median", "75%", "95%"].map((q) => h("th", { class: "right" }, q)))),
      h("tbody", null, row("Final return", mc.final_return_pct, (v) => h("span", { class: tone(v) }, fmtPct(v, 1))),
        row("Max drawdown", mc.max_drawdown_pct, (v) => fmtPct(v, 1, { sign: false }))));
    const maxCount = Math.max(1, ...mc.histogram.map((b) => b.count));
    const hist = h("div", { class: "lab-hist" }, mc.histogram.map((b) => {
      const bar = h("div", { class: `lab-hist-bar ${b.to <= 0 ? "neg" : b.from < 0 ? "mixed" : ""}`, title: `${fmtPct(b.from, 1)} … ${fmtPct(b.to, 1)}: ${b.count} runs` });
      bar.style.height = `${Math.max(2, (b.count / maxCount) * 100)}%`;
      return bar;
    }));
    const probs = Object.entries(mc.prob_drawdown_over || {}).map(([level, pct]) => h("div", { class: "lab-chip" }, h("span", { class: "dim" }, `DD ≥ ${level}%`), h("b", { class: pct > 25 ? "down" : pct > 10 ? "warn" : "" }, `${fmtNum(pct, 1)}%`)));
    replace(mcBody, h("div", { class: "stack", style: { gap: "12px" } },
      h("div", { class: "lab-chips" },
        h("div", { class: "lab-chip" }, h("span", { class: "dim" }, "Profitable runs"), h("b", { class: mc.prob_profit >= 75 ? "up" : mc.prob_profit >= 60 ? "warn" : "down" }, `${fmtNum(mc.prob_profit, 1)}%`)),
        h("div", { class: "lab-chip" }, h("span", { class: "dim" }, "Losing streak (95%)"), h("b", null, String(mc.losing_streak.p95))), probs),
      h("div", { class: "table-wrap" }, table),
      h("div", null, h("div", { class: "tiny dim upper mb-4" }, `Distribution of final return · ${mc.runs.toLocaleString()} runs of ${mc.trades} trades at ${fmtNum(mc.risk_percent, 2)}% risk`), hist,
        h("div", { class: "row-between tiny dim" }, h("span", null, fmtPct(mc.histogram[0].from, 0)), h("span", null, fmtPct(mc.histogram.at(-1).to, 0))))));
  }

  function renderBreakdown() {
    const result = selected?.result;
    if (!result) return;
    const rows = { grade: result.by_grade, setup: result.by_setup, exit: result.by_exit, session: result.by_session }[breakdownTab] || [];
    breakdown.update(rows.map((r) => ({ ...r, key: String(r.key) })));
  }

  function drawHeatmap(monthly) {
    if (!monthly.length) { replace(heatmap, emptyState({ iconName: "grid", title: "No closed trades" })); return; }
    const byYear = new Map();
    for (const m of monthly) {
      const [y, mo] = m.month.split("-").map(Number);
      if (!byYear.has(y)) byYear.set(y, new Map());
      byYear.get(y).set(mo, m);
    }
    const maxAbs = Math.max(1, ...monthly.map((m) => Math.abs(m.return_pct ?? 0)));
    const grid = h("div", { class: "heatmap" }, h("div", { class: "hm-head" }, "Year"), MONTHS.map((m) => h("div", { class: "hm-head" }, m)), h("div", { class: "hm-head" }, "Year %"));
    for (const [year, months] of [...byYear].sort((a, b) => b[0] - a[0])) {
      grid.append(h("div", { class: "hm-year" }, String(year)));
      let compounded = 1;
      for (let i = 1; i <= 12; i += 1) {
        const m = months.get(i);
        if (!m) { grid.append(h("div", { class: "hm-cell" }, "")); continue; }
        const pct = m.return_pct ?? 0;
        compounded *= 1 + pct / 100;
        const cell = h("div", { class: "hm-cell has", title: `${MONTHS[i - 1]} ${year}: ${fmtMoney(m.pnl, { sign: true })} · ${m.trades} trades` }, fmtPct(pct, 1));
        cell.style.background = `color-mix(in srgb, ${pct >= 0 ? "var(--up)" : "var(--down)"} ${Math.round(12 + Math.min(1, Math.abs(pct) / maxAbs) * 50)}%, var(--surface-2))`;
        grid.append(cell);
      }
      const yearPct = (compounded - 1) * 100;
      grid.append(h("div", { class: `hm-cell has hm-total ${tone(yearPct)}` }, fmtPct(yearPct, 1)));
    }
    replace(heatmap, grid);
  }

  function renderFunnel(f) {
    if (!f) { replace(funnelBody); return; }
    const top = Math.max(1, f.signals);
    const stage = (label, value, cls = "") => h("div", { class: "lab-funnel-row" },
      h("span", { class: "small" }, label), h("div", { class: "lab-funnel-track" }, h("span", { class: cls, style: { width: `${Math.max(1, (value / top) * 100)}%` } })),
      h("span", { class: "num small" }, String(value)));
    const reasons = [...(f.reasons.REJECTED || []).map((r) => ({ ...r, status: "REJECTED" })), ...(f.reasons.SKIPPED || []).map((r) => ({ ...r, status: "SKIPPED" }))]
      .sort((a, b) => b.count - a.count).slice(0, 8);
    replace(funnelBody, h("div", { class: "stack", style: { gap: "12px" } },
      h("div", { class: "small dim" }, `${f.bars_scanned.toLocaleString()} candles analysed`
        + (selected?.params?.require_killzone ? " (candles that cannot produce a killzone trade are skipped)." : ".")),
      h("div", { class: "stack", style: { gap: "6px" } },
        stage("Setups found", f.signals, "brand"), stage("Rejected", f.rejected, "down"), stage("Skipped", f.skipped, "warn"),
        stage("Orders sent", f.executed, "up"), stage("Limit orders filled", f.limit_filled, "up"), stage("Limits expired", f.orders_expired)),
      reasons.length ? h("div", null, h("div", { class: "tiny dim upper mb-4" }, "Top reasons"),
        h("div", { class: "stack", style: { gap: "4px" } }, reasons.map((r) => h("div", { class: "row-between small" },
          h("span", null, statusBadge(r.status), " ", r.reason), h("span", { class: "num" }, String(r.count)))))) : null));
  }

  function renderNotes(result) {
    const t = result.timing || {};
    const d = result.data || {};
    replace(notesBody, h("div", { class: "stack", style: { gap: "10px" } },
      (result.notes || []).map((note) => h("div", { class: `info-box ${/SYNTHETIC|REQUIRED/.test(note) ? "warn" : ""}` }, icon(/SYNTHETIC|REQUIRED/.test(note) ? "alert" : "info", 16), h("div", null, note))),
      h("div", { class: "info-box" }, icon("info", 16), h("div", null, "Fills use the worst-case path inside each candle: open → adverse extreme → favourable extreme → close. A candle touching both stop and target counts as a loss.")),
      h("div", { class: "lab-chips" },
        h("div", { class: "lab-chip" }, h("span", { class: "dim" }, "Candles"), h("b", null, `${(d.bars_simulated || 0).toLocaleString()} ${d.timeframe || ""}`)),
        h("div", { class: "lab-chip" }, h("span", { class: "dim" }, "Warm-up"), h("b", null, `${(d.warmup_bars || 0).toLocaleString()} bars`)),
        h("div", { class: "lab-chip" }, h("span", { class: "dim" }, "H4/D1 candles"), h("b", null, d.align === "ny_close" ? "NY close (broker)" : "UTC")),
        h("div", { class: "lab-chip" }, h("span", { class: "dim" }, "DXY filter"), h("b", null, d.dxy ? "scored" : "off")),
        h("div", { class: "lab-chip" }, h("span", { class: "dim" }, "Signal scan"), h("b", null, t.cached_scan ? "re-used" : `${fmtSeconds(t.scan_s)} · ${t.workers} core${t.workers > 1 ? "s" : ""}`)))));
  }

  function filteredTrades() {
    const list = selected?.result?.trades || [];
    if (!tradeQuery) return list;
    return list.filter((t) => `${t.direction} ${t.setup} ${SETUP_SHORT[t.setup] || ""} ${t.grade} ${t.close_reason} ${t.order_type}`.toLowerCase().includes(tradeQuery));
  }

  function renderTrades() {
    const list = [...filteredTrades()].reverse();
    const pages = Math.max(1, Math.ceil(list.length / PAGE_SIZE));
    tradePage = Math.min(tradePage, pages - 1);
    tradeTable.update(list.slice(tradePage * PAGE_SIZE, (tradePage + 1) * PAGE_SIZE));
    setText(pagerInfo, list.length ? `${tradePage * PAGE_SIZE + 1}–${Math.min(list.length, (tradePage + 1) * PAGE_SIZE)} of ${list.length} trades` : "0 trades");
    prevBtn.disabled = tradePage === 0;
    nextBtn.disabled = tradePage >= pages - 1;
  }

  function heldMinutes(t) {
    const opened = new Date(t.opened_at).getTime();
    const closed = new Date(t.closed_at).getTime();
    return Number.isFinite(opened) && Number.isFinite(closed) ? Math.max(0, (closed - opened) / 60000) : null;
  }

  function renderRuns() {
    runsTable.update(runs);
  }

  function renderReadiness(data) {
    if (!data) { replace(readyBody, skeleton()); return; }
    const scoreTone = data.ready ? "up" : data.score >= 60 ? "warn" : "down";
    replace(readyBody, h("div", { class: "stack", style: { gap: "12px" } },
      h("div", { class: "lab-ready-head" },
        h("div", { class: `lab-ready-score ${scoreTone}` }, h("b", null, `${data.score}`), h("span", null, "/100")),
        h("div", { class: "grow" }, h("div", { class: `strong ${scoreTone}` }, data.verdict), progress(data.score, scoreTone),
          h("div", { class: "tiny dim mt-4" }, "Every critical check must pass before risking real money."))),
      h("div", { class: "lab-checklist" }, data.items.map((item) => h("div", { class: `lab-check ${item.status}` },
        h("span", { class: `lab-check-icon ${STATUS_TONE[item.status]}` }, icon(STATUS_ICON[item.status] || "info", 16)),
        h("div", { class: "grow" }, h("div", { class: "row-wrap" }, h("span", { class: "strong small" }, item.label), item.critical ? null : badge("optional", "outline", { sm: true })),
          h("div", { class: "small dim" }, item.detail)))))));
  }

  function skeleton() {
    return h("div", { class: "stack" }, h("div", { class: "skeleton", style: { height: "56px" } }), h("div", { class: "skeleton", style: { height: "180px" } }));
  }

  // -------------------------------------------------------------- data --
  async function loadSources() {
    try {
      sources = await api.get(`/api/backtests/sources${qs({ symbol: form.symbol })}`, { signal: scope.signal });
      if (!form.symbol) form.symbol = sources.symbol;
      renderSources();
    } catch (err) {
      if (err?.name !== "AbortError") replace(formCard.body, errorState(err.message, () => loadSources()));
    }
  }

  async function poll() {
    if (!running && idleTicks++ % 8 !== 0) return;
    const data = await api.get("/api/backtests?limit=60", { signal: scope.signal });
    runs = data.items || [];
    running = data.running || null;
    if (running) idleTicks = 1;
    renderRuns();
    if (wasRunning && !running) {
      const finished = wasRunning;
      wasRunning = null;
      await open(finished, { push: true });
      loadReadiness();
      const row = runs.find((r) => r.id === finished);
      if (row?.status === "DONE") toast({ title: `Backtest #${finished} finished`, message: row.summary ? `${row.summary.trades} trades · ${fmtMoney(row.summary.net_profit, { sign: true })}` : "", level: "success" });
      else if (row) toast({ title: `Backtest #${finished} ${String(row.status).toLowerCase()}`, message: row.error || "", level: row.status === "FAILED" ? "danger" : "warning" });
    }
    if (running) wasRunning = running.id;
    renderRunPanel();
  }

  async function open(id, { push = true } = {}) {
    try {
      const row = await api.get(`/api/backtests/${id}`, { signal: scope.signal, timeout: 45000 });
      selected = row;
      if (push) history.replaceState({}, "", `/lab?run=${id}`);
      renderRunPanel();
      renderResults();
      renderRuns();
    } catch (err) {
      if (err?.name === "AbortError") return;
      if (err?.status === 404) { selected = null; history.replaceState({}, "", "/lab"); renderRunPanel(); renderResults(); return; }
      toastError(err, "Could not open the backtest");
    }
  }

  async function loadReadiness() {
    try {
      renderReadiness(await api.get("/api/readiness", { signal: scope.signal }));
    } catch (err) {
      if (err?.name !== "AbortError") replace(readyBody, errorState(err.message, () => loadReadiness()));
    }
  }

  async function refreshAll(manual = false) {
    idleTicks = 0;
    await Promise.allSettled([loadSources(), poll(), loadReadiness()]);
    if (manual) toast({ title: "Strategy Lab refreshed", level: "info", timeout: 1800 });
  }

  // ----------------------------------------------------------- actions --
  function payload() {
    const source = currentSource();
    if (!source) throw new Error("Choose a data source");
    if (!form.start || !form.end) throw new Error("Choose the start and end dates");
    if (form.start >= form.end) throw new Error("The start date must be before the end date");
    const setups = form.setups || sources.setups.filter((s) => s.enabled).map((s) => s.code);
    if (!setups.length) throw new Error("Enable at least one setup");
    const body = { symbol: form.symbol, source, start: form.start, end: form.end, setups,
      require_killzone: killzoneSwitch.input.checked, allow_hedging: hedgeSwitch.input.checked, trailing_mode: trailSel.value };
    const numbers = { starting_balance: form.starting_balance, risk_percent: form.risk_percent, min_score: form.min_score };
    for (const [key] of ADVANCED) numbers[key] = form[key];
    for (const [key, value] of Object.entries(numbers)) if (value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value))) body[key] = Number(value);
    for (const key of ["max_positions_per_symbol", "max_open_positions", "max_trades_per_day", "loss_cooldown_minutes", "monte_carlo_runs"]) if (key in body) body[key] = Math.round(body[key]);
    return body;
  }

  async function startRun() {
    let body;
    try { body = payload(); } catch (err) { toast({ title: "Check the form", message: err.message, level: "warning" }); return; }
    runBtn.classList.add("loading");
    try {
      const res = await api.post("/api/backtests", body, { timeout: 30000 });
      running = res.progress;
      wasRunning = res.id;
      idleTicks = 1;
      toast({ title: `Backtest #${res.id} started`, message: `${body.symbol} · ${sourceLabel(body.source)}`, level: "success" });
      renderRunPanel();
      poll();
    } catch (err) {
      toastError(err, "Backtest not started");
    } finally {
      runBtn.classList.remove("loading");
    }
  }

  async function cancelRun() {
    if (!running) return;
    try {
      await api.post(`/api/backtests/${running.id}/cancel`, {});
      running = { ...running, cancelling: true, message: "Cancelling…" };
      renderRunPanel();
    } catch (err) {
      toastError(err, "Could not cancel");
    }
  }

  async function removeRun(row) {
    const ok = await confirmDialog({ title: `Delete backtest #${row.id}?`, message: `${row.symbol} · ${sourceLabel(row.source)} — the stored result is removed permanently.`, confirmLabel: "Delete" });
    if (!ok) return;
    try {
      await api.post(`/api/backtests/${row.id}/delete`, {});
      if (selected?.id === row.id) { selected = null; history.replaceState({}, "", "/lab"); renderRunPanel(); renderResults(); }
      runs = runs.filter((r) => r.id !== row.id);
      renderRuns();
      loadReadiness();
      toast({ title: `Backtest #${row.id} deleted`, level: "info" });
    } catch (err) {
      toastError(err, "Could not delete");
    }
  }

  function reuseSettings(row) {
    const p = row.params || {};
    Object.assign(form, {
      symbol: row.symbol, start: (p.start || row.start_at || "").slice(0, 10), end: shiftDay(p.end || row.end_at, -1).slice(0, 10),
      starting_balance: p.starting_balance, risk_percent: p.risk_percent, min_score: p.min_score, setups: p.setups,
      require_killzone: p.require_killzone, allow_hedging: p.allow_hedging, trailing_mode: p.trailing_mode,
    });
    for (const [key] of ADVANCED) if (p[key] !== undefined) form[key] = p[key];
    const known = sources ? sourceOptions(sources, row.symbol).map((o) => o.value) : [];
    if (known.includes(row.source)) form.source = row.source; else { form.source = "__custom"; form.custom_source = row.source; }
    saveForm(form);
    renderSources();
    formCard.scrollIntoView({ behavior: "smooth", block: "start" });
    toast({ title: "Settings loaded into the form", message: "Change what you want and press Run.", level: "info", timeout: 2500 });
  }

  async function uploadFile(file) {
    fileInput.value = "";
    if (!file) return;
    if (file.size > MAX_UPLOAD) { toast({ title: "File too large", message: "Upload at most 64 MB (split long M1 histories by year).", level: "warning" }); return; }
    importBtn.classList.add("loading");
    try {
      const offset = Number(form.csv_utc_offset_hours) || 0;
      const res = await api.post("/api/history/upload", { filename: file.name, content: await file.text(), utc_offset_hours: offset }, { timeout: 120000 });
      const info = res.file;
      toast({ title: `Imported ${info.name}`, message: `${info.bars.toLocaleString()} ${info.timeframe || ""} candles · ${fmtDate(info.first, { year: true })} → ${fmtDate(info.last, { year: true })}`, level: "success" });
      if (info.symbol && sources?.symbols.includes(info.symbol)) form.symbol = info.symbol;
      form.source = `csv:${info.name}`;
      if (info.first && info.last) { form.start = info.first.slice(0, 10); form.end = info.last.slice(0, 10); }
      saveForm(form);
      await loadSources();
    } catch (err) {
      toastError(err, "CSV import failed");
    } finally {
      importBtn.classList.remove("loading");
    }
  }

  function exportTrades() {
    const list = filteredTrades();
    if (!list.length) { toast({ title: "No trades to export", level: "info" }); return; }
    const columns = ["opened_at", "closed_at", "symbol", "direction", "order_type", "setup", "grade", "score", "volume", "fill_price", "sl_initial", "tp1", "tp2",
      "exit_price", "close_reason", "pnl", "r_multiple", "pips", "mae_r", "mfe_r", "bars_held"].map((key) => ({ key, label: key }));
    downloadFile(`backtest-${selected.id}-${selected.symbol}.csv`, toCSV(list, columns), "text/csv");
  }

  // --------------------------------------------------------------- boot --
  renderRunPanel();
  renderReadiness(null);
  await loadSources();
  const initial = Number(params?.get("run"));
  try { await poll(); } catch (err) { if (err?.name !== "AbortError") toastError(err, "Could not load the backtest history"); }
  if (initial) await open(initial, { push: false });
  else if (!running && runs.length) await open(runs[0].id, { push: false });
  loadReadiness();
  scope.every(2000, poll, { immediate: false });
}

// ----------------------------------------------------------------- helpers --
function breakdownTable() {
  return new DataTable({
    rowKey: (r) => r.key, empty: "No trades", sortBy: "pnl",
    columns: [
      { key: "key", label: "Group", render: (r) => h("span", { class: "strong small" }, r.key) },
      { key: "trades", label: "Trades", align: "right", render: (r) => h("span", { class: "num" }, String(r.trades)) },
      { key: "win_rate", label: "Win %", align: "right", render: (r) => h("span", { class: "num" }, `${fmtNum(r.win_rate, 0)}%`) },
      { key: "avg_r", label: "Avg R", align: "right", render: (r) => h("span", { class: `num ${tone(r.avg_r)}` }, `${fmtNum(r.avg_r, 2, { sign: true })}R`) },
      { key: "profit_factor", label: "PF", align: "right", sortValue: (r) => r.profit_factor ?? Number.MAX_VALUE, render: (r) => h("span", { class: "num" }, pfText(r.profit_factor, r.trades)) },
      { key: "pnl", label: "P&L", align: "right", render: (r) => h("span", { class: `num strong ${tone(r.pnl)}` }, fmtMoney(r.pnl, { sign: true, compact: true })) },
    ],
  });
}

function pfText(pf, trades) {
  if (pf === null || pf === undefined) return trades ? "∞" : "—";
  return fmtNum(pf, 2);
}

function sourceOptions(src, symbol) {
  const options = [];
  options.push({ value: "mt5", label: src.mt5?.available ? "MetaTrader 5 history (your broker)" : "MetaTrader 5 history (not installed here)", disabled: !src.mt5?.available });
  for (const file of src.csv || []) {
    if (file.symbol && file.symbol !== symbol) continue;
    options.push({ value: `csv:${file.name}`, label: `CSV · ${file.name}${file.timeframe ? ` (${file.timeframe})` : ""}` });
  }
  const feed = src.feeds?.[symbol];
  if (feed && /^binance:/i.test(feed)) options.push({ value: feed, label: `Binance · ${feed.split(":")[1]}` });
  if (feed && /^yahoo:/i.test(feed)) options.push({ value: feed, label: `Yahoo · ${feed.split(":")[1]} (last ${src.yahoo_max_days} days)` });
  options.push({ value: "synthetic", label: "Synthetic demo market (not real prices)" });
  options.push({ value: "__custom", label: "Custom source…" });
  return options;
}

function defaultFor(options) {
  const real = options.find((o) => !o.disabled && o.value !== "synthetic" && o.value !== "__custom");
  return (real || options.find((o) => o.value === "synthetic")).value;
}

function sourceLabel(source) {
  const text = String(source || "");
  if (text.startsWith("csv:")) return `CSV ${text.slice(4)}`;
  if (text === "mt5" || text.startsWith("mt5:")) return text === "mt5" ? "MT5 history" : `MT5 ${text.slice(4)}`;
  if (text.startsWith("binance:")) return `Binance ${text.slice(8)}`;
  if (text.startsWith("yahoo:")) return `Yahoo ${text.slice(6)}`;
  if (text.startsWith("synthetic")) return "Synthetic";
  return text || "—";
}

function setValue(control, value) {
  const input = control.input || control;
  input.value = value === null || value === undefined ? "" : value;
}

function isoDate(ms) {
  const d = new Date(ms);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function shiftDay(iso, days) {
  const t = new Date(iso).getTime();
  if (!Number.isFinite(t)) return iso || "";
  return new Date(t + days * 86400000).toISOString();
}

function fmtSeconds(seconds) {
  const s = Number(seconds);
  if (!Number.isFinite(s)) return "—";
  if (s < 60) return `${Math.round(s)}s`;
  const m = Math.floor(s / 60);
  return m < 60 ? `${m}m ${Math.round(s % 60)}s` : `${Math.floor(m / 60)}h ${m % 60}m`;
}

function loadForm() {
  try {
    const raw = localStorage.getItem(FORM_KEY);
    const data = raw ? JSON.parse(raw) : {};
    return data && typeof data === "object" ? data : {};
  } catch {
    return {};
  }
}

function saveForm(form) {
  try { localStorage.setItem(FORM_KEY, JSON.stringify(form)); } catch { /* storage unavailable */ }
}
