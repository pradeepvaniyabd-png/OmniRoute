// End-to-end smoke test of the web terminal in headless Chromium (Playwright).
//
//   1. python demo.py --no-browser            (simulated market on http://127.0.0.1:8810)
//   2. npm install && npx playwright install chromium   (first time only, inside tests/e2e)
//   3. node tests/e2e/smoke.cjs [base-url]
//
// Checks every page renders without console / page errors, runs a short Strategy Lab backtest
// end-to-end, and verifies the phone layout never scrolls sideways. Screenshots are written to
// tests/e2e/screenshots (override with E2E_SHOTS). Exit code 0 = every check passed.

const { chromium } = require("playwright");
const fs = require("fs");
const path = require("path");

const BASE = (process.argv[2] || process.env.E2E_BASE || "http://127.0.0.1:8810").replace(/\/$/, "");
const OUT = process.env.E2E_SHOTS || path.join(__dirname, "screenshots");
const PAGES = ["dashboard", "trade", "signals", "analytics", "lab", "calendar", "tools", "telegram", "settings", "logs"];
const results = [];
const problems = [];

function record(name, ok, detail = "") {
  results.push({ name, ok, detail });
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${detail ? ` — ${detail}` : ""}`);
}

async function check(name, fn) {
  try {
    const detail = await fn();
    record(name, true, typeof detail === "string" ? detail : "");
  } catch (err) {
    record(name, false, String(err?.message || err).split("\n")[0]);
  }
}

function isoDay(offsetDays) {
  const d = new Date(Date.now() + offsetDays * 86400000);
  return d.toISOString().slice(0, 10);
}

function watch(page) {
  page.on("console", (msg) => { if (msg.type() === "error") problems.push(`console: ${msg.text()} @ ${page.url()}`); });
  page.on("pageerror", (err) => problems.push(`pageerror: ${err.message} @ ${page.url()}`));
  page.on("response", (res) => { if (res.status() >= 500) problems.push(`HTTP ${res.status()} ${res.url()}`); });
}

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch();
  const desktop = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await desktop.newPage();
  watch(page);
  const shot = (name, fullPage = false) => page.screenshot({ path: path.join(OUT, `${name}.png`), fullPage });

  await check("server reachable", async () => {
    const res = await page.request.get(`${BASE}/api/health`);
    if (!res.ok()) throw new Error(`health returned HTTP ${res.status()}`);
  });

  for (const name of PAGES) {
    await check(`page /${name} renders`, async () => {
      const before = problems.length;
      await page.goto(`${BASE}/${name}`, { waitUntil: "domcontentloaded" });
      await page.waitForSelector("#view .card, #view .kpi, #view .empty", { timeout: 15000 });
      await page.waitForTimeout(900);
      if (await page.locator("#view .error-state").count()) throw new Error(await page.locator("#view .error-state").first().innerText());
      await shot(`desktop-${name}`);
      if (problems.length > before) throw new Error(problems.slice(before).join(" | "));
    });
  }

  await check("demo banner is shown", async () => {
    await page.goto(`${BASE}/dashboard`);
    await page.waitForSelector(".banner", { timeout: 10000 });
    const text = await page.locator(".banners").innerText();
    if (!/demo mode/i.test(text)) return "no demo banner (not running demo.py)";
    return "";
  });

  await check("strategy lab backtest end-to-end", async () => {
    await page.goto(`${BASE}/lab`);
    await page.waitForSelector("#lab-run:not([disabled])", { timeout: 20000 });
    await page.selectOption("#lab-source", "synthetic");
    await page.fill("#lab-start", isoDay(-12));
    await page.fill("#lab-end", isoDay(-8));
    await page.click("#lab-run");
    await page.waitForSelector(".lab-running", { timeout: 15000 });
    await shot("lab-running");
    await page.waitForSelector("#lab-results .kpi .kpi-value", { timeout: 240000 });
    await page.waitForTimeout(1200);
    const net = await page.locator("#lab-results .kpi .kpi-value").first().innerText();
    if (!net || net === "—") throw new Error("net profit KPI is empty");
    if (!(await page.locator("#lab-results canvas").count())) throw new Error("equity chart did not render");
    if (!(await page.locator(".lab-mc-table, #lab-results .empty").count())) throw new Error("Monte Carlo panel missing");
    if (!(await page.locator("#lab-readiness .lab-check").count())) throw new Error("readiness checklist missing");
    await shot("lab-results", true);
    return `net ${net.replace(/\s+/g, " ")}`;
  });

  await check("run history opens a run", async () => {
    const rows = page.locator(".card:has-text('Run history') tbody tr");
    if (!(await rows.count())) throw new Error("no runs listed");
    await rows.first().click();
    await page.waitForURL(/\/lab\?run=\d+/, { timeout: 10000 });
  });

  const phone = await browser.newContext({ viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, isMobile: true, hasTouch: true });
  const mobile = await phone.newPage();
  watch(mobile);
  for (const name of ["dashboard", "lab", "trade", "analytics"]) {
    await check(`phone /${name} has no sideways scroll`, async () => {
      await mobile.goto(`${BASE}/${name}`);
      await mobile.waitForSelector("#view .card, #view .kpi", { timeout: 15000 });
      await mobile.waitForTimeout(800);
      const overflow = await mobile.evaluate(() => document.scrollingElement.scrollWidth - window.innerWidth);
      await mobile.screenshot({ path: path.join(OUT, `phone-${name}.png`) });
      if (overflow > 1) throw new Error(`page is ${overflow}px wider than the screen`);
    });
  }

  await browser.close();
  const failed = results.filter((r) => !r.ok);
  if (problems.length) console.log(`\n${problems.length} browser problem(s):\n  ${[...new Set(problems)].slice(0, 20).join("\n  ")}`);
  console.log(`\n${results.length - failed.length}/${results.length} checks passed · screenshots in ${OUT}`);
  process.exit(failed.length || problems.length ? 1 : 0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
