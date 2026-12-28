# How the trading bot works

[English](README.md) · [日本語](README.ja.md) · [简体中文](README.zh-CN.md)

The bot uses Alpaca Paper to simulate trades. Each completed trading hour, it looks for a new upward trend in a short list of stocks and checks every position it opened for a reason to sell. It uses cash from completed sales before drawing on its daily and monthly budgets.

## 1. Which stocks does it check?

The bot ranks NYSE-listed stocks by shares traded on IEX during the last completed session. From the top 100, it ranks the largest percentage moves in either direction, then takes up to 10 eligible names from the top 12.

Every bot holding stays on the list for exit checks. If the recommendations are missing or over two hours old, the bot skips new buys and still checks its holdings.

## 2. What triggers a buy?

The bot compares the average closing prices of the last 20 and 50 trading hours (SMA 20 and SMA 50). A buy requires 51 complete hours of data, no existing position, and a **new upward crossover**.

![Illustrative moving averages. Both equal $100 at hour 20. At hour 21 the 20-hour average rises to $100.25 and the 50-hour average reaches $100.06.](entry.png)

In this example, both averages equal $100 at hour 20. At hour 21, the shorter average rises to $100.25 and the longer one reaches $100.06. That triggers a buy. At hour 22 the shorter average is still higher, so there is no new crossover.

## 3. What triggers a sale?

The bot attempts to sell all remaining shares when any of these conditions holds.

| Rule | Hourly check |
|---|---|
| Bearish trend | SMA 20 is below SMA 50. This takes priority when multiple rules apply. |
| Take-profit | The close is at least 5% above the bot’s average entry cost. |
| Stop-loss | The close is at least 5% below that cost. |

![Two illustrative paths from a $100 entry. The upper path reaches $105 and the lower path reaches $95 at hour four.](exits.png)

For a $100 average entry, the two paths show a $105 take-profit and a $95 stop-loss, assuming the trend rule hasn't already triggered. A brief move to $105 followed by a $104 hourly close would miss the profit threshold.

The bot needs an IEX trade in the latest hour for either price threshold. With no trade, it can carry forward the previous close for the moving averages alone.

## 4. When does a signal become a trade?

On a normal New York trading day, checks run shortly after 10:30 a.m. and hourly through 3:30 p.m. The bot checks for fresh quotes, matching holdings and outstanding orders before submitting.

- **Buy** at the current ask with a limit order valid for the trading day.
- **Sell** at the current bid with an immediate-or-cancel limit. Any unfilled shares can be checked again next hour.

The 5% levels trigger a decision. The actual fill can differ, and a loss can exceed 5%. Only filled shares count toward realized P&L.

## 5. Why can a losing sale still fund a new buy?

The December 24 UMC sale illustrates the difference between cash received and profit.

| Calculation | Amount |
|---|---:|
| Cost of 2 shares at $13.36 | $26.72 |
| Sale of 2 shares at $12.61 | $25.22 |
| Realized P&L ($25.22 − $26.72) | **−$1.50** |
| Cash available to reuse before any new purchases | **$25.22** |

With $0.02 left in the wallet, the bot had **$25.24** available before account cash and buying-power checks. The bot can reuse proceeds from its own sales across days and months. New funding is capped at $3,000 per New York trading day and $10,000 per calendar month. Open buy orders reserve funds.

## 6. How to explain the dashboard

**Realized P&L** measures gains and losses on the bot’s completed sales. **Unrealized P&L** measures the changing value of all open Alpaca positions against their account cost. It can differ from the bot’s hourly signal because the bot uses its own fills and the latest completed IEX hour.

Open **Hourly worker runs → View ticker outcomes** to see why a stock was held or skipped. Check **Orders** for the actual fill quantity and price.

[Back to setup and operations](../../README.md)
