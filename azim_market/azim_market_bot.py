"""Azim market bot: Persian Telegram bot for gold and bitcoin - chart, analysis, news, paper signals.

Modes: scan (signals + news alerts, then answer messages), reply (answer messages), test, probe.
Secrets: AZIM_MARKET_BOT_TOKEN (needed), AZIM_TWELVE_KEY (optional, real XAU/USD candles).
"""
import datetime as dt
import hashlib
import json
import os
import sys
import time

import numpy as np
import requests

import azim_market_core as M

STATE_DIR = os.environ.get("AZIM_STATE_DIR", ".")
STATE_FILE = os.path.join(STATE_DIR, "azim_market_state.json")
TOKEN = os.environ.get("AZIM_MARKET_BOT_TOKEN", "").strip()
NEWS_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
TEHRAN = dt.timezone(dt.timedelta(hours=3, minutes=30))
LINGER = 150          # keep answering this many seconds after the last message, so buttons feel instant
NEWS_BLOCK = 30 * 60  # no new signal this close to an important news item
DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def fa(x):
    return str(x).translate(DIGITS)


def num(x, d=2):
    return fa(f"{x:,.{d}f}")


def when(t):
    return fa(dt.datetime.fromtimestamp(t, TEHRAN).strftime("%m/%d %H:%M"))


def load_state():
    st = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
    for k, v in (("offset", 0), ("owner", ""), ("open", []), ("closed", []), ("seen", {}),
                 ("news", []), ("news_at", 0), ("alerted", []), ("backtest", {}), ("backtest_at", 0),
                 ("view", {"sym": "XAU", "tf": "5m", "ind": "RSI"}), ("all_signals", False)):
        st.setdefault(k, v)
    return st


def save_state(st):
    st["closed"] = st["closed"][-500:]
    st["alerted"] = st["alerted"][-100:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)


# ---------- owner (stored scrambled: the repository is public) ----------
def seal(chat_id):
    raw = str(chat_id).encode()
    key = hashlib.sha256(("azim" + TOKEN).encode()).digest()
    return bytes(a ^ b for a, b in zip(raw, key)).hex()


def unseal(text):
    if not text:
        return None
    key = hashlib.sha256(("azim" + TOKEN).encode()).digest()
    try:
        return int(bytes(a ^ b for a, b in zip(bytes.fromhex(text), key)).decode())
    except ValueError:
        return None


# ---------- telegram ----------
def tg(method, data=None, files=None, timeout=60):
    r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", data=data, files=files, timeout=timeout)
    j = r.json()
    if not j.get("ok"):
        print("telegram", method, "failed:", j.get("description"))
    return j


def send(chat, text, keyboard=None):
    d = {"chat_id": chat, "text": text[:4000]}
    if keyboard:
        d["reply_markup"] = json.dumps({"inline_keyboard": keyboard})
    return tg("sendMessage", d)


def keyboard(st):
    v = st["view"]

    def b(label, data, on=False):
        return {"text": ("✅ " if on else "") + label, "callback_data": data}

    return [
        [b(M.SYMBOLS[s]["fa"], f"sym:{s}", v["sym"] == s) for s in M.SYMBOLS],
        [b(M.TFS[t]["fa"], f"tf:{t}", v["tf"] == t) for t in M.TFS],
        [b(i, f"ind:{i}", v["ind"] == i) for i in M.INDICATORS[:4]],
        [b(i, f"ind:{i}", v["ind"] == i) for i in M.INDICATORS[4:]],
        [b("📈 نمودار", "chart"), b("🧭 تحلیل", "analysis"), b("📰 خبر", "news")],
        [b("🚦 سیگنال‌ها", "signals"), b("📊 کارنامه", "stats"), b("🧪 آزمونِ گذشته", "test")],
        [b("هشدارِ همهٔ روش‌ها" if st["all_signals"] else "هشدارِ فقط روش‌های قبول‌شده", "mode")],
    ]


# ---------- news ----------
def refresh_news(st, now):
    if now - st["news_at"] < 4 * 3600 and st["news"]:
        return
    try:
        items = []
        for e in M.get_json(NEWS_URL, tries=2):
            if e.get("impact") != "High" and not (e.get("country") == "USD" and e.get("impact") == "Medium"):
                continue
            t = int(dt.datetime.fromisoformat(e["date"]).timestamp())
            items.append({"t": t, "cur": e.get("country", ""), "title": e.get("title", ""),
                          "impact": e["impact"], "f": e.get("forecast", ""), "p": e.get("previous", "")})
        st["news"], st["news_at"] = sorted(items, key=lambda x: x["t"]), int(now)
    except Exception as e:
        print("news failed:", type(e).__name__, str(e)[:100])
        st["news_at"] = int(now - 3 * 3600)  # try again in an hour


def news_line(e):
    mark = "🔴" if e["impact"] == "High" else "🟠"
    extra = "".join(f" | {n}: {fa(v)}" for n, v in (("پیش‌بینی", e["f"]), ("قبلی", e["p"])) if v)
    return f"{mark} ساعت {when(e['t'])} | {e['cur']}\n{e['title']}{extra}"


def news_text(st, now):
    soon = [e for e in st["news"] if e["t"] > now - 3600][:10]
    if not soon:
        return "خبرِ مهمی در باقی‌ماندهٔ این هفته پیدا نشد (یا تقویم در دسترس نیست)."
    return "خبرهای مهم به وقتِ تهران:\n\n" + "\n\n".join(news_line(e) for e in soon)


def near_news(st, now):
    return any(e["cur"] == "USD" and e["impact"] == "High" and abs(e["t"] - now) < NEWS_BLOCK for e in st["news"])


def news_alerts(st, chat, now):
    for e in st["news"]:
        key = f"{e['t']}:{e['title']}"
        if e["impact"] == "High" and e["cur"] == "USD" and 0 < e["t"] - now <= 35 * 60 and key not in st["alerted"]:
            st["alerted"].append(key)
            send(chat, "⏰ خبرِ مهم نزدیک است؛ نوسان زیاد می‌شود و تا بعدش سیگنالِ تازه نمی‌دهم.\n\n" + news_line(e))


# ---------- signals ----------
def bt_of(st, sym, tf, method):
    return st["backtest"].get(f"{sym}:{tf}", {}).get(method)


def signal_text(t):
    side = "🟢 خرید" if t["side"] > 0 else "🔴 فروش"
    return (f"{side} آزمایشی | {M.SYMBOLS[t['sym']]['fa']} {M.TFS[t['tf']]['fa']}\n"
            f"روش: {M.METHODS[t['method']]}\n"
            f"ورود: {num(t['entry'])}\nحد ضرر: {num(t['sl'])}\nحد سود: {num(t['tp'])}\n"
            f"زمان: {when(t['t'])}")


def history_note(st, t):
    s = bt_of(st, t["sym"], t["tf"], t["method"])
    if not s or not s["n"]:
        return "هنوز آمارِ گذشته ندارم."
    mark = "✅ در آزمونِ گذشته قبول شده" if M.passed(s) else "⚠️ در آزمونِ گذشته قبول نشده"
    return (f"{mark}\nدر {fa(s['days'])} روزِ گذشته: {fa(s['n'])} معامله، برد {fa(s['win'])}٪، "
            f"جمعِ نتیجه {fa(s['total'])} برابرِ ریسک (با کارمزد)")


def update_trades(st, feed, chat):
    still = []
    for t in st["open"]:
        try:
            b = feed.closed(t["sym"], t["tf"])
            idx = np.flatnonzero(b["t"] > t["t"])
            o = M.outcome(t["sym"], t, b, idx[0]) if len(idx) else None
        except Exception as e:
            print("update failed:", type(e).__name__, str(e)[:100])
            o = None
        if o is None:
            still.append(t)
            continue
        r, i, why = o
        t.update(r=round(float(r), 2), closed=int(b["t"][i]), why=why)
        st["closed"].append(t)
        if chat and t.get("sent"):
            word = {"tp": "حد سود خورد ✅", "sl": "حد ضرر خورد ❌", "time": "زمانش تمام شد ⏱"}[why]
            send(chat, f"نتیجه: {word}\n{signal_text(t)}\n\nسود و زیان: {fa(t['r'])} برابرِ ریسک (با کارمزد)")
    st["open"] = still


def new_signals(st, feed, chat, now):
    for sym in M.SYMBOLS:
        for tf in M.TFS:
            try:
                b = feed.closed(sym, tf)
                sig, a = M.signals(b), M.atr(b)
            except Exception as e:
                print("signals failed:", sym, tf, type(e).__name__, str(e)[:100])
                continue
            sec = M.TFS[tf]["sec"]
            last_t = int(b["t"][-1])
            # only a candle that closed within the last 20 minutes: a late signal is useless
            fresh = now - (last_t + sec) < 20 * 60
            for method, s in sig.items():
                key = f"{sym}:{tf}:{method}"
                if not fresh or s[-1] == 0 or st["seen"].get(key) == last_t or not M.market_open(sym, last_t):
                    continue
                st["seen"][key] = last_t
                if any(t["sym"] == sym and t["tf"] == tf and t["method"] == method for t in st["open"]):
                    continue
                if near_news(st, now):
                    continue
                t = M.plan(s[-1], b["c"][-1], a[-1])
                t.update(sym=sym, tf=tf, method=method, t=last_t)
                stat = bt_of(st, sym, tf, method)
                t["sent"] = bool(chat) and (st["all_signals"] or bool(stat and M.passed(stat)))
                st["open"].append(t)
                if t["sent"]:
                    path = os.path.join("/tmp", "azim_signal.png")
                    M.chart(path, sym, tf, feed.bars(sym, tf), "EMA", t)
                    with open(path, "rb") as f:
                        tg("sendPhoto", {"chat_id": chat, "caption": signal_text(t) + "\n\n" + history_note(st, t)},
                           files={"photo": f})


def run_backtests(st, now):
    if st["backtest"] and now - st["backtest_at"] < 7 * 86400:
        return
    result = {}
    for sym in M.SYMBOLS:
        for tf in M.TFS:
            try:
                result[f"{sym}:{tf}"] = M.backtest(sym, M.history(sym, tf))
            except Exception as e:
                print("backtest failed:", sym, tf, type(e).__name__, str(e)[:100])
    if result:
        st["backtest"].update(result)
        st["backtest_at"] = int(now)


# ---------- screens ----------
def chart_screen(st, feed, chat):
    v = st["view"]
    sym, tf = v["sym"], v["tf"]
    b = feed.bars(sym, tf)
    open_t = next((t for t in reversed(st["open"]) if t["sym"] == sym and t["tf"] == tf and t.get("sent")), None)
    path = os.path.join("/tmp", "azim_chart.png")
    M.chart(path, sym, tf, b, v["ind"], open_t)
    day = feed.bars(sym, "1h")
    change = 100 * (b["c"][-1] / day["c"][-25] - 1)
    caption = (f"قیمتِ {M.SYMBOLS[sym]['fa']}: {num(b['c'][-1])} دلار\n"
               f"تغییرِ ۲۴ ساعت: {'▲' if change >= 0 else '▼'} {num(abs(change))}٪\n"
               f"بالاترین: {num(day['h'][-24:].max())} | پایین‌ترین: {num(day['l'][-24:].min())}\n"
               f"منبع: {feed.source.get(sym, 'Binance')}")
    if not M.market_open(sym, time.time()):
        caption += "\nبازارِ طلا الان تعطیل است."
    with open(path, "rb") as f:
        tg("sendPhoto", {"chat_id": chat, "caption": caption,
                         "reply_markup": json.dumps({"inline_keyboard": keyboard(st)})}, files={"photo": f})


def analysis_text(st, feed):
    sym = st["view"]["sym"]
    out = [f"تحلیلِ {M.SYMBOLS[sym]['fa']} (کندل‌های بسته‌شده):"]
    for tf in M.TFS:
        a = M.analysis(feed.closed(sym, tf))
        power = "روندِ قوی" if a["adx"] >= 25 else "روندِ ضعیف"
        rs = "اشباعِ خرید" if a["rsi"] >= 70 else "اشباعِ فروش" if a["rsi"] <= 30 else "میانه"
        out.append(f"\n{M.TFS[tf]['fa']}: {a['trend']}\n"
                   f"قدرت: {power} | RSI {num(a['rsi'], 0)} ({rs})\n"
                   f"مقاومت: {num(a['high'])} | حمایت: {num(a['low'])}\n"
                   f"میانگینِ دامنهٔ هر کندل: {num(a['atr'])}")
    out.append("\nاین توصیفِ وضعِ فعلی است، نه پیش‌بینیِ قطعی.")
    return "\n".join(out)


def signals_text(st):
    opened = [t for t in st["open"] if t.get("sent") or st["all_signals"]]
    if not opened:
        return "الان سیگنالِ بازی نیست."
    return "سیگنال‌های باز:\n\n" + "\n\n".join(signal_text(t) for t in opened[-6:])


def stats_text(st):
    if not st["closed"]:
        return "هنوز معاملهٔ آزمایشیِ بسته‌شده‌ای نیست. کارنامه از همین حالا پر می‌شود."
    out = ["کارنامهٔ زنده (آزمایشی، با کارمزد)", "واحد: برابرِ ریسک (R)"]
    groups = [("همهٔ سیگنال‌ها", st["closed"]), ("فقط هشدارهای فرستاده‌شده", [t for t in st["closed"] if t.get("sent")])]
    groups += [(M.METHODS[m], [t for t in st["closed"] if t["method"] == m]) for m in M.METHODS]
    for name, rows in groups:
        s = M.stats([t["r"] for t in rows])
        if s["n"]:
            out.append(f"\n{name}:\n{fa(s['n'])} معامله | برد {fa(s['win'])}٪ | جمع {fa(s['total'])}R")
    if len(st["closed"]) < 30:
        out.append("\nتعداد هنوز برای قضاوت کم است.")
    return "\n".join(out)


def test_text(st):
    if not st["backtest"]:
        return "آزمونِ گذشته هنوز انجام نشده."
    sym = st["view"]["sym"]
    out = [f"آزمونِ گذشتهٔ {M.SYMBOLS[sym]['fa']} (با کارمزد)", "✅ یعنی در هر دو نیمهٔ دوره سود داده."]
    if sym == "XAU":
        out.append("دادهٔ گذشتهٔ طلا از توکنِ PAXG است.")
    for tf in M.TFS:
        rows = st["backtest"].get(f"{sym}:{tf}", {})
        if not rows:
            continue
        out.append(f"\n{M.TFS[tf]['fa']} ({fa(next(iter(rows.values()))['days'])} روز):")
        for m, s in rows.items():
            out.append(f"{'✅' if M.passed(s) else '❌'} {M.METHODS[m].split(' (')[0]}: {fa(s['n'])} معامله، "
                       f"برد {fa(s['win'])}٪، جمع {fa(s['total'])}R")
    return "\n".join(out)


HELP = ("سلام. ربات طلا و بیت‌کوین آماده است.\n\n"
        "با دکمه‌های زیر نماد، زمان و اندیکاتور را انتخاب کن.\n"
        "سیگنال‌ها آزمایشی‌اند و سود را تضمین نمی‌کنند.\n"
        "جوابِ اولین دکمه ممکن است یک تا دو دقیقه طول بکشد؛ بعدی‌ها سریع‌ترند.")


def handle(st, feed, update):
    cq = update.get("callback_query")
    msg = cq["message"] if cq else update.get("message")
    if not msg or msg.get("chat", {}).get("type") != "private":
        return
    chat = msg["chat"]["id"]
    owner = unseal(st["owner"])
    if owner is None:
        st["owner"], owner = seal(chat), chat  # the first person to write owns the bot
    if chat != owner:
        return
    if cq:
        tg("answerCallbackQuery", {"callback_query_id": cq["id"]})
        data = cq.get("data", "")
    else:
        data = "help"
    kind, _, val = data.partition(":")
    try:
        if kind == "sym" and val in M.SYMBOLS:
            st["view"]["sym"] = val
            chart_screen(st, feed, chat)
        elif kind == "tf" and val in M.TFS:
            st["view"]["tf"] = val
            chart_screen(st, feed, chat)
        elif kind == "ind" and val in M.INDICATORS:
            st["view"]["ind"] = val
            chart_screen(st, feed, chat)
        elif kind == "chart":
            chart_screen(st, feed, chat)
        elif kind == "analysis":
            send(chat, analysis_text(st, feed), keyboard(st))
        elif kind == "news":
            refresh_news(st, time.time())
            send(chat, news_text(st, time.time()), keyboard(st))
        elif kind == "signals":
            send(chat, signals_text(st), keyboard(st))
        elif kind == "stats":
            send(chat, stats_text(st), keyboard(st))
        elif kind == "test":
            send(chat, test_text(st), keyboard(st))
        elif kind == "mode":
            st["all_signals"] = not st["all_signals"]
            send(chat, "از این پس سیگنالِ همهٔ روش‌ها را می‌فرستم." if st["all_signals"]
                 else "از این پس فقط سیگنالِ روش‌های قبول‌شده را می‌فرستم.", keyboard(st))
        else:
            send(chat, HELP, keyboard(st))
    except Exception as e:
        print("handle failed:", kind, type(e).__name__, str(e)[:200])
        send(chat, "الان داده نرسید. چند دقیقهٔ دیگر دوباره بزن.", keyboard(st))


def answer_messages(st, linger):
    deadline, hard_stop = time.time(), time.time() + 6 * 60
    handled = False
    feed, feed_at = M.Feed(), time.time()
    while True:
        wait = int(max(0, min(20, deadline - time.time())))
        j = tg("getUpdates", {"offset": st["offset"], "timeout": wait}, timeout=wait + 30)
        ups = j.get("result", []) if j.get("ok") else []
        if time.time() - feed_at > 20:
            feed, feed_at = M.Feed(), time.time()  # fresh prices
        for u in ups:
            st["offset"] = u["update_id"] + 1
            handle(st, feed, u)
            handled = True
        if ups:
            deadline = time.time() + linger
        if time.time() >= min(deadline, hard_stop):
            break
    if handled:
        tg("getUpdates", {"offset": st["offset"], "timeout": 0})  # confirm the last batch
        save_state(st)


def scan(st):
    now = time.time()
    chat = unseal(st["owner"])
    feed = M.Feed()
    refresh_news(st, now)
    run_backtests(st, now)
    if chat:
        news_alerts(st, chat, now)
    update_trades(st, feed, chat)
    new_signals(st, feed, chat, now)
    save_state(st)


def probe(st):
    """No Telegram: check every data source on the runner, run the backtests and draw sample charts."""
    now = time.time()
    feed = M.Feed()
    for sym in M.SYMBOLS:
        for tf in M.TFS:
            b = feed.bars(sym, tf)
            print(sym, tf, len(b["c"]), "last", round(float(b["c"][-1]), 2), "age s", int(now - b["t"][-1]), feed.source[sym])
    try:
        print("gold spot", M.gold_spot(), "PAXG", M.binance("PAXGUSDT", "5m", 1)["c"][-1])
    except Exception as e:
        print("gold spot failed", e)
    st["news_at"] = 0
    refresh_news(st, now)
    print("news items", len(st["news"]))
    st["backtest_at"] = 0
    run_backtests(st, now)
    for k, v in st["backtest"].items():
        for m, s in v.items():
            print(k, m, s, "PASS" if M.passed(s) else "")
    out = os.path.join(STATE_DIR, "azim_sample_chart.png")
    M.chart(out, "XAU", "5m", feed.bars("XAU", "5m"), "RSI",
            M.plan(1, feed.bars("XAU", "5m")["c"][-30], M.atr(feed.bars("XAU", "5m"))[-1]))
    save_state(st)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "scan"
    state = load_state()
    if mode == "probe":
        probe(state)
    elif not TOKEN:
        print("AZIM_MARKET_BOT_TOKEN is not set yet; nothing to do.")
    else:
        if mode == "scan":
            scan(state)
        answer_messages(state, LINGER if mode == "reply" else 0)
