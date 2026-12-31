"""Offline checks of the market bot (synthetic candles, fake Telegram). Run: python azim_market_test.py"""
import json
import os
import tempfile
import time

import numpy as np

os.environ["AZIM_STATE_DIR"] = tempfile.mkdtemp()
os.environ["AZIM_MARKET_BOT_TOKEN"] = "1:test"
os.environ.pop("AZIM_TWELVE_KEY", None)
import azim_market_core as M
import azim_market_bot as B


def walk(n, sec=300, seed=1, start=3500.0):
    r = np.random.default_rng(seed)
    c = start + np.cumsum(r.normal(0, 2, n))
    o = np.r_[c[0], c[:-1]]
    end = int(time.time()) // sec * sec
    return {"t": end - sec * np.arange(n)[::-1], "o": o, "h": np.maximum(o, c) + r.random(n) * 2,
            "l": np.minimum(o, c) - r.random(n) * 2, "c": c}


b = walk(3000)
full = M.signals(b)
# no repaint: a signal computed without the future equals the one computed with it
for i in [500, 1234, 2000, 2999]:
    part = M.signals(M.cut(b, np.arange(3000) <= i))
    for m in M.METHODS:
        assert part[m][i] == full[m][i], ("repaint", m, i)
assert any(full[m].any() for m in M.METHODS)

# both stop and target inside one candle counts as a loss
two = {"t": np.array([0, 300]), "o": np.array([100.0, 100]), "h": np.array([100.0, 110]),
       "l": np.array([100.0, 90]), "c": np.array([100.0, 100])}
r, i, why = M.outcome("XAU", {"side": 1, "entry": 100.0, "sl": 95.0, "tp": 110.0}, two, 1)
assert why == "sl" and r < -1
assert abs(M.outcome("XAU", {"side": -1, "entry": 100.0, "sl": 111.0, "tp": 91.0}, two, 1)[0] - (2 - 0.3 / 11)) < 1e-9
assert M.resample(walk(48, 300), 3600)["c"][-1] > 0
for m, s in M.backtest("XAU", b).items():
    assert {"n", "win", "total", "first", "second"} <= set(s)

for ind in M.INDICATORS:
    M.chart("/tmp/azim_t.png", "XAU", "5m", b, ind, M.plan(1, b["c"][-1], 4.0))
    assert os.path.getsize("/tmp/azim_t.png") > 10000

sent = []
B.tg = lambda method, data=None, files=None, timeout=60: sent.append((method, data or {})) or {"ok": True, "result": []}
M.Feed.bars = lambda self, sym, tf: walk(1000, M.TFS[tf]["sec"])
B.refresh_news = lambda st, now: None
st = B.load_state()


def upd(data=None, chat=77):
    msg = {"chat": {"id": chat, "type": "private"}}
    if data is None:
        return {"update_id": 1, "message": msg}
    return {"update_id": 2, "callback_query": {"id": "x", "data": data, "message": msg}}


B.handle(st, M.Feed(), upd())
assert B.unseal(st["owner"]) == 77 and "77" != st["owner"] and sent[-1][0] == "sendMessage"
n = len(sent)
B.handle(st, M.Feed(), upd("chart", chat=88))
assert len(sent) == n, "a stranger must get nothing"
for data in ["sym:BTC", "tf:1h", "ind:MACD", "chart", "analysis", "news", "signals", "stats", "test", "mode", "mode"]:
    B.handle(st, M.Feed(), upd(data))
    assert sent[-1][0] in ("sendMessage", "sendPhoto"), data
    assert "داده نرسید" not in sent[-1][1].get("text", ""), data
for k in st.keys():
    assert k != "chat_id"

# a fresh signal is stored once, and closes into the live record
st["all_signals"] = True
fake = walk(1000)
fake["t"] = fake["t"] - 300  # last candle just closed
orig = M.signals
M.signals = lambda bb: {m: np.r_[np.zeros(len(bb["c"]) - 1, int), 1 if m == "trend" else 0] for m in M.METHODS}
feed = M.Feed()
feed.closed = lambda sym, tf: fake
M.market_open = lambda s, t: True
B.new_signals(st, feed, 77, time.time())
count = len(st["open"])
assert count >= 2
B.new_signals(st, feed, 77, time.time())
assert len(st["open"]) == count
M.signals = orig
for t in st["open"]:
    t["t"] = int(fake["t"][-200])
    t["sl"], t["tp"] = t["entry"] - 0.01, t["entry"] + 1e6
B.update_trades(st, feed, 77)
assert not st["open"] and len(st["closed"]) == count
assert "معامله" in B.stats_text(st)
st["news"] = [{"t": int(time.time()) + 600, "cur": "USD", "title": "CPI", "impact": "High", "f": "1%", "p": "2%"}]
B.news_alerts(st, 77, time.time())
assert B.near_news(st, time.time()) and st["alerted"]
B.save_state(st)
json.load(open(B.STATE_FILE, encoding="utf-8"))
print("all market bot checks passed")
