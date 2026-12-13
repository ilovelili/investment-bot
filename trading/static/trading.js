const el = id => document.getElementById(id);
const money = new Intl.NumberFormat("en-US", {style:"currency", currency:"USD", maximumFractionDigits:4});
const clock = new Intl.DateTimeFormat("en-GB", {timeZone:"Asia/Tokyo",dateStyle:"medium",timeStyle:"medium"});
const usd = value => money.format(value);
const pct = value => `${value > 0 ? "+" : ""}${value.toFixed(2)}%`;
const jst = value => value && Number.isFinite(Date.parse(value)) ? clock.format(new Date(value)) + " JST" : "";
let loading = false;

function node(tag, text, className) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (className) item.className = className;
  return item;
}

function row(idea) {
  const tr = node("tr");
  const symbol = node("th", idea.ticker);
  symbol.scope = "row";
  symbol.append(node("small", idea.company));
  const price = node("td");
  const trade = idea.trade;
  price.append(node("strong", trade ? usd(trade.price) : "Latest price unavailable"));
  if (trade) price.append(node("small", `${trade.current ? "Latest" : "Last"} IEX trade · ${jst(trade.timestamp)}`));
  if (trade?.change_pct != null) price.append(node("strong", pct(trade.change_pct) + " vs previous close"));
  price.append(node("small", `Session close ${usd(idea.close)} (${pct(idea.change_pct)})`));
  const buy = idea.change_pct > 0;
  const signal = node("td");
  signal.append(node("strong", buy ? "BUY" : "SELL", buy ? "buy" : "sell"),
                node("small", buy ? `Above ${usd(idea.high)}` : `Held shares below ${usd(idea.low)}`));
  const context = node("td", idea.reason);
  if (idea.news) {
    context.append(node("small", idea.news.reason));
    if (/^https:\/\//i.test(idea.news.url)) {
      const link = node("a", idea.news.label);
      link.href = idea.news.url;
      link.rel = "noopener noreferrer";
      link.target = "_blank";
      context.append(link);
    }
  }
  tr.append(symbol, price, signal, context);
  return tr;
}

async function load() {
  if (loading) return;
  loading = true;
  try {
    const response = await fetch("/api/trading-overview", {cache:"no-store"});
    if (!response.ok) throw Error(response.status === 410 ? "Waiting for the next market snapshot." : "Trading data unavailable.");
    const data = await response.json();
    const market = data.market;
    el("market").textContent = market
      ? `U.S. regular market ${market.is_open ? "open · Closes " + jst(market.next_close) : "closed · Opens " + jst(market.next_open)}`
      : "U.S. market status unavailable";
    const status = data.hourly ? (data.paused ? "Hourly strategy paused" : "Hourly strategy enabled") : "Hourly strategy disabled";
    el("session").textContent = `${data.session} reference · ${status}`;
    el("ideas").replaceChildren(...data.ideas.map(row));
  } catch (error) {
    el("market").textContent = error.message;
    el("ideas").replaceChildren();
  } finally {
    loading = false;
  }
}

el("refresh").addEventListener("click", load);
void load();
setInterval(load, 5_000);
