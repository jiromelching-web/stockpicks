# StockPicks

A Motley-Fool-style stock screen that runs as an iPhone home-screen app (PWA). Educational screening, not investment advice.

- `docs/` is the static app (hosted on GitHub Pages: branch `main`, folder `/docs`).
- `scripts/refresh.py` builds the universe (S&P 500, Nasdaq-100, Dow 30, Russell 1000), pulls free Yahoo Finance data, scores every stock, ranks the lists, attaches news, and writes `docs/data/picks.json` and `docs/data/news.json`.
- `.github/workflows/refresh.yml` runs the script Mon-Fri after the US close (01:05 UTC Tue-Sat) and on manual dispatch, then commits the JSON.

## Deploy
1. Push this folder to a GitHub repo. Settings > Actions > General > Workflow permissions > Read and write.
2. Settings > Pages > Deploy from a branch > `main` / `/docs`.
3. Actions > refresh > Run workflow (the zip ships with a first data set, so the app works before the first run).
4. Open the Pages URL in Safari > Share > Add to Home Screen.

Optional: add a repo secret `FINNHUB_API_KEY` (free key) to enable a last-resort news fallback. No key is required.

## Local
    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    .venv/bin/python scripts/refresh.py          # about 5 min cold, under 1 min with a warm .cache
    python3 serve_local.py                       # http://localhost:8766

## Scoring (also shown in the app, "How it works")
Each metric is a 0-100 percentile within the stock's sector (sectors with fewer than 12 usable peers use the whole universe). Missing metrics are skipped and the remaining weights re-normalised; a score needs 60% (Quality/Growth) or 50% (Value) of its inputs.

- Quality/Growth: growth 30% (revenue growth, EPS growth), profitability 30% (operating margin, ROE, FCF margin), balance sheet 20% (net debt/EBITDA, debt/equity; skipped for financials), momentum 20% (6- and 12-month return).
- Value: valuation 70% (forward P/E, PEG, price/FCF) and analyst upside 30% (mean target vs price, 3+ analysts).
- Combined = 60% Quality/Growth + 40% Value.
- Top 10: market cap >= $10B, 5+ analysts, Q >= 60, V >= 40, positive operating margin and FCF, 6-month return >= -40%, max 2 per sector.
- Undervalued: top 10 by Value with Q >= 50, positive operating margin, market cap >= $2B, max 3 per sector.
- Under $25: price below $25 at the last close, same Value score and Q >= 50 floor, positive operating margin, market cap >= $2B and 3+ analysts, top 10 by Value, max 3 per sector. If fewer than 10 qualify it relaxes only market cap (>= $1B) and analysts (>= 2) and tags those picks. Same four-index universe.
- Sector and industry lists: top 5 by combined score.

Knobs are constants near the top of `scripts/refresh.py` (`QG`, `VAL`, `W_COMBINED`, `eligible_top`, `eligible_under`).
