"""All 24 indicators of the screenshots, optimised and combined; judged only on data the optimiser never saw.

Walk-forward: for each test block, indicator settings, stop/target and entry threshold are chosen from
the data BEFORE it, then applied to it. Writes azim_market_models.json and azim_market_report.txt.
"""
import datetime as dt
import json
import lzma
import struct
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import requests

import azim_market_core as M

HOLD = 96
EXITS = [(sl, rr) for sl in (1.0, 1.5, 2.0, 3.0) for rr in (1.0, 1.5, 2.0)]
HISTORY = {"5m": 60000, "15m": 70000, "1h": 36000, "4h": 13000}
FEE = {"BTC": 0.001, "XAU": 0.00012}     # round trip as a share of price (gold: about 0.4 dollars)
PAIR = {"BTC": "BTCUSDT", "XAU": "PAXGUSDT"}
W = np.lib.stride_tricks.sliding_window_view


def history(pair, tf, limit):
    rows, end = [], None
    while len(rows) < limit:
        p = {"symbol": pair, "interval": tf, "limit": 1000}
        if end:
            p["endTime"] = end
        got = M.get_json(M.BINANCE, p)
        if not got:
            break
        rows = got + rows
        end = got[0][0] - 1
    a = np.array([[r[0] // 1000, r[1], r[2], r[3], r[4], r[5]] for r in rows if r[6] < time.time() * 1000], float)
    return {"t": a[:, 0].astype(np.int64), "o": a[:, 1], "h": a[:, 2], "l": a[:, 3], "c": a[:, 4], "v": a[:, 5]}


DUKA = "https://datafeed.dukascopy.com/datafeed/XAUUSD/{}/{:02d}/{:02d}/BID_candles_min_1.bi5"


def duka_day(day, stop_at):
    """One day of 1-minute candles. None = not fetched (server slow or time budget used up)."""
    for attempt in range(3):
        if time.time() > stop_at:
            return None
        try:
            r = requests.get(DUKA.format(day.year, day.month - 1, day.day), headers=M.UA, timeout=(6, 10))
            if r.status_code == 404:
                return []
            r.raise_for_status()
            raw = lzma.decompress(r.content) if r.content else b""
            start = int(dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc).timestamp())
            return [(start + s, op / 1000, hi / 1000, lo / 1000, cl / 1000, vol)
                    for s, op, cl, lo, hi, vol in struct.iter_unpack(">IIIIIf", raw) if vol > 0]
        except Exception as e:
            error = e
            time.sleep(2 * (attempt + 1))
    print("day failed", day, type(error).__name__, str(error)[:80], flush=True)
    return None


def duka_minutes(days=1100, budget=14 * 60):
    """Newest days first, so a slow server still leaves an unbroken recent history."""
    today = dt.date.today()
    wanted = [today - dt.timedelta(d) for d in range(1, days + 1)]
    wanted = [d for d in wanted if d.weekday() != 5]
    stop_at = time.time() + budget
    rows, missing = [], 0
    with ThreadPoolExecutor(8) as pool:
        for i in range(0, len(wanted), 40):
            got = list(pool.map(lambda d: duka_day(d, stop_at), wanted[i:i + 40]))
            missing += sum(x is None for x in got)
            rows += [row for chunk in got if chunk for row in chunk]
            print("real gold: days asked", i + len(got), "candles", len(rows), "missing", missing, flush=True)
            if time.time() > stop_at or missing > 60:
                break
    if len(rows) < 100000:
        raise ValueError(f"only {len(rows)} real candles")
    a = np.array(sorted(rows), float)
    return {"t": a[:, 0].astype(np.int64), "o": a[:, 1], "h": a[:, 2], "l": a[:, 3], "c": a[:, 4], "v": a[:, 5]}


def merge(b, sec):
    key = b["t"] // sec * sec
    starts = np.flatnonzero(np.r_[True, key[1:] != key[:-1]])
    out = M.resample(b, sec)
    out["v"] = np.add.reduceat(b["v"], starts)
    return out


def roll(x, n, fn):
    out = np.full(len(x), np.nan)
    out[n - 1:] = fn(W(x, n), axis=1)
    return out


def rsum(x, n):
    return roll(x, n, np.sum)


def wma(x, n):
    out = np.full(len(x), np.nan)
    w = np.arange(1, n + 1, dtype=float)
    out[n - 1:] = W(x, n) @ w / w.sum()
    return out


def safe(x):
    return np.where(np.abs(x) < 1e-12, 1e-12, x)


def psar(h, l, step, top):
    side = np.ones(len(h))
    sar, ep, af, s = l[0], h[0], step, 1
    for i in range(1, len(h)):
        sar += af * (ep - sar)
        if s > 0:
            sar = min(sar, l[i - 1], l[max(i - 2, 0)])
            if l[i] < sar:
                s, sar, ep, af = -1, ep, l[i], step
            elif h[i] > ep:
                ep, af = h[i], min(top, af + step)
        else:
            sar = max(sar, h[i - 1], h[max(i - 2, 0)])
            if h[i] > sar:
                s, sar, ep, af = 1, ep, h[i], step
            elif l[i] < ep:
                ep, af = l[i], min(top, af + step)
        side[i] = s
    return side


def features(b):
    """{indicator: {setting: array}}; every value uses only candles up to its own."""
    o, h, l, c, v, t = (b[k] for k in ("o", "h", "l", "c", "v", "t"))
    n = len(c)
    a = safe(M.atr(b))
    tp = (h + l + c) / 3
    f = {}

    def add(name, settings, fn):
        f[name] = {str(s): np.clip(np.nan_to_num(fn(s)), -8, 8) for s in settings}

    add("RSI", (7, 14, 30), lambda p: (M.rsi(c, p) - 50) / 20)
    add("MACD", ((8, 17, 9), (12, 26, 9), (24, 52, 18)),
        lambda p: ((M.ema(c, p[0]) - M.ema(c, p[1])) - M.ema(M.ema(c, p[0]) - M.ema(c, p[1]), p[2])) / a)
    add("EMA", (20, 50, 200), lambda p: (c - M.ema(c, p)) / a / 3)
    add("SMA", (20, 50, 200), lambda p: (c - M.sma(c, p)) / a / 3)
    add("WMA", (20, 50, 100), lambda p: (c - wma(c, p)) / a / 3)
    add("Bollinger", (20, 50), lambda p: (c - M.sma(c, p)) / safe(2 * roll(c, p, np.std)))
    add("ATR", (50, 200), lambda p: a / safe(M.sma(a, p)) - 1)
    add("VWAP", (48, 96, 288), lambda p: (c - rsum(tp * v, p) / safe(rsum(v, p))) / a / 3)

    def ichimoku(p):
        x, y, z = p
        mid = lambda k: (roll(h, k, np.max) + roll(l, k, np.min)) / 2
        conv, base, far = mid(x), mid(y), mid(z)
        cloud = (conv + base) / 2 + far
        past = np.r_[np.full(y, np.nan), cloud[:-y]] / 2
        return (c - past) / a / 4 + (conv - base) / a / 2

    add("Ichimoku", ((9, 26, 52), (20, 60, 120)), ichimoku)

    def stoch(x, hi, lo, k):
        return (x - roll(lo, k, np.min)) / safe(roll(hi, k, np.max) - roll(lo, k, np.min))

    add("Stochastic", (14, 28), lambda p: (stoch(c, h, l, p) - 0.5) * 2)

    def dmi(p):
        up, dn = np.diff(h, prepend=h[0]), -np.diff(l, prepend=l[0])
        tr = safe(M.rma(M.true_range(b), p))
        plus = M.rma(np.where((up > dn) & (up > 0), up, 0.0), p) / tr
        minus = M.rma(np.where((dn > up) & (dn > 0), dn, 0.0), p) / tr
        return (plus - minus) * M.adx(b, p) / 10

    add("ADX", (14, 28), dmi)
    add("Supertrend", ((10, 2), (10, 3), (20, 4)), lambda p: M.supertrend(b, *p)[1])
    obv = np.cumsum(np.sign(np.diff(c, prepend=c[0])) * v)
    add("OBV", (20, 50), lambda p: (obv - M.ema(obv, p)) / safe(rsum(v, p)) * 4)

    def cci(p):
        return M.cci(b, p) / 100

    add("CCI", (20, 50, 100), cci)
    flow = tp * v
    up_tp = np.diff(tp, prepend=tp[0]) > 0
    add("MFI", (14, 30), lambda p: (rsum(np.where(up_tp, flow, 0), p) / safe(rsum(flow, p)) - 0.5) * 4)
    add("PSAR", ((0.02, 0.2), (0.01, 0.1)), lambda p: psar(h, l, *p))
    add("SMV", (20, 50), lambda p: v / safe(M.sma(v, p)) * np.sign(c - o))
    add("ROC", (10, 20, 50), lambda p: (c - np.r_[np.full(p, np.nan), c[:-p]]) / a / np.sqrt(p))
    mfv = ((c - l) - (h - c)) / safe(h - l) * v
    add("CMF", (20, 50), lambda p: rsum(mfv, p) / safe(rsum(v, p)) * 4)
    add("Donchian", (20, 55), lambda p: (stoch(c, h, l, p) - 0.5) * 2)
    add("Keltner", (20, 50), lambda p: (c - M.ema(c, p)) / a / 2)

    def stochrsi(p):
        r = M.rsi(c, p)
        return (M.sma(np.nan_to_num(stoch(r, r, r, p), nan=0.5), 3) - 0.5) * 2

    add("StochRSI", (14, 28), stochrsi)

    def aroon(p):
        out = np.full(n, np.nan)
        out[p:] = (np.argmax(W(h, p + 1), axis=1) - np.argmin(W(l, p + 1), axis=1)) / p
        return out

    add("Aroon", (14, 25, 50), aroon)
    day = t // 86400
    starts = np.flatnonzero(np.r_[True, day[1:] != day[:-1]])
    ends = np.r_[starts[1:], n]
    piv = (np.maximum.reduceat(h, starts) + np.minimum.reduceat(l, starts) + c[ends - 1]) / 3
    prev = np.repeat(np.r_[np.nan, piv[:-1]], ends - starts)
    add("Pivot", ("day",), lambda p: (c - prev) / a / 4)
    assert len(f) == 24, len(f)
    return f


def outcomes(sym, b, a, side, sl_atr, rr):
    """R (after fee) and holding length of a trade opened at every close. NaN when not finished yet.
    A candle touching both stop and target counts as the stop; a gap through the stop fills at the open."""
    c, n = b["c"], len(b["c"])
    r, dur = np.full(n, np.nan), np.full(n, HOLD)
    m = n - HOLD
    if m <= 0:
        return r, dur
    risk = sl_atr * a[:m]
    sl, tp = c[:m] - side * risk, c[:m] + side * risk * rr
    hi, lo, op = W(b["h"][1:], HOLD)[:m], W(b["l"][1:], HOLD)[:m], W(b["o"][1:], HOLD)[:m]
    hs = (lo <= sl[:, None]) if side > 0 else (hi >= sl[:, None])
    ht = (hi >= tp[:, None]) if side > 0 else (lo <= tp[:, None])
    i_s = np.where(hs.any(1), hs.argmax(1), HOLD)
    i_t = np.where(ht.any(1), ht.argmax(1), HOLD)
    rows = np.arange(m)
    fill = op[rows, np.minimum(i_s, HOLD - 1)]
    stop_px = np.where((fill - sl) * side < 0, fill, sl)
    res = (c[HOLD:HOLD + m] - c[:m]) * side / risk
    res = np.where(i_t < i_s, rr, res)
    res = np.where((i_s <= i_t) & (i_s < HOLD), (stop_px - c[:m]) * side / risk, res)
    r[:m] = res - FEE[sym] * c[:m] / risk
    dur[:m] = np.minimum(np.minimum(i_s, i_t) + 1, HOLD)
    return r, dur


def trades(idx_from, idx_to, pl, ps, thr, long, short):
    """One trade at a time. Returns [(index, side, R)]."""
    out, free = [], idx_from
    want = np.flatnonzero(np.maximum(pl[idx_from:idx_to], ps[idx_from:idx_to]) > thr) + idx_from
    for i in want:
        if i < free:
            continue
        side = 1 if pl[i] >= ps[i] else -1
        r, dur = (long if side > 0 else short)
        if np.isnan(r[i]):
            continue
        out.append((int(i), side, float(r[i])))
        free = i + dur[i] + 1
    return out


def fit(sym, b, f, a, table, lo, hi, open_mask):
    """Choose indicator settings, exit and threshold using candles [lo, hi) only."""
    end = hi - HOLD - 1          # labels near the end would look into the test block
    span = np.arange(lo, end)
    span = span[open_mask[span]]
    ref = table[(1.5, 2.0)]
    target = ref[0][0][span] - ref[1][0][span]
    target = target - target.mean()
    choice = {}
    for name, sets in f.items():
        def strength(k):
            x = sets[k][span]
            x = x - x.mean()
            d = np.sqrt((x * x).sum() * (target * target).sum())
            return abs((x * target).sum() / d) if d else 0
        choice[name] = max(sets, key=strength)
    X = np.column_stack([f[k][choice[k]] for k in f])
    mean, std = X[span].mean(0), X[span].std(0)
    std = np.where(std < 1e-9, 1, std)
    Z = np.column_stack([np.ones(len(X)), np.clip((X - mean) / std, -4, 4)])
    A = Z[span]
    pen = np.eye(A.shape[1]) * len(span) * 0.02
    pen[0, 0] = 0
    inv = np.linalg.solve(A.T @ A + pen, A.T)
    best = None
    for ex in EXITS:
        long, short = table[ex]
        wl, ws = inv @ long[0][span], inv @ short[0][span]
        pl, ps = Z @ wl, Z @ ws
        both = np.maximum(pl[span], ps[span])
        for q in (0.9, 0.95, 0.98):
            thr = float(np.quantile(both, q))
            tr = trades(lo, end, np.where(open_mask, pl, -9), np.where(open_mask, ps, -9), thr, long, short)
            if len(tr) < 40:
                continue
            rs = np.array([x[2] for x in tr])
            score = rs.mean() / (rs.std() + 1e-9) * np.sqrt(len(rs))
            if best is None or score > best[0]:
                best = (score, ex, thr, wl, ws)
    if best is None:
        return None
    _, ex, thr, wl, ws = best
    return {"choice": choice, "exit": ex, "thr": thr, "wl": wl, "ws": ws, "mean": mean, "std": std, "Z": Z}


def walk_forward(sym, b, folds=8, start=0.4):
    f, a = features(b), M.atr(b)
    n = len(b["c"])
    table = {ex: (outcomes(sym, b, a, 1, *ex), outcomes(sym, b, a, -1, *ex)) for ex in EXITS}
    open_mask = np.ones(n, bool)
    if sym == "XAU":
        open_mask = np.array([M.market_open("XAU", t) for t in b["t"]])
    warm = 320
    edges = np.linspace(int(n * start), n - HOLD, folds + 1).astype(int)
    oos, free = [], 0
    for k in range(folds):
        lo, hi = edges[k], edges[k + 1]
        m = fit(sym, b, f, a, table, max(warm, lo - int(n * start)), lo, open_mask)
        if m is None:
            continue
        pl, ps = m["Z"] @ m["wl"], m["Z"] @ m["ws"]
        long, short = table[m["exit"]]
        got = trades(max(lo, free), hi, np.where(open_mask, pl, -9), np.where(open_mask, ps, -9), m["thr"], long, short)
        if got:
            i, side, _ = got[-1]
            free = i + (long if side > 0 else short)[1][i] + 1
        oos += [(int(b["t"][i]), side, r) for i, side, r in got]
    live = fit(sym, b, f, a, table, max(warm, n - int(n * start)), n, open_mask)
    return oos, live


def judge(oos):
    rs = [x[2] for x in oos]
    s = M.stats(rs)
    half = len(rs) // 2
    s["first"], s["second"] = round(sum(rs[:half]), 1), round(sum(rs[half:]), 1)
    dd = peak = acc = 0.0
    for r in rs:
        acc += r
        peak = max(peak, acc)
        dd = max(dd, peak - acc)
    s["drawdown"] = round(dd, 1)
    s["avg"] = round(float(np.mean(rs)), 3) if rs else 0
    s["t"] = round(float(np.mean(rs) / (np.std(rs) + 1e-9) * np.sqrt(len(rs))), 2) if len(rs) > 1 else 0
    s["approved"] = bool(s["n"] >= 60 and (s["pf"] or 0) >= 1.15 and s["first"] > 0 and s["second"] > 0 and s["t"] >= 1.5)
    return s


def main():
    models, lines = {}, []
    real = None
    try:
        real = duka_minutes()
    except Exception as e:
        lines.append(f"real gold data failed: {type(e).__name__} {e}")
    for sym, source in (("XAU", "real"), ("XAU", "token"), ("BTC", "binance")):
        for tf, limit in HISTORY.items():
            try:
                if source == "real":
                    b = merge(real, {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400}[tf])
                    b = {k: v[-limit:] for k, v in b.items()}
                else:
                    b = history(PAIR[sym], tf, limit)
                oos, live = walk_forward(sym, b)
            except Exception as e:
                lines.append(f"{sym} {source} {tf} FAILED {type(e).__name__} {e}")
                print(lines[-1], flush=True)
                continue
            s = judge(oos)
            days = int((b["t"][-1] - b["t"][int(len(b['t']) * 0.4)]) // 86400)
            lines.append(f"{sym} {source} {tf} unseen_days={days} trades={s['n']} win={s['win']}% total={s['total']}R "
                         f"avg={s['avg']} pf={s['pf']} halves={s['first']}/{s['second']} maxDD={s['drawdown']} "
                         f"t={s['t']} exit={live and live['exit']} {'APPROVED' if s['approved'] else 'rejected'}")
            print(lines[-1], flush=True)
            if live:
                models[f"{sym}:{source}:{tf}"] = {"stats": s, "exit": live["exit"], "thr": live["thr"], "choice": live["choice"],
                                         "wl": live["wl"].tolist(), "ws": live["ws"].tolist(),
                                         "mean": live["mean"].tolist(), "std": live["std"].tolist()}
    out = sys.argv[1] if len(sys.argv) > 1 else "."
    with open(f"{out}/azim_market_models.json", "w") as fh:
        json.dump(models, fh)
    with open(f"{out}/azim_market_report.txt", "w") as fh:
        fh.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
