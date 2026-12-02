#!/usr/bin/env python3
"""StockPicks refresh: build the universe, pull free Yahoo data, score, rank, attach news.

Writes docs/data/picks.json (all stocks, scores, ranked lists) and docs/data/news.json.
Free sources only. Optional FINNHUB_API_KEY (env) adds a last-resort news fallback.

Usage: python scripts/refresh.py [--out docs/data] [--limit N] [--no-cache] [--workers 5]
"""
import argparse, concurrent.futures as cf, datetime as dt, email.utils, io, json, math, os, re, sys, threading, time
import xml.etree.ElementTree as ET
import numpy as np, pandas as pd, requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, ".cache")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
INFO_TTL_H = 18          # reuse cached Yahoo fundamentals younger than this
NEWS_TTL_H = 6
IDX = {"sp500": "S&P 500", "ndx": "Nasdaq-100", "dow": "Dow 30", "r1000": "Russell 1000"}
SOURCES_USED, SOURCES_FAILED, NOTES = [], [], []
T0 = time.time()

def log(*a):
    print(f"[{time.time()-T0:6.1f}s]", *a, flush=True)

def norm_ticker(t):
    t = str(t).strip().upper().replace(".", "-").replace(" ", "-").replace("/", "-")
    return t

def get(url, **kw):
    for i in range(3):
        try:
            r = requests.get(url, headers=UA, timeout=30, **kw)
            if r.status_code == 200:
                return r
        except Exception:
            pass
        time.sleep(1.5 * (i + 1))
    return None

# ---------------------------------------------------------------- universe
def tables(url):
    r = get(url)
    if r is None:
        return None
    try:
        return pd.read_html(io.StringIO(r.text))
    except Exception:
        return None

def uni_sp500():
    ts = tables("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies")
    if ts:
        for t in ts:
            if "Symbol" in [str(c) for c in t.columns] and len(t) > 450:
                SOURCES_USED.append("Wikipedia: List of S&P 500 companies")
                return {norm_ticker(s): {"name": n, "gics": g} for s, n, g in zip(t["Symbol"], t["Security"], t["GICS Sector"])}
    ts = tables("https://www.slickcharts.com/sp500")
    if ts:
        t = ts[0]
        SOURCES_USED.append("Slickcharts S&P 500 (fallback)")
        return {norm_ticker(s): {"name": n, "gics": None} for s, n in zip(t["Symbol"], t["Company"])}
    SOURCES_FAILED.append("S&P 500 constituents (Wikipedia and Slickcharts both failed)")
    return {}

def uni_list(name, sa_url, slick_url, minrows):
    # Wikipedia no longer carries a components table for these two indexes, so use StockAnalysis, then Slickcharts.
    for label, url, col in (("StockAnalysis", sa_url, "Symbol"), ("Slickcharts", slick_url, "Symbol")):
        ts = tables(url)
        if ts and col in ts[0].columns and len(ts[0]) >= minrows:
            SOURCES_USED.append(f"{label}: {name} constituents")
            nc = "Company Name" if "Company Name" in ts[0].columns else "Company"
            return {norm_ticker(s): {"name": n} for s, n in zip(ts[0][col], ts[0][nc])}
        SOURCES_FAILED.append(f"{name} constituents from {label}")
    return {}

def uni_r1000():
    r = get("https://www.ishares.com/us/products/239707/ishares-russell-1000-etf/latest-holdings.csv")
    if r is not None and "Ticker" in r.text:
        txt = r.text
        i = txt.find('Ticker,Name')
        if i < 0:
            i = txt.find('"Ticker"')
        df = pd.read_csv(io.StringIO(txt[i:]), thousands=",")
        df = df[df["Asset Class"].astype(str).str.upper().eq("EQUITY")]
        m = re.search(r'Fund Holdings as of,"([^"]+)"', txt)
        SOURCES_USED.append("iShares IWB (Russell 1000) holdings CSV" + (f", as of {m.group(1)}" if m else ""))
        return {norm_ticker(s): {"name": str(n).title(), "gics": g} for s, n, g in zip(df["Ticker"], df["Name"], df["Sector"])
                if re.fullmatch(r"[A-Z]{1,5}(-[A-Z])?", norm_ticker(s))}
    SOURCES_FAILED.append("iShares IWB holdings CSV")
    return {}

def build_universe():
    sp, nd, dw, r1 = uni_sp500(), uni_list("Nasdaq-100", "https://stockanalysis.com/list/nasdaq-100-stocks/", "https://www.slickcharts.com/nasdaq100", 90), \
        uni_list("Dow 30", "https://stockanalysis.com/list/dow-jones-stocks/", "https://www.slickcharts.com/dowjones", 28), uni_r1000()
    u = {}
    for key, d in (("sp500", sp), ("ndx", nd), ("dow", dw), ("r1000", r1)):
        for t, v in d.items():
            e = u.setdefault(t, {"name": v.get("name"), "indexes": []})
            if key not in e["indexes"]:
                e["indexes"].append(key)
    log(f"universe: sp500={len(sp)} ndx={len(nd)} dow={len(dw)} r1000={len(r1)} -> {len(u)} unique tickers")
    return u

# ---------------------------------------------------------------- yahoo fundamentals
import yfinance as yf

class Limiter:
    def __init__(self, per_sec):
        self.gap, self.lock, self.next = 1.0 / per_sec, threading.Lock(), 0.0
    def wait(self):
        with self.lock:
            now = time.time(); t = max(now, self.next); self.next = t + self.gap
        if t > now:
            time.sleep(t - now)

LIM = Limiter(8)
INFO_KEYS = ["sector", "industry", "shortName", "longName", "marketCap", "revenueGrowth", "earningsGrowth", "earningsQuarterlyGrowth",
             "grossMargins", "operatingMargins", "profitMargins", "returnOnEquity", "freeCashflow", "totalRevenue", "debtToEquity",
             "totalDebt", "totalCash", "ebitda", "forwardPE", "trailingPE", "pegRatio", "trailingPegRatio", "forwardEps", "trailingEps",
             "targetMeanPrice", "targetHighPrice", "targetLowPrice", "numberOfAnalystOpinions", "recommendationMean", "recommendationKey",
             "bookValue", "dividendYield", "averageVolume", "beta", "quoteType", "currentPrice", "regularMarketPrice", "currency"]

def cache_path(kind, t):
    return os.path.join(CACHE, kind, t + ".json")

def cache_read(kind, t, ttl_h, use=True):
    p = cache_path(kind, t)
    if use and os.path.exists(p):
        try:
            d = json.load(open(p))
            if time.time() - d["_ts"] < ttl_h * 3600:
                return d
        except Exception:
            pass
    return None

def cache_write(kind, t, d):
    os.makedirs(os.path.dirname(cache_path(kind, t)), exist_ok=True)
    d["_ts"] = time.time()
    json.dump(d, open(cache_path(kind, t), "w"))

def fetch_info(t, use_cache):
    c = cache_read("info", t, INFO_TTL_H, use_cache)
    if c:
        return c, "cache"
    last = None
    for i in range(4):
        try:
            LIM.wait()
            info = yf.Ticker(t).get_info()
            if info and (info.get("marketCap") or info.get("sector")):
                d = {k: info.get(k) for k in INFO_KEYS}
                cache_write("info", t, d)
                return d, "yahoo"
            last = "empty"
        except Exception as e:
            last = str(e)[:80]
            if "429" in last or "Too Many" in last:
                time.sleep(5 * (i + 1))
        time.sleep(1.0 * (i + 1))
    return None, last

def fetch_prices(tickers):
    out = {}
    B = 100
    for i in range(0, len(tickers), B):
        batch = tickers[i:i + B]
        df = None
        for attempt in range(3):
            try:
                df = yf.download(batch, period="15mo", interval="1d", auto_adjust=True, progress=False, threads=True, group_by="ticker")
                if df is not None and len(df):
                    break
            except Exception as e:
                log("download error", str(e)[:80])
            time.sleep(3 * (attempt + 1))
        if df is None or df.empty:
            continue
        for t in batch:
            try:
                s = (df[t]["Close"] if len(batch) > 1 else df["Close"]).dropna()
                if len(s) >= 30:
                    out[t] = s
            except Exception:
                pass
        log(f"prices {min(i+B, len(tickers))}/{len(tickers)}  ok={len(out)}")
    return out

def momentum(s):
    last_d = s.index[-1]
    px = float(s.iloc[-1])
    def ago(days):
        tgt = last_d - pd.Timedelta(days=days)
        if s.index[0] > tgt + pd.Timedelta(days=5):
            return None
        past = s[s.index <= tgt]
        return float(past.iloc[-1]) if len(past) else float(s.iloc[0])
    p6, p12 = ago(182), ago(365)
    return px, last_d.date().isoformat(), (px / p6 - 1 if p6 else None), (px / p12 - 1 if p12 else None)

# ---------------------------------------------------------------- news
def news_yahoo(t):
    LIM.wait()
    items = yf.Ticker(t).get_news(count=10) or []
    out = []
    for n in items:
        c = n.get("content") or {}
        url = (c.get("canonicalUrl") or c.get("clickThroughUrl") or {}).get("url")
        if not url or not c.get("title"):
            continue
        out.append({"title": c["title"].strip(), "url": url, "date": c.get("pubDate") or c.get("displayTime"),
                    "source": (c.get("provider") or {}).get("displayName") or "Yahoo Finance"})
    return out

def news_google(t, name):
    q = requests.utils.quote(f'{name} stock OR {t} stock')
    r = get(f"https://news.google.com/rss/search?q={q}+when:14d&hl=en-US&gl=US&ceid=US:en")
    out = []
    if r is not None:
        try:
            for it in ET.fromstring(r.content).iter("item"):
                d = email.utils.parsedate_to_datetime(it.findtext("pubDate")).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                out.append({"title": it.findtext("title"), "url": it.findtext("link"), "date": d,
                            "source": (it.findtext("source") or "Google News")})
        except Exception:
            pass
    return out

def news_finnhub(t):
    key = os.environ.get("FINNHUB_API_KEY")
    if not key:
        return []
    today = dt.date.today()
    r = get("https://finnhub.io/api/v1/company-news", params={"symbol": t, "from": str(today - dt.timedelta(days=14)), "to": str(today), "token": key})
    out = []
    try:
        for n in (r.json() if r is not None else [])[:10]:
            out.append({"title": n["headline"], "url": n["url"], "date": dt.datetime.fromtimestamp(n["datetime"], dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "source": n.get("source") or "Finnhub"})
    except Exception:
        pass
    return out

def fetch_news(t, name, use_cache):
    c = cache_read("news", t, NEWS_TTL_H, use_cache)
    if c:
        return c["items"], c.get("src", "cache")
    items, src = [], None
    for fn, label in ((lambda: news_yahoo(t), "yahoo"), (lambda: news_google(t, name), "google"), (lambda: news_finnhub(t), "finnhub")):
        try:
            items = fn()
        except Exception:
            items = []
        if len(items) >= 3:
            src = label
            break
        if items and src is None:
            src = label
    seen, out = set(), []
    for n in sorted(items, key=lambda n: n.get("date") or "", reverse=True):
        k = re.sub(r"\W+", "", n["title"].lower())[:60]
        if k in seen:
            continue
        seen.add(k); out.append(n)
    out = out[:5]
    if out:
        cache_write("news", t, {"items": out, "src": src})
    return out, src

# ---------------------------------------------------------------- metrics + scoring
def num(x):
    try:
        if x is None:
            return np.nan
        f = float(x)
        return f if math.isfinite(f) else np.nan
    except Exception:
        return np.nan

def derive(t, meta, info, px, px_date, m6, m12):
    g = lambda k: num(info.get(k))
    mcap, fcf, rev = g("marketCap"), g("freeCashflow"), g("totalRevenue")
    fwd_eps, tr_eps = g("forwardEps"), g("trailingEps")
    eps_g = g("earningsGrowth")
    if np.isnan(eps_g):
        eps_g = g("earningsQuarterlyGrowth")
    fwd_g = (fwd_eps / tr_eps - 1) if (fwd_eps > 0 and tr_eps > 0) else np.nan
    fpe = g("forwardPE")
    fpe = fpe if 0 < fpe < 300 else np.nan
    peg = g("pegRatio")
    if np.isnan(peg):
        peg = g("trailingPegRatio")
    if np.isnan(peg) and not np.isnan(fpe) and fwd_g > 0.01:
        peg = fpe / (min(fwd_g, 1.0) * 100)       # fallback: forward P/E over forward EPS growth (%)
    peg = peg if 0 < peg < 10 else np.nan
    pfcf = mcap / fcf if (fcf > 0 and mcap > 0) else np.nan
    pfcf = pfcf if pfcf < 400 else np.nan
    tgt, n_an = g("targetMeanPrice"), g("numberOfAnalystOpinions")
    upside = (tgt / px - 1) if (tgt > 0 and px > 0 and n_an >= 3) else np.nan
    upside = float(np.clip(upside, -0.6, 1.5)) if not np.isnan(upside) else np.nan
    de = g("debtToEquity")
    de = de / 100 if not np.isnan(de) else np.nan
    ebitda, debt, cash = g("ebitda"), g("totalDebt"), g("totalCash")
    nde = (debt - cash) / ebitda if (ebitda > 0 and not np.isnan(debt) and not np.isnan(cash)) else np.nan
    roe = g("returnOnEquity")
    if g("bookValue") <= 0:
        roe = np.nan                                 # negative book equity makes ROE meaningless
    sector = info.get("sector") or None
    if sector is None:
        gm = {"Information Technology": "Technology", "Financials": "Financial Services", "Health Care": "Healthcare", "Consumer Discretionary": "Consumer Cyclical",
              "Consumer Staples": "Consumer Defensive", "Communication": "Communication Services", "Communication Services": "Communication Services",
              "Materials": "Basic Materials", "Energy": "Energy", "Industrials": "Industrials", "Utilities": "Utilities", "Real Estate": "Real Estate"}
        sector = gm.get(meta.get("gics"))
    fin = sector in ("Financial Services",)
    return {
        "ticker": t, "name": info.get("shortName") or info.get("longName") or meta.get("name") or t, "sector": sector, "industry": info.get("industry"),
        "indexes": meta["indexes"], "price": px, "price_date": px_date, "mcap": mcap, "n_analysts": n_an if not np.isnan(n_an) else None,
        "rev_g": g("revenueGrowth"), "eps_g": eps_g, "gross_m": g("grossMargins"), "op_m": g("operatingMargins"), "net_m": g("profitMargins"),
        "roe": roe, "fcf": fcf, "fcf_m": (fcf / rev) if (rev > 0 and not np.isnan(fcf)) else np.nan,
        "de": np.nan if fin else de, "nde": np.nan if fin else nde, "fwd_pe": fpe, "peg": peg, "pfcf": pfcf,
        "target": tgt if tgt > 0 else np.nan, "upside": upside, "rating": g("recommendationMean"), "m6": m6 if m6 is not None else np.nan, "m12": m12 if m12 is not None else np.nan,
        "div_y": g("dividendYield"), "beta": g("beta"),
    }

# component -> [(metric, higher_is_better, weight)]
QG = {"growth": (0.30, [("rev_g", True, 0.5), ("eps_g", True, 0.5)]),
      "profitability": (0.30, [("op_m", True, 0.4), ("roe", True, 0.3), ("fcf_m", True, 0.3)]),
      "balance": (0.20, [("nde", False, 0.5), ("de", False, 0.5)]),
      "momentum": (0.20, [("m6", True, 0.4), ("m12", True, 0.6)])}
VAL = {"valuation": (0.70, [("fwd_pe", False, 0.36), ("peg", False, 0.28), ("pfcf", False, 0.36)]),
       "upside": (0.30, [("upside", True, 1.0)])}
MIN_SECTOR = 12      # fewer peers than this -> blend sector rank with whole-universe rank
W_COMBINED = (0.6, 0.4)

def pct_rank(df, col, higher):
    """0-100 percentile within sector; thin sectors (<MIN_SECTOR valid peers) use the whole universe."""
    s = df[col]
    uni = s.rank(pct=False, method="average", na_option="keep")
    nuni = s.notna().sum()
    out = pd.Series(np.nan, index=df.index)
    if nuni >= 2:
        out = (uni - 1) / (nuni - 1) * 100
    for sec, idx in df.groupby("sector").groups.items():
        ss = s.loc[idx]
        n = ss.notna().sum()
        if n >= MIN_SECTOR:
            r = ss.rank(method="average", na_option="keep")
            out.loc[idx] = (r - 1) / (n - 1) * 100
    return out if higher else 100 - out

def score_block(df, spec, prefix):
    comp_scores, comp_cov = {}, {}
    for comp, (cw, mets) in spec.items():
        num_ = pd.Series(0.0, index=df.index); den = pd.Series(0.0, index=df.index)
        for m, hi, w in mets:
            p = pct_rank(df, m, hi)
            df["p_" + m] = p
            ok = p.notna()
            num_ += p.fillna(0) * w; den += ok * w
        wtot = sum(w for _, _, w in mets)
        comp_scores[comp] = (num_ / den).where(den > 0)
        comp_cov[comp] = den / wtot
    tot = sum(cw for cw, _ in spec.values())
    n = pd.Series(0.0, index=df.index); d = pd.Series(0.0, index=df.index)
    for comp, (cw, _) in spec.items():
        ok = comp_scores[comp].notna()
        n += comp_scores[comp].fillna(0) * cw * comp_cov[comp]
        d += ok * cw * comp_cov[comp]
        df[f"s_{comp}"] = comp_scores[comp]
    # components with partial coverage count proportionally; a missing component (e.g. balance sheet for banks) is dropped, not zeroed
    df[prefix] = (n / d).where(d > 0)
    df[prefix + "_cov"] = d / tot
    return df

def fmt_pct(x, d=0):
    return f"{x*100:+.{d}f}%"

def top_pct(p):
    return max(1, int(round(100 - p)))

def reasons(r):
    pos, neg = [], []
    sec = r["sector"] or "its sector"
    P = lambda k: r.get("p_" + k)
    ok = lambda k: P(k) is not None and not (isinstance(P(k), float) and math.isnan(P(k)))
    if ok("rev_g") and P("rev_g") >= 70 and r["rev_g"] > 0.05:
        pos.append(f"Revenue growing {r['rev_g']*100:.0f}% year over year, top {top_pct(P('rev_g'))}% of {sec} peers.")
    if ok("eps_g") and P("eps_g") >= 70 and r["eps_g"] > 0.05:
        pos.append(f"Earnings growth of {r['eps_g']*100:.0f}% puts it in the top {top_pct(P('eps_g'))}% of {sec}.")
    if ok("op_m") and P("op_m") >= 70:
        pos.append(f"Strong {r['op_m']*100:.0f}% operating margin (top {top_pct(P('op_m'))}% of {sec}).")
    if ok("roe") and P("roe") >= 75 and r["roe"] > 0.15:
        pos.append(f"Return on equity of {r['roe']*100:.0f}% shows efficient use of capital.")
    if ok("fcf_m") and P("fcf_m") >= 75 and r["fcf_m"] > 0.08:
        pos.append(f"Converts {r['fcf_m']*100:.0f}% of revenue into free cash flow.")
    if ok("nde") and P("nde") >= 70:
        pos.append("Net cash or very low net debt." if r["nde"] <= 0 else f"Conservative balance sheet: net debt is {r['nde']:.1f}x EBITDA.")
    if ok("m6") and ok("m12") and r["m6"] > 0.05 and r["m12"] > 0.10 and P("m12") >= 65:
        pos.append(f"Trend is up: {fmt_pct(r['m6'])} over 6 months and {fmt_pct(r['m12'])} over 12 months.")
    if ok("fwd_pe") and P("fwd_pe") >= 65:
        pos.append(f"Trades at {r['fwd_pe']:.1f}x forward earnings, cheaper than all but {top_pct(P('fwd_pe'))}% of {sec} peers.")
    if ok("peg") and P("peg") >= 70 and r["peg"] < 2:
        pos.append(f"PEG of {r['peg']:.1f} suggests growth is cheap relative to its price.")
    if ok("pfcf") and P("pfcf") >= 70:
        pos.append(f"Price-to-free-cash-flow of {r['pfcf']:.1f} is low for {sec}.")
    if ok("upside") and r["upside"] >= 0.12:
        pos.append(f"Analysts' average target implies {r['upside']*100:.0f}% upside ({int(r['n_analysts'])} analysts).")
    # cautions
    if ok("fwd_pe") and P("fwd_pe") <= 20 and r["fwd_pe"] > 25:
        neg.append(f"Pricey: {r['fwd_pe']:.0f}x forward earnings is richer than most {sec} peers.")
    if ok("m6") and r["m6"] < -0.10:
        neg.append(f"Shares are down {abs(r['m6'])*100:.0f}% over 6 months.")
    if ok("nde") and P("nde") <= 25 and r["nde"] > 3:
        neg.append(f"Heavy debt: net debt is {r['nde']:.1f}x EBITDA.")
    if ok("rev_g") and r["rev_g"] < 0:
        neg.append(f"Revenue is shrinking ({r['rev_g']*100:.0f}% year over year).")
    if ok("upside") and r["upside"] < -0.05:
        neg.append(f"Trades above the average analyst target ({r['upside']*100:.0f}%).")
    if ok("op_m") and r["op_m"] < 0:
        neg.append("Not yet profitable at the operating level.")
    # order: strongest percentile first
    def strength(s):
        return 0
    out = pos[:4] + neg[:1]
    if not out:
        out = ["Scores are middle-of-the-pack on most measures."]
    return out

# ---------------------------------------------------------------- lists
def valid(x):
    return x is not None and not (isinstance(x, float) and math.isnan(x))

def eligible_top(r):
    return (valid(r["q"]) and valid(r["v"]) and valid(r["combined"]) and (r["mcap"] or 0) >= 10e9 and (r["n_analysts"] or 0) >= 5
            and r["q"] >= 60 and r["v"] >= 40 and (r["op_m"] or 0) > 0 and (r["fcf"] or 0) > 0
            and (not valid(r["m6"]) or r["m6"] >= -0.40))      # skip steep slumps (falling knives)

def relaxed_top(r):
    return valid(r["combined"]) and (r["mcap"] or 0) >= 5e9 and (r["op_m"] or 0) > 0

def eligible_under(r):
    return (r["q"] is not None and r["v"] is not None and (r["mcap"] or 0) >= 2e9 and (r["n_analysts"] or 0) >= 3 and r["q"] >= 50 and (r["op_m"] or 0) > 0)

UNDER_PRICE = 25.0

def under25_ok(r, relaxed=False):
    """Same Value score and Quality/Growth floor (50) as the Undervalued list, price below $25 at the last close.
    relaxed=True lowers only the market-cap (>= $1B) and analyst-count (>= 2) floors."""
    if not (valid(r["q"]) and valid(r["v"]) and valid(r["price"]) and r["price"] < UNDER_PRICE and r["q"] >= 50 and (r["op_m"] or 0) > 0):
        return False
    return (r["mcap"] or 0) >= (1e9 if relaxed else 2e9) and (r["n_analysts"] or 0) >= (2 if relaxed else 3)

def pick(rows, key, n, per_sector=None):
    out, cnt = [], {}
    for r in sorted(rows, key=lambda r: -r[key]):
        s = r["sector"] or "?"
        if per_sector and cnt.get(s, 0) >= per_sector:
            continue
        out.append(r["ticker"]); cnt[s] = cnt.get(s, 0) + 1
        if len(out) >= n:
            break
    return out

def build_lists(stocks):
    lists = {}
    for key in ["all"] + list(IDX):
        rows = [r for r in stocks if key == "all" or key in r["indexes"]]
        sec_rows = [r for r in rows if r["combined"] is not None and (r["mcap"] or 0) >= 2e9 and (r["op_m"] or 0) > 0 and r["sector"]]
        sectors, industries = {}, {}
        for s in sorted({r["sector"] for r in sec_rows}):
            sectors[s] = pick([r for r in sec_rows if r["sector"] == s], "combined", 5)
        for i in sorted({r["industry"] for r in sec_rows if r["industry"]}):
            industries[i] = pick([r for r in sec_rows if r["industry"] == i], "combined", 5)
        strict = pick([r for r in rows if eligible_top(r)], "combined", 10, per_sector=2)
        top10 = strict
        if len(strict) < 10 and key != "all":
            # small index: fill remaining slots with the next-best combined scores that miss the strict floors
            extra = [r for r in rows if relaxed_top(r) and r["ticker"] not in strict]
            cnt = {}
            for t in strict:
                sc_ = next(r["sector"] for r in rows if r["ticker"] == t); cnt[sc_] = cnt.get(sc_, 0) + 1
            for r in sorted(extra, key=lambda r: -r["combined"]):
                if len(top10) >= 10:
                    break
                if cnt.get(r["sector"], 0) >= 2:
                    continue
                top10 = top10 + [r["ticker"]]; cnt[r["sector"]] = cnt.get(r["sector"], 0) + 1
        c_strict = [r for r in rows if under25_ok(r)]
        u25 = pick(c_strict, "v", 10, per_sector=3)
        u25_relaxed = []
        if len(u25) < 10:      # too few pass the standard floors: relax market cap / analyst count for this list only
            u25 = pick([r for r in rows if under25_ok(r, True)], "v", 10, per_sector=3)
            strict_set = {r["ticker"] for r in c_strict}
            u25_relaxed = [t for t in u25 if t not in strict_set]
        lists[key] = {"count": len(rows), "top10_strict": len(strict),
                      "top10": top10,
                      "under25": u25, "under25_relaxed": u25_relaxed,
                      "under25_strict_candidates": len(c_strict), "under25_candidates": sum(1 for r in rows if under25_ok(r, True)),
                      "undervalued": pick([r for r in rows if eligible_under(r)], "v", 10, per_sector=3),
                      "sectors": sectors, "industries": industries}
    return lists

# ---------------------------------------------------------------- main
def clean(v, nd=4):
    if v is None:
        return None
    if isinstance(v, (float, np.floating)):
        return None if not math.isfinite(v) else round(float(v), nd)
    if isinstance(v, (np.integer,)):
        return int(v)
    return v

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(ROOT, "docs", "data"))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--workers", type=int, default=5)
    a = ap.parse_args()
    use_cache = not a.no_cache
    os.makedirs(a.out, exist_ok=True)
    prev = {}
    try:
        prev = {s["ticker"]: s for s in json.load(open(os.path.join(a.out, "picks.json")))["stocks"]}
    except Exception:
        pass

    uni = build_universe()
    if len(uni) < 700:
        sys.exit(f"universe too small ({len(uni)}); keeping previous data")
    tickers = sorted(uni)
    if a.limit:
        # keep a spread: all Dow + Nasdaq first, then fill from the rest
        pri = [t for t in tickers if set(uni[t]["indexes"]) & {"dow", "ndx"}]
        tickers = sorted(set(pri + [t for t in tickers if t not in pri][: max(0, a.limit - len(pri))]))[: max(a.limit, len(pri))]

    # fundamentals (a watchdog stops waiting on any request that hangs)
    infos, fail = {}, {}
    ex = cf.ThreadPoolExecutor(a.workers)
    futs = {ex.submit(fetch_info, t, use_cache): t for t in tickers}
    done_n = 0
    try:
        for f in cf.as_completed(futs, timeout=max(600, len(tickers) * 1.5)):
            t = futs[f]; done_n += 1
            try:
                d, src = f.result()
            except Exception as e:
                d, src = None, str(e)[:60]
            if d:
                infos[t] = d
            else:
                fail[t] = src
            if done_n % 100 == 0:
                log(f"fundamentals {done_n}/{len(tickers)} ok={len(infos)} failed={len(fail)}")
    except cf.TimeoutError:
        for f, t in futs.items():
            if not f.done():
                fail[t] = "timed out"
        log(f"watchdog: gave up on {sum(1 for f in futs if not f.done())} hung requests")
    ex.shutdown(wait=False, cancel_futures=True)
    if fail:   # one slow, sequential retry pass for anything that failed (usually transient rate limits)
        log(f"retrying {len(fail)} failed tickers after a pause")
        time.sleep(10)
        for t in list(fail):
            d, src = fetch_info(t, use_cache)
            if d:
                infos[t] = d; del fail[t]
            else:
                fail[t] = src
    log(f"fundamentals done: ok={len(infos)} failed={len(fail)}")
    SOURCES_USED.append("Yahoo Finance via yfinance: fundamentals, analyst targets, price history, news")
    if fail:
        SOURCES_FAILED.append(f"Yahoo fundamentals unavailable for {len(fail)} tickers: {', '.join(sorted(fail)[:25])}")

    prices = fetch_prices(sorted(infos))
    rows, dropped = [], {"no_price": [], "stale": [], "no_data": [], "etf_or_other": []}
    latest = max((s.index[-1] for s in prices.values()), default=None)
    for t in sorted(infos):
        info = infos[t]
        if (info.get("quoteType") or "EQUITY") != "EQUITY":
            dropped["etf_or_other"].append(t); continue
        if t not in prices:
            dropped["no_price"].append(t); continue
        px, pd_, m6, m12 = momentum(prices[t])
        if (latest - prices[t].index[-1]).days > 4:
            dropped["stale"].append(t); continue
        ip = num(info.get("currentPrice") or info.get("regularMarketPrice"))
        if not np.isnan(ip) and abs(ip / px - 1) > 0.25:
            NOTES.append(f"{t}: Yahoo quote {ip} vs last close {px:.2f} differ >25%; using last close")
        rows.append(derive(t, uni[t], info, px, pd_, m6, m12))
    log(f"{len(rows)} stocks with price+fundamentals; dropped: " + ", ".join(f"{k}={len(v)}" for k, v in dropped.items()))

    df = pd.DataFrame(rows)
    df = df[df["sector"].notna()].reset_index(drop=True)
    # collapse dual share classes (same company, same revenue/FCF): keep the more liquid line
    info_vol = {t: num(infos[t].get("averageVolume")) for t in df["ticker"]}
    ks = lambda c, nd: df[c].round(nd).map(lambda v: "na" if pd.isna(v) else f"{v:.4f}")
    df["_key"] = df["name"].astype(str).str.split().str[0].str.lower() + "|" + df["sector"].astype(str) + "|" + df["fcf"].round(-4).map(lambda v: "na" if pd.isna(v) else f"{v:.0f}") + "|" + ks("op_m", 4) + "|" + ks("net_m", 4) + "|" + ks("rev_g", 4)
    df["_vol"] = df["ticker"].map(info_vol).fillna(0)
    df = df.sort_values("_vol", ascending=False)
    dup = df.duplicated("_key", keep="first") & df["fcf"].notna() & df["op_m"].notna() & df["net_m"].notna()
    alt = df[dup].groupby("_key")["ticker"].apply(list).to_dict()
    removed = df[dup]["ticker"].tolist()

    df["alt"] = df["_key"].map(lambda k: alt.get(k, []))
    for _, r in df[dup].iterrows():     # merge index tags of the removed line into the kept line
        keep = df[(df["_key"] == r["_key"]) & ~dup].index
        for k in keep:
            df.at[k, "indexes"] = sorted(set(df.at[k, "indexes"]) | set(r["indexes"]))
    df = df[~dup].drop(columns=["_key", "_vol"]).reset_index(drop=True)
    log(f"merged duplicate share classes: {removed}")

    df = score_block(df, QG, "q")
    df = score_block(df, VAL, "v")
    # a score is only shown when enough of its inputs exist
    df.loc[df["q_cov"] < 0.6, "q"] = np.nan
    df.loc[df["v_cov"] < 0.5, "v"] = np.nan
    df["combined"] = (W_COMBINED[0] * df["q"] + W_COMBINED[1] * df["v"])

    stocks = []
    for _, r in df.iterrows():
        d = r.to_dict()
        d["reasons"] = reasons(d)
        stocks.append(d)
    out_stocks = []
    for d in stocks:
        o = {k: clean(d.get(k), 4) for k in ("ticker", "name", "sector", "industry", "price", "price_date", "mcap", "n_analysts", "rev_g", "eps_g", "gross_m", "op_m",
                                           "net_m", "roe", "fcf", "fcf_m", "de", "nde", "fwd_pe", "peg", "pfcf", "target", "upside", "rating", "m6", "m12", "div_y", "beta")}
        o["indexes"] = list(d["indexes"]); o["alt"] = list(d["alt"])
        for k in ("q", "v", "combined", "s_growth", "s_profitability", "s_balance", "s_momentum", "s_valuation", "s_upside"):
            o[k] = clean(d.get(k), 1)
        o["pct"] = {m: clean(d.get("p_" + m), 0) for m in ("rev_g", "eps_g", "op_m", "roe", "fcf_m", "nde", "de", "m6", "m12", "fwd_pe", "peg", "pfcf", "upside")}
        o["reasons"] = d["reasons"]
        out_stocks.append(o)

    lists = build_lists(out_stocks)
    # news for every stock that appears in any list
    need = set()
    for L in lists.values():
        need |= set(L["top10"]) | set(L["undervalued"]) | set(L["under25"])
        for v in list(L["sectors"].values()) + list(L["industries"].values()):
            need |= set(v)
    byt = {s["ticker"]: s for s in out_stocks}
    log(f"fetching news for {len(need)} stocks")
    news, nsrc = {}, {}
    ex2 = cf.ThreadPoolExecutor(a.workers)
    nf = {ex2.submit(fetch_news, t, byt[t]["name"], use_cache): t for t in sorted(need)}
    try:
        for f in cf.as_completed(nf, timeout=max(300, len(nf) * 2)):
            t = nf[f]
            try:
                news[t], nsrc[t] = f.result()
            except Exception:
                news[t], nsrc[t] = [], "error"
    except cf.TimeoutError:
        log("watchdog: news timed out for some tickers")
    for t in need:
        news.setdefault(t, []); nsrc.setdefault(t, "timeout")
    ex2.shutdown(wait=False, cancel_futures=True)
    from collections import Counter
    nc = Counter(nsrc.values())
    log("news sources:", dict(nc), "| with <3 headlines:", sum(1 for v in news.values() if len(v) < 3))
    SOURCES_USED.append("Yahoo Finance news (via yfinance); Google News RSS fallback" + ("; Finnhub fallback" if os.environ.get("FINNHUB_API_KEY") else ""))

    now = dt.datetime.now(dt.timezone.utc)
    meta = {"generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "prices_as_of": latest.date().isoformat() if latest is not None else None,
            "universe_size": len(uni), "scored": int(df["combined"].notna().sum()), "stocks": len(out_stocks),
            "indexes": IDX, "weights": {"quality_growth": {k: v[0] for k, v in QG.items()}, "value": {k: v[0] for k, v in VAL.items()}, "combined": {"quality_growth": W_COMBINED[0], "value": W_COMBINED[1]}},
            "sources": SOURCES_USED, "sources_failed": SOURCES_FAILED, "notes": NOTES[:20],
            "dropped": {k: len(v) for k, v in dropped.items()}, "merged_share_classes": removed,
            "runtime_sec": round(time.time() - T0, 1), "news_sources": dict(nc)}
    # sanity gates: do not overwrite good data with a broken run
    if len(out_stocks) < 0.7 * len(uni) and not a.limit:
        sys.exit(f"only {len(out_stocks)}/{len(uni)} stocks usable; keeping previous data")
    if not lists["all"]["top10"] or len(lists["all"]["top10"]) < 8:
        sys.exit("top-10 list too short; keeping previous data")
    json.dump({"meta": meta, "lists": lists, "stocks": out_stocks}, open(os.path.join(a.out, "picks.json"), "w"), separators=(",", ":"))
    json.dump({"generated_at": meta["generated_at"], "news": news}, open(os.path.join(a.out, "news.json"), "w"), separators=(",", ":"))
    log(f"wrote {a.out}/picks.json ({os.path.getsize(os.path.join(a.out,'picks.json'))//1024} KB), news.json; runtime {time.time()-T0:.0f}s")
    print("TOP 10:")
    for i, t in enumerate(lists["all"]["top10"], 1):
        s = byt[t]; print(f"{i:2d}. {t:6s} {s['name'][:28]:28s} {s['sector'][:18]:18s} combined {s['combined']:.1f}  Q {s['q']:.1f}  V {s['v']:.1f}")

if __name__ == "__main__":
    try:
        main()
        sys.stdout.flush()
        os._exit(0)          # don't wait on any hung worker threads
    except SystemExit as e:
        sys.stdout.flush(); sys.stderr.flush()
        os._exit(e.code if isinstance(e.code, int) else (1 if e.code else 0))
