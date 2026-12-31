"""azim_market_core: data, indicators, paper signals, backtest and chart for the Azim market bot."""
import datetime as dt
import os
import time

import numpy as np
import requests

UA = {"User-Agent": "Mozilla/5.0 (azim-market-bot)"}
BINANCE = "https://data-api.binance.vision/api/v3/klines"
SWISSQUOTE = "https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/XAU/USD"
TWELVE = "https://api.twelvedata.com/time_series"

SYMBOLS = {"XAU": {"fa": "طلا", "pair": "PAXGUSDT"}, "BTC": {"fa": "بیت‌کوین", "pair": "BTCUSDT"}}
TFS = {"5m": {"fa": "۵ دقیقه", "sec": 300}, "1h": {"fa": "۱ ساعته", "sec": 3600}, "4h": {"fa": "۴ ساعته", "sec": 14400}}
METHODS = {"trend": "روند (سوپرترند و EMA200)", "revert": "برگشت (RSI و بولینگر)", "break": "شکست (کانال ۲۰ کندل و ADX)"}
STOP_ATR, TARGET_R, MAX_BARS = 1.5, 2.0, 96


def cost(sym, price):
    """Round-trip cost in price units (spread/commission)."""
    return 0.3 if sym == "XAU" else price * 0.001


def get_json(url, params=None, tries=3):
    for i in range(tries):
        try:
            r = requests.get(url, params=params, headers=UA, timeout=25)
            r.raise_for_status()
            return r.json()
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))


def to_bars(rows):
    a = np.array(rows, dtype=float)
    return {"t": a[:, 0].astype(np.int64), "o": a[:, 1], "h": a[:, 2], "l": a[:, 3], "c": a[:, 4]}


def cut(bars, mask):
    return {k: v[mask] for k, v in bars.items()}


def binance(pair, tf, limit):
    rows, end = [], None
    while len(rows) < limit:
        p = {"symbol": pair, "interval": tf, "limit": min(1000, limit - len(rows))}
        if end:
            p["endTime"] = end
        got = get_json(BINANCE, p)
        if not got:
            break
        rows = got + rows
        end = got[0][0] - 1
        if len(got) < p["limit"]:
            break
    return to_bars([[r[0] // 1000, r[1], r[2], r[3], r[4]] for r in rows])


def resample(bars, sec):
    key = bars["t"] // sec * sec
    starts = np.flatnonzero(np.r_[True, key[1:] != key[:-1]])
    ends = np.r_[starts[1:], len(key)]
    return {"t": key[starts], "o": bars["o"][starts],
            "h": np.maximum.reduceat(bars["h"], starts), "l": np.minimum.reduceat(bars["l"], starts),
            "c": bars["c"][ends - 1]}


def gold_spot():
    best = get_json(SWISSQUOTE, tries=2)[0]["spreadProfilePrices"][0]
    return (best["bid"] + best["ask"]) / 2


def market_open(sym, t):
    """Gold trades from Sunday 23:00 to Friday 21:00 UTC (roughly); crypto always."""
    if sym != "XAU":
        return True
    d = dt.datetime.fromtimestamp(t, dt.timezone.utc)
    w, h = d.weekday(), d.hour
    return not (w == 5 or (w == 4 and h >= 21) or (w == 6 and h < 23))


class Feed:
    """Candles per run, cached. Gold: Twelve Data if a key exists, else PAXG shifted to the spot quote."""

    def __init__(self):
        self.cache = {}
        self.source = {"BTC": "Binance"}
        self.key = os.environ.get("AZIM_TWELVE_KEY", "").strip()

    def _twelve_gold(self):
        if "tw" not in self.cache:
            j = get_json(TWELVE, {"symbol": "XAU/USD", "interval": "5min", "outputsize": 5000,
                                  "timezone": "UTC", "order": "ASC", "apikey": self.key}, tries=2)
            rows = []
            for v in j["values"]:
                t = dt.datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
                rows.append([int(t.timestamp()), v["open"], v["high"], v["low"], v["close"]])
            self.cache["tw"] = to_bars(rows)
        return self.cache["tw"]

    def bars(self, sym, tf):
        """Candles including the still-forming one (last)."""
        k = (sym, tf)
        if k in self.cache:
            return self.cache[k]
        if sym == "XAU" and self.key:
            try:
                b = self._twelve_gold()
                b = b if tf == "5m" else resample(b, TFS[tf]["sec"])
                self.source["XAU"] = "Twelve Data"
                self.cache[k] = b
                return b
            except Exception as e:
                print("twelve data failed:", type(e).__name__, str(e)[:100])
        b = binance(SYMBOLS[sym]["pair"], tf, 1000)
        if sym == "XAU":
            self.source["XAU"] = "PAXG (توکنِ طلا)"
            try:
                if not market_open("XAU", time.time()):
                    raise ValueError("closed")
                if "shift" not in self.cache:
                    last5 = b["c"][-1] if tf == "5m" else binance("PAXGUSDT", "5m", 1)["c"][-1]
                    shift = gold_spot() - last5
                    if abs(shift) > last5 * 0.03:
                        raise ValueError("spot quote too far")
                    self.cache["shift"] = shift
                for f in "ohlc":
                    b[f] = b[f] + self.cache["shift"]
                self.source["XAU"] = "PAXG تنظیم‌شده با قیمتِ لحظه‌ایِ طلا"
            except Exception as e:
                print("gold spot not used:", e)
        self.cache[k] = b
        return b

    def closed(self, sym, tf):
        b = self.bars(sym, tf)
        return cut(b, b["t"] + TFS[tf]["sec"] <= time.time())


# ---------- indicators (each value uses only candles up to itself) ----------
def sma(x, n):
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        out[n - 1:] = np.lib.stride_tricks.sliding_window_view(x, n).mean(axis=1)
    return out


def ema(x, n, alpha=None):
    a = alpha or 2 / (n + 1)
    out = np.empty(len(x))
    out[0] = x[0]
    for i in range(1, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


def rma(x, n):
    return ema(x, n, 1 / n)


def rsi(c, n=14):
    d = np.diff(c, prepend=c[0])
    up, dn = rma(np.maximum(d, 0), n), rma(np.maximum(-d, 0), n)
    return 100 - 100 / (1 + up / np.where(dn == 0, 1e-12, dn))


def true_range(b):
    pc = np.r_[b["c"][0], b["c"][:-1]]
    return np.maximum(b["h"] - b["l"], np.maximum(abs(b["h"] - pc), abs(b["l"] - pc)))


def atr(b, n=14):
    return rma(true_range(b), n)


def bollinger(c, n=20, k=2.0):
    mid = sma(c, n)
    sd = np.full(len(c), np.nan)
    if len(c) >= n:
        sd[n - 1:] = np.lib.stride_tricks.sliding_window_view(c, n).std(axis=1)
    return mid - k * sd, mid, mid + k * sd


def supertrend(b, n=10, mult=3.0):
    a, c = atr(b, n), b["c"]
    mid = (b["h"] + b["l"]) / 2
    up, dn = mid + mult * a, mid - mult * a
    line, side = np.empty(len(c)), np.ones(len(c))
    for i in range(1, len(c)):
        if c[i - 1] <= up[i - 1]:
            up[i] = min(up[i], up[i - 1])
        if c[i - 1] >= dn[i - 1]:
            dn[i] = max(dn[i], dn[i - 1])
        side[i] = 1 if c[i] > up[i - 1] else -1 if c[i] < dn[i - 1] else side[i - 1]
    for i in range(len(c)):
        line[i] = dn[i] if side[i] > 0 else up[i]
    return line, side


def macd(c):
    m = ema(c, 12) - ema(c, 26)
    s = ema(m, 9)
    return m, s, m - s


def stochastic(b, n=14):
    k = np.full(len(b["c"]), np.nan)
    if len(k) >= n:
        hi = np.lib.stride_tricks.sliding_window_view(b["h"], n).max(axis=1)
        lo = np.lib.stride_tricks.sliding_window_view(b["l"], n).min(axis=1)
        k[n - 1:] = 100 * (b["c"][n - 1:] - lo) / np.where(hi == lo, 1e-12, hi - lo)
    return k, sma(np.nan_to_num(k, nan=50.0), 3)


def cci(b, n=20):
    tp = (b["h"] + b["l"] + b["c"]) / 3
    out = np.full(len(tp), np.nan)
    if len(tp) >= n:
        w = np.lib.stride_tricks.sliding_window_view(tp, n)
        m = w.mean(axis=1)
        md = abs(w - m[:, None]).mean(axis=1)
        out[n - 1:] = (tp[n - 1:] - m) / (0.015 * np.where(md == 0, 1e-12, md))
    return out


def adx(b, n=14):
    up = np.diff(b["h"], prepend=b["h"][0])
    dn = -np.diff(b["l"], prepend=b["l"][0])
    tr = rma(true_range(b), n)
    tr = np.where(tr == 0, 1e-12, tr)
    p = 100 * rma(np.where((up > dn) & (up > 0), up, 0.0), n) / tr
    m = 100 * rma(np.where((dn > up) & (dn > 0), dn, 0.0), n) / tr
    return rma(100 * abs(p - m) / np.where(p + m == 0, 1e-12, p + m), n)


# ---------- signals ----------
def signals(b):
    """{method: array of +1 buy / -1 sell / 0}, decided at the close of each candle (no repaint)."""
    c, n = b["c"], len(b["c"])
    out = {m: np.zeros(n, dtype=int) for m in METHODS}
    if n < 220:
        return out
    e200, r, (lo, _, up) = ema(c, 200), rsi(c), bollinger(c)
    _, side = supertrend(b)
    x = adx(b)
    flip = np.r_[0, np.diff(side)]
    out["trend"][(flip > 0) & (c > e200)] = 1
    out["trend"][(flip < 0) & (c < e200)] = -1
    pr, pc, plo, pup = np.r_[50, r[:-1]], np.r_[c[0], c[:-1]], np.r_[np.nan, lo[:-1]], np.r_[np.nan, up[:-1]]
    out["revert"][(pr < 30) & (r >= 30) & (pc <= plo * 1.001)] = 1
    out["revert"][(pr > 70) & (r <= 70) & (pc >= pup * 0.999)] = -1
    hi = np.full(n, np.nan)
    low = np.full(n, np.nan)
    hi[20:] = np.lib.stride_tricks.sliding_window_view(b["h"], 20).max(axis=1)[:-1]
    low[20:] = np.lib.stride_tricks.sliding_window_view(b["l"], 20).min(axis=1)[:-1]
    out["break"][(c > hi) & (pc <= np.r_[np.nan, hi[:-1]]) & (x > 25)] = 1
    out["break"][(c < low) & (pc >= np.r_[np.nan, low[:-1]]) & (x > 25)] = -1
    for v in out.values():
        v[:200] = 0
    return out


def plan(side, price, a):
    risk = STOP_ATR * a
    return {"side": int(side), "entry": float(price), "sl": float(price - side * risk),
            "tp": float(price + side * risk * TARGET_R)}


def outcome(sym, trade, b, start):
    """Walk candles from index start. Returns (R net of cost, exit index, 'sl'|'tp'|'time') or None if open.
    If one candle touches both stop and target the stop counts (the worse case)."""
    side, entry, sl, tp = trade["side"], trade["entry"], trade["sl"], trade["tp"]
    risk = abs(entry - sl)
    fee = cost(sym, entry) / risk
    for n, i in enumerate(range(start, len(b["c"])), 1):
        worst, best = (b["l"][i], b["h"][i]) if side > 0 else (b["h"][i], b["l"][i])
        if (worst - sl) * side <= 0:
            gap = (b["o"][i] - sl) * side < 0
            px = b["o"][i] if gap else sl
            return (px - entry) * side / risk - fee, i, "sl"
        if (best - tp) * side >= 0:
            return TARGET_R - fee, i, "tp"
        if n >= MAX_BARS:
            return (b["c"][i] - entry) * side / risk - fee, i, "time"
    return None


def backtest(sym, b):
    """Per method: one trade at a time, entry at the signal candle's close."""
    sig, a, res = signals(b), atr(b), {}
    for m, s in sig.items():
        rs, when, free = [], [], 0
        for i in np.flatnonzero(s):
            if i < free or i + 1 >= len(b["c"]) or not market_open(sym, b["t"][i]):
                continue
            o = outcome(sym, plan(s[i], b["c"][i], a[i]), b, i + 1)
            if o is None:
                break
            rs.append(o[0])
            when.append(i)
            free = o[1] + 1
        res[m] = stats(rs)
        half = len(b["c"]) // 2
        res[m]["first"] = round(float(sum(r for r, i in zip(rs, when) if i < half)), 1)
        res[m]["second"] = round(float(sum(r for r, i in zip(rs, when) if i >= half)), 1)
        res[m]["days"] = int((b["t"][-1] - b["t"][0]) // 86400)
    return res


def stats(rs):
    n = len(rs)
    wins = [r for r in rs if r > 0]
    loss = -sum(r for r in rs if r <= 0)
    return {"n": n, "win": round(100 * len(wins) / n) if n else 0, "total": round(float(sum(rs)), 1),
            "pf": round(float(sum(wins) / loss), 2) if loss > 0 else None}


def passed(st):
    """Only methods that were positive after costs in BOTH halves of history, with enough trades."""
    return st["n"] >= 30 and st["first"] > 0 and st["second"] > 0 and (st["pf"] or 0) >= 1.1


def history(sym, tf):
    return binance(SYMBOLS[sym]["pair"], tf, {"5m": 26000, "1h": 9000, "4h": 4500}[tf])


def analysis(b):
    c = b["c"]
    e50, e200, r, x = ema(c, 50), ema(c, 200), rsi(c), adx(b)
    _, side = supertrend(b)
    score = int(np.sign(c[-1] - e200[-1]) + np.sign(e50[-1] - e200[-1]) + side[-1])
    trend = "صعودی" if score >= 2 else "نزولی" if score <= -2 else "بی‌جهت"
    return {"trend": trend, "rsi": float(r[-1]), "adx": float(x[-1]), "atr": float(atr(b)[-1]),
            "high": float(b["h"][-20:].max()), "low": float(b["l"][-20:].min())}


# ---------- chart ----------
INDICATORS = ["RSI", "MACD", "Stochastic", "CCI", "EMA", "Bollinger", "SuperTrend"]


def chart(path, sym, tf, b, ind="RSI", trade=None, count=110):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    bg, grid, up_c, dn_c, text = "#0d0f14", "#232733", "#f2f2f2", "#e8177d", "#c9ced8"
    n = len(b["c"])
    s = max(0, n - count)
    x = np.arange(n - s)
    panel = ind in ("RSI", "MACD", "Stochastic", "CCI")
    fig, axes = plt.subplots(2 if panel else 1, 1, figsize=(9, 6.4), dpi=130, sharex=True, facecolor=bg,
                             gridspec_kw={"height_ratios": [3.2, 1], "hspace": 0.04} if panel else None)
    ax = axes[0] if panel else axes
    for a in (axes if panel else [ax]):
        a.set_facecolor(bg)
        a.grid(color=grid, linewidth=0.6)
        a.tick_params(colors=text, labelsize=8, length=0)
        a.yaxis.tick_right()
        for sp in a.spines.values():
            sp.set_color(grid)
    o, h, l, c = (b[k][s:] for k in "ohlc")
    col = np.where(c >= o, up_c, dn_c)
    ax.vlines(x, l, h, colors=col, linewidth=0.9)
    body = np.maximum(abs(c - o), (h.max() - l.min()) * 0.001)
    ax.bar(x, body, bottom=np.minimum(o, c), color=col, width=0.62)
    if ind == "EMA":
        for p, clr in ((20, "#ffb020"), (50, "#27c7ff"), (200, "#9b7bff")):
            ax.plot(x, ema(b["c"], p)[s:], color=clr, linewidth=1, label=f"EMA {p}")
    if ind == "Bollinger":
        lo, mid, up = bollinger(b["c"])
        ax.plot(x, mid[s:], color="#ffb020", linewidth=1, label="Bollinger 20,2")
        ax.plot(x, up[s:], color="#27c7ff", linewidth=0.8)
        ax.plot(x, lo[s:], color="#27c7ff", linewidth=0.8)
    if ind == "SuperTrend":
        line, side = supertrend(b)
        for sd, clr in ((1, "#2fd67b"), (-1, "#ff4d5e")):
            ax.plot(x, np.where(side[s:] == sd, line[s:], np.nan), color=clr, linewidth=1.4)
    ax.set_xlim(-1, len(x) + 8)
    last = c[-1]
    ax.axhline(last, color=dn_c, linewidth=0.6, linestyle=":")
    ax.annotate(f"{last:,.2f}", (len(x) + 0.5, last), color=bg, fontsize=8, va="center",
                bbox={"boxstyle": "round,pad=0.2", "fc": "#22e3a3", "ec": "none"})
    if trade:
        for key, clr in (("entry", "#c9ced8"), ("sl", "#ff4d5e"), ("tp", "#2fd67b")):
            ax.axhline(trade[key], color=clr, linewidth=0.9, linestyle="--")
            ax.text(0, trade[key], f"{key.upper()} {trade[key]:,.2f}", color=clr, fontsize=8, va="bottom")
    if ind in ("EMA", "Bollinger"):
        ax.legend(loc="upper left", fontsize=7, facecolor=bg, edgecolor=grid, labelcolor=text)
    ax.set_title(f"{sym}USD  {tf}   O {o[-1]:,.2f}  H {h[-1]:,.2f}  L {l[-1]:,.2f}  C {c[-1]:,.2f}",
                 color=text, fontsize=10, loc="left")
    if panel:
        a2 = axes[1]
        levels = []
        if ind == "RSI":
            a2.plot(x, rsi(b["c"])[s:], color="#e0a84a", linewidth=1)
            levels = [30, 70]
        elif ind == "MACD":
            m, sig, hist = macd(b["c"])
            a2.bar(x, hist[s:], color=np.where(hist[s:] >= 0, "#2fd67b", "#ff4d5e"), width=0.62)
            a2.plot(x, m[s:], color="#27c7ff", linewidth=0.9)
            a2.plot(x, sig[s:], color="#ffb020", linewidth=0.9)
        elif ind == "Stochastic":
            k, d = stochastic(b)
            a2.plot(x, k[s:], color="#27c7ff", linewidth=0.9)
            a2.plot(x, d[s:], color="#ffb020", linewidth=0.9)
            levels = [20, 80]
        else:
            a2.plot(x, cci(b)[s:], color="#9b7bff", linewidth=1)
            levels = [-100, 100]
        for v in levels:
            a2.axhline(v, color="#59606e", linewidth=0.7, linestyle="--")
        a2.text(0.005, 0.86, ind, transform=a2.transAxes, color=text, fontsize=8)
    step = max(1, len(x) // 6)
    ticks = x[::step]
    tz = dt.timezone(dt.timedelta(hours=3, minutes=30))
    fmt = "%m-%d %H:%M"
    last_ax = axes[1] if panel else ax
    last_ax.set_xticks(ticks, [dt.datetime.fromtimestamp(int(b["t"][s + i]), tz).strftime(fmt) for i in ticks])
    fig.savefig(path, facecolor=bg, bbox_inches="tight")
    plt.close(fig)
