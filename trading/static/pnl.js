const intervals = {
  "1h": ["5Min", "1Min", "15Min"],
  "1d": ["15Min", "5Min", "1H"],
  "1w": ["1H", "15Min", "1D"],
  "1m": ["1D"],
};
const rangeLabels = {"1h": "Last hour", "1d": "Last 24 hours", "1w": "Last 7 days", "1m": "Last 30 days"};
const labels = { "1Min": "1 minute", "5Min": "5 minutes", "15Min": "15 minutes", "1H": "1 hour", "1D": "1 day" };
const periods = document.querySelector("#pnl-periods");
const interval = document.querySelector("#pnl-interval");
const chart = document.querySelector("#pnl-chart");
const summary = document.querySelector("#pnl-summary");
const windowLabel = document.querySelector("#pnl-window");
const pointLabel = document.querySelector("#pnl-point");
const jst = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Tokyo", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
});
const usd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", signDisplay: "exceptZero" });
const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const pct = new Intl.NumberFormat("en-US", { style: "percent", signDisplay: "exceptZero", maximumFractionDigits: 2 });
const context = chart.getContext("2d");
let range = "1w";
let points = [];
let request = 0;
let xPosition;

function time(point) {
  return jst.format(point.time * 1000);
}

function draw() {
  if (chart.hidden || !context) return;
  const { width, height } = chart.getBoundingClientRect();
  const density = window.devicePixelRatio || 1;
  chart.width = width * density;
  chart.height = height * density;
  context.setTransform(density, 0, 0, density, 0, 0);
  const pad = { left: 78, right: 12, top: 16, bottom: 28 };
  const values = points.map(point => point.pnl);
  const min = Math.min(0, ...values);
  const max = Math.max(0, ...values);
  const margin = Math.max(.01, (max - min) * .08);
  const lower = min - margin;
  const upper = max + margin;
  const start = points[0].time;
  const end = points.at(-1).time;
  const plotWidth = Math.max(1, width - pad.left - pad.right);
  const plotHeight = height - pad.top - pad.bottom;
  const x = point => pad.left + (point.time - start) / Math.max(1, end - start) * plotWidth;
  const y = value => pad.top + (upper - value) / (upper - lower) * plotHeight;
  xPosition = x;
  context.font = "11px system-ui";
  context.fillStyle = "#a9b8ca";
  context.textAlign = "right";
  const ticks = min < 0 && max > 0 ? [min, 0, max] : [...new Set([min, (min + max) / 2, max])];
  for (const tick of ticks) {
    const position = y(tick);
    context.strokeStyle = "#344255";
    context.beginPath();
    context.moveTo(pad.left, position);
    context.lineTo(width - pad.right, position);
    context.stroke();
    context.fillText(usd.format(tick), pad.left - 8, position + 4, pad.left - 12);
  }
  context.textAlign = "left";
  context.fillText(time(points[0]), pad.left, height - 6, plotWidth / 2 - 4);
  context.textAlign = "right";
  context.fillText(time(points.at(-1)), width - pad.right, height - 6, plotWidth / 2 - 4);
  context.strokeStyle = points.at(-1).pnl < 0 ? "#ffa8a4" : "#83edc8";
  context.lineWidth = 2;
  context.beginPath();
  points.forEach((point, index) => {
    if (index === 0) context.moveTo(x(point), y(point.pnl));
    else context.lineTo(x(point), y(point.pnl));
  });
  context.stroke();
}

async function load(announce = false) {
  const id = ++request;
  if (announce) {
    chart.hidden = pointLabel.hidden = true;
    summary.className = "";
    summary.textContent = "Loading portfolio history…";
    windowLabel.textContent = "";
  }
  try {
    const query = new URLSearchParams({ period: range, interval: interval.value });
    const response = await fetch("/api/portfolio-history?" + query, { cache: "no-store" });
    if (!response.ok) throw new Error("Portfolio history unavailable");
    const data = await response.json();
    if (id !== request) return;
    points = data.points;
    pointLabel.hidden = true;
    const latest = points.at(-1);
    chart.hidden = points.length < 2;
    if (chart.hidden) {
      summary.textContent = "Waiting for at least two portfolio observations in this range.";
      windowLabel.textContent = latest ? "Last observation " + time(latest) + " JST." : "";
      return;
    }
    summary.className = latest.pnl > 0 ? "buy" : latest.pnl < 0 ? "sell" : "";
    summary.textContent = usd.format(latest.pnl) + " (" + pct.format(latest.return_pct / 100) + ")";
    windowLabel.textContent = rangeLabels[range] + " · " + time(points[0]) + " – " + time(latest) +
      " JST · Latest equity " + money.format(latest.equity);
    if (points.every(point => point.pnl === 0)) {
      windowLabel.textContent += " · No P&L change during this range.";
    }
    chart.setAttribute("aria-label", `Account P&L chart. ${summary.textContent}. ${windowLabel.textContent}`);
    draw();
  } catch {
    if (id !== request) return;
    summary.className = "";
    summary.textContent = "Alpaca portfolio history is temporarily unavailable.";
    windowLabel.textContent = "";
    chart.hidden = pointLabel.hidden = true;
  }
}

function select(period) {
  range = period;
  for (const button of periods.querySelectorAll("button")) {
    button.setAttribute("aria-pressed", String(button.dataset.period === range));
  }
  interval.replaceChildren(...intervals[range].map(value => new Option(labels[value], value)));
  void load(true);
}
periods.addEventListener("click", event => {
  const button = event.target.closest("button[data-period]");
  if (button) select(button.dataset.period);
});
interval.addEventListener("change", () => void load(true));
chart.addEventListener("pointermove", event => {
  if (!xPosition || !points.length) return;
  const x = event.clientX - chart.getBoundingClientRect().left;
  const point = points.reduce((closest, current) =>
    Math.abs(xPosition(current) - x) < Math.abs(xPosition(closest) - x) ? current : closest);
  pointLabel.textContent = time(point) + " JST · P&L " + usd.format(point.pnl) + " · Equity " + money.format(point.equity);
  pointLabel.hidden = false;
});
chart.addEventListener("pointerleave", () => { pointLabel.hidden = true; });
new ResizeObserver(draw).observe(chart);
select(range);
setInterval(() => { if (!document.hidden) void load(); }, 60_000);
