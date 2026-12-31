import atexit
import base64
import hashlib
import json
import math
import os
import zlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = os.environ["CHANNEL_ID"]
GEMINI_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")

# The ONLY image service (free Cloudflare Workers AI, FLUX). Without these two secrets the bot stops before it spends
# any Gemini quota. There is no slow fallback any more: its pictures were not checked and were often wrong.
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()
USE_CF = bool(CF_ACCOUNT_ID and CF_API_TOKEN)

# A second Gemini call looks at every picture and regenerates it (up to 2 times) when it does not match the text.
# Only used with the fast Cloudflare images. Set AZIM_IMAGE_CHECK=0 to turn it off.
IMAGE_CHECK = USE_CF and os.environ.get("AZIM_IMAGE_CHECK", "1") != "0"

# A separate "voice-only" text (diacritics on ambiguous words + phonetic spelling of foreign names) is prepared
# for the voice. The subtitles always keep the clean original text. Set AZIM_VOICE_PREP=0 to turn it off.
VOICE_PREP = os.environ.get("AZIM_VOICE_PREP", "1") != "0"

ROOT = Path(__file__).parent
POSTED_FILE = ROOT / "azim_posted.json"
BOOKS_FILE = ROOT / "azim_books_list.json"        # the most famous novels, built once by azim_make_booklist.py
REJECTED_FILE = ROOT / "azim_rejected.json"       # books that can never be used (no source / blocked)
PENDING_FILE = ROOT / "azim_pending.json"         # finished script of a run that failed later: resumed next run
WORK = ROOT / "azim_work"

START_TIME = time.time()
JOB_BUDGET = 340 * 60     # seconds; GitHub Actions default job limit is 360 minutes

W, H = 1920, 1080         # horizontal 16:9 full HD: the video is made for YouTube
FPS = 25
STAGE = {"v": "final"}   # "prep" (script + pictures, a day or two before) or "final" (checks, voice, video, publish): set in main()
PAD = 0.25                # pause after each scene (seconds)
TOTAL_BOOKS = 2000              # only novels
MAX_SECONDS = 720         # every video is at most 12 minutes
MIN_SECONDS = 485         # every video is longer than 8 minutes (YouTube mid-roll ads need 8 minutes)
MIN_SLOW = 0.95           # slowest allowed voice speed (below this the narration is too short for 8 minutes)
MAX_SPEED = 1.2           # maximum voice speed-up (higher sounds unnatural)
ZOOM_MAX = 1 + float(os.environ.get("AZIM_ZOOM") or 0.09)    # camera movement: zoom / sideways pan of 9 % (0 = none)
WATERMARK = os.environ.get("AZIM_WATERMARK", "Samurai Reader").strip()   # Telegram channel name, bottom-left of EVERY picture ("" = none)
TITLE_CARDS = os.environ.get("AZIM_TITLE_CARDS", "1") != "0"   # author / book / theme parts: a title card instead of an AI picture
SUB_FONT_SIZE = 17        # subtitle size in 288-line units = about 64 px on the 1080 px tall video (Dec 22, 2026: 14 was still too small)
WM_FONT_SIZE = 12         # «Samurai Reader» in the corner (was 10)
SUB_FONT = "Vazirmatn"        # bold Persian font like the user's reference subtitle (free); DejaVu Sans is the safe fallback
SUB_FONT_URLS = (             # free download, tried in order (the first that works is used)
    "https://cdn.jsdelivr.net/gh/rastikerdar/vazirmatn@v33.003/fonts/ttf/Vazirmatn-Bold.ttf",
    "https://github.com/rastikerdar/vazirmatn/raw/v33.003/fonts/ttf/Vazirmatn-Bold.ttf",
    "https://raw.githubusercontent.com/rastikerdar/vazirmatn/master/fonts/ttf/Vazirmatn-Bold.ttf",
)
BEAT_WORDS = int(os.environ.get("AZIM_BEAT_WORDS") or 48)   # a new picture about every 48 spoken words (3-4 sentences)
MAX_WORDS = int(os.environ.get("AZIM_MAX_WORDS") or 1150)   # story narration (the analysis part is added to it)
MIN_WORDS = int(os.environ.get("AZIM_MIN_WORDS") or 950)    # story narration floor
MIN_FINAL_WORDS = int(os.environ.get("AZIM_MIN_FINAL_WORDS") or 850)   # the finished story (after cleaning) must still have this many words
VISUAL_VERSION = 32       # pictures of a saved script written by an older version are planned again (1 Gemini call)
SCRIPT_VERSION = 26       # a saved script of another version is not resumed

# ----- the ONLY source of the story: the "Plot" section of the novel's English Wikipedia article.
# It is an editor-reviewed, concise summary (the Wikipedia guideline asks for about 400-700 words), free to reuse
# (CC BY-SA). The bot retells it in Persian; it never summarizes the book on its own.
# The list builder already keeps only novels with a Plot of 350-900 words; these limits are a wider safety net.
PLOT_MIN_WORDS = int(os.environ.get("AZIM_PLOT_MIN") or 600)   # a long video needs a rich source (no padding)
PLOT_MAX_WORDS = int(os.environ.get("AZIM_PLOT_MAX") or 2600)

# ----- narrator engine: "gemini" (Gemini TTS, default; any failure or finished quota -> Pocket TTS for that scene)
# ----- or "pocket" (offline Pocket TTS only). Switch without editing code: repository variable AZIM_TTS.
TTS_ENGINE = (os.environ.get("AZIM_TTS") or "gemini").strip().lower()
GEMINI_TTS_MODEL = os.environ.get("AZIM_GEMINI_TTS_MODEL") or "gemini-3.8-flash-tts"
# a second FREE voice model with its own quota: used for a whole video when the first one is finished or fails
GEMINI_TTS_MODELS = [m for m in dict.fromkeys([GEMINI_TTS_MODEL, os.environ.get("AZIM_GEMINI_TTS_MODEL2")
                                               or "gemini-3.8-flash-lite-tts"]) if m]
GEMINI_TTS_VOICES = {"female": os.environ.get("AZIM_GEMINI_VOICE_FEMALE") or "Sulafat",
                     "male": os.environ.get("AZIM_GEMINI_VOICE_MALE") or "Charon"}      # Gacrux is a FEMALE voice of Google; Charon is a deep male voice
GEMINI_TTS_TEXT = (os.environ.get("AZIM_GEMINI_TTS_TEXT") or "plain").strip().lower()   # plain | spoken
GEMINI_TTS_STYLE = os.environ.get("AZIM_GEMINI_TTS_STYLE") or (
    "keep exactly the same moderate speaking speed and the same voice from the first word to the last; "
    "a warm, calm storyteller telling a story to one close listener, with real feeling that follows the story: "
    "curious at the start, tense when things get hard, tender or sad where the story is, quietly hopeful at the "
    "end; natural pace and breathing, never a news-reader voice")

# ----- voices: Pocket TTS Farsi v2 via the "sokhanvar" library (free, offline, CPU).
# Each voice is cloned from a reference recording of at most 5 seconds (WAV), placed next to this script.
# female = atena, male = kian
REF_AUDIO = {
    "female": Path(os.environ.get("AZIM_REF_FEMALE", Path(__file__).parent / "azim_voice_female.wav")),
    "male": Path(os.environ.get("AZIM_REF_MALE", Path(__file__).parent / "azim_voice_male.wav")),
}
# The voice alternates: one video with the female voice, the next with the male voice (all books are novels).

DIAC = re.compile(r"[\u064B-\u0655\u0670]")   # Persian/Arabic short-vowel marks (fatha, kasra, damma, shadda, sukun...)


def sh(cmd, cwd=None):
    subprocess.run(cmd, cwd=cwd, check=True)


def norm(title):
    t = " ".join(title.lower().replace(".", " ").replace(",", " ").replace(":", " ").split())
    for prefix in ("the ", "a ", "an "):
        if t.startswith(prefix):
            t = t[len(prefix):]
    return t


def norm_fa(title):
    return norm(title.replace("\u200c", " ").replace("ي", "ی").replace("ك", "ک"))


def has_wrapup(scenes):
    """True if the last scenes contain the word 'جمع‌بندی' (the closing wrap-up is mandatory)."""
    tail = "".join(s["narration_fa"] for s in scenes[-3:])
    tail = tail.replace("\u200c", "").replace(" ", "")
    return "جمعبندی" in tail


# ---------------------------------------------------------------- Gemini text
class ScriptTooShort(RuntimeError):
    """The narration is too short for the rule "every video is longer than 3 minutes"."""


class MainVoiceQuota(RuntimeError):
    """The free daily quota of the Gemini voice is finished: the video waits for the main voice."""


class TextNotReady(RuntimeError):
    """No strong model could edit the Persian text now: the video waits (an unedited text is never published)."""


class GeminiBlocked(RuntimeError):
    """Gemini refused the prompt (content/safety block): the same book would fail again."""


class GeminiQuotaExhausted(RuntimeError):
    """The DAILY quota of every model is finished: stop quickly instead of waiting for nothing."""


CALLS = {"gemini": 0, "voice": 0, "cloudflare": 0}      # how many calls this run made (printed at the end)
CALLS_BY_MODEL = {}
CALLS_BY_STEP = {}      # "function: model" -> number of Gemini calls (which step spends which model quota)
# Cloudflare accounting of THIS run (to compare with the dashboard "Neurons used today"): picture calls that
# worked / failed and the neurons they should cost by the official price list (an ESTIMATE, not the real bill).
CF_STATS = {"ok": 0, "fail": 0, "est_neurons": 0.0, "by_status": {}}


@atexit.register
def print_call_counts():
    per = ", ".join(f"{m}: {n}" for m, n in sorted(CALLS_BY_MODEL.items()))
    print(f"CALLS THIS RUN: Gemini text/picture/audio {CALLS['gemini']} ({per or '-'}), "
          f"Gemini voice {CALLS['voice']}, Cloudflare pictures {CALLS['cloudflare']}", flush=True)
    if CALLS_BY_STEP:
        print("GEMINI CALLS BY STEP: " + "; ".join(f"{k} x{n}" for k, n in sorted(CALLS_BY_STEP.items())), flush=True)
    if CALLS["cloudflare"]:
        print(f"CLOUDFLARE THIS RUN: {CF_STATS['ok']} pictures drawn, {CF_STATS['fail']} calls failed "
              f"(by status: {CF_STATS['by_status']}); estimated neurons by the official price list: "
              f"{CF_STATS['est_neurons']:.0f}. Compare this number with 'Neurons used today' in the Cloudflare "
              f"dashboard (Workers AI) after this run.", flush=True)


DEAD_MODELS = set()      # models whose daily quota is finished (not tried again in this run)
SAFETY = [{"category": c, "threshold": "BLOCK_ONLY_HIGH"} for c in (
    "HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH",
    "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT")]
BLOCK_FINISH = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "IMAGE_SAFETY"}


def short_error(text):
    """A short readable summary of a Gemini error body (message + which quota + retry time)."""
    ids = re.findall(r'"quotaId":\s*"([^"]+)"', text)
    delay = re.findall(r'"retryDelay":\s*"([^"]+)"', text)
    msg = re.findall(r'"message":\s*"([^"]{0,160})', text)
    out = [msg[0] if msg else text[:160]]
    if ids:
        out.append("quota: " + ", ".join(sorted(set(ids))))
    if delay:
        out.append("retry in " + delay[0])
    return " | ".join(out)


def parse_json_text(text):
    """json.loads that also survives ``` fences or extra words around the JSON."""
    try:
        return json.loads(text)
    except ValueError:
        t = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
        for a, b in (("{", "}"), ("[", "]")):
            i, k = t.find(a), t.rfind(b)
            if 0 <= i < k:
                try:
                    return json.loads(t[i:k + 1])
                except ValueError:
                    pass
        raise


SLOW_COUNT = {}


def gemini_json(prompt, minutes=12, models=None, image=None, read_timeout=150, audio=None, images=None):
    parts = [{"text": prompt}]
    if images:                      # several pictures in one call, each one labeled with its number
        pre = []
        for k, im in enumerate(images, 1):
            pre += [{"text": f"IMAGE {k}:"},
                    {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(im).decode()}}]
        parts = pre + parts
    if image is not None:
        parts.insert(0, {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(image).decode()}})
    if audio is not None:
        parts.insert(0, {"inline_data": {"mime_type": "audio/mpeg", "data": base64.b64encode(audio).decode()}})
    body = {
        "contents": [{"parts": parts}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.7},
    }
    if os.environ.get("AZIM_GEMINI_SAFETY", "relaxed") != "default":
        body["safetySettings"] = SAFETY       # fewer false blocks on the plots of famous novels
    headers = {"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"}
    models = models or FREE_TEXT_MODELS
    dead = set()          # not usable at all (400/404)
    blocked = set()       # models that blocked this prompt
    deadline = time.time() + minutes * 60
    last = None
    round_no = 0
    while time.time() < deadline:
        alive = [m for m in models if m not in dead and m not in DEAD_MODELS]
        if not alive:
            if any(m in DEAD_MODELS for m in models):
                raise GeminiQuotaExhausted(last or "daily quota finished")
            break
        round_no += 1
        for model in alive:
            if time.time() >= deadline:
                break
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            try:
                print(f"Gemini: round={round_no} model={model}", flush=True)
                CALLS["gemini"] += 1
                CALLS_BY_MODEL[model] = CALLS_BY_MODEL.get(model, 0) + 1
                _k = f"{sys._getframe(1).f_code.co_name}: {model}"
                CALLS_BY_STEP[_k] = CALLS_BY_STEP.get(_k, 0) + 1
                r = requests.post(url, headers=headers, json=body, timeout=(30, read_timeout))
                if r.status_code == 200:
                    j = r.json()
                    cands = j.get("candidates") or []
                    text = ""
                    if cands:
                        pts = (cands[0].get("content") or {}).get("parts") or []
                        text = "".join(p.get("text", "") for p in pts)
                    if text.strip():
                        data = parse_json_text(text)
                        if isinstance(data, list):
                            data = data[0]
                        print(f"Gemini OK with {model}", flush=True)
                        return data
                    block = (j.get("promptFeedback") or {}).get("blockReason", "")
                    finish = cands[0].get("finishReason", "") if cands else ""
                    last = f"{model}: empty answer (blockReason={block or '-'}, finishReason={finish or '-'})"
                    print(last, flush=True)
                    if block or finish in BLOCK_FINISH:
                        blocked.add(model)
                        if len(blocked) >= min(2, len(models)):
                            raise GeminiBlocked(last)
                else:
                    last = f"{model}: {r.status_code} {short_error(r.text)}"
                    print(last, flush=True)
                    if r.status_code == 429 and ("PerDay" in r.text or "limit: 0" in r.text):
                        DEAD_MODELS.add(model)
                        print(f"  -> the daily quota of {model} is finished: not used again in this run.", flush=True)
                        continue
                    if r.status_code in (400, 404):
                        dead.add(model)
            except GeminiBlocked:
                raise
            except Exception as e:  # noqa: BLE001
                last = f"{model}: {e}"
                print(last, flush=True)
                if "timed out" in str(e).lower():
                    SLOW_COUNT[model] = SLOW_COUNT.get(model, 0) + 1
                    if SLOW_COUNT[model] >= 2 and len([m for m in models if m not in DEAD_MODELS and m != model]) >= 1:
                        DEAD_MODELS.add(model)
                        print(f"  -> {model} timed out twice (2.5 minutes lost each time): not used again in this run.", flush=True)
            time.sleep(8)
        if not [m for m in models if m not in dead and m not in DEAD_MODELS]:
            continue                      # nothing left to wait for: the loop start decides what to raise
        time.sleep(min(30 * round_no, 120))
    raise RuntimeError(f"Gemini failed: {last}")


# ONLY models of the free tier (the Pro models are paid). Every model has its own free quota, so when one is
# finished the next one continues. The two "-latest" names are a safety net in case a model name changes.
FREE_TEXT_MODELS = [GEMINI_MODEL, "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
                    "gemini-flash-latest", "gemini-flash-lite-latest"]
WRITE_MODELS = list(FREE_TEXT_MODELS)
# cheap jobs (picture check, simple rewrites) go to the lite model first: every model has its own quota
CHEAP_MODELS = ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-flash-lite-latest", GEMINI_MODEL,
                "gemini-3.6-flash", "gemini-flash-latest"]
# QUALITY MODE (user's plan, Dec 18, 2026): a video now spreads over 2-3 days of free quota, so the planning and checking steps use the STRONG
# models first too (the lite ones stay as fallback when a strong model's daily quota is finished). AZIM_QUALITY=0 = the old cheap-first order.
if os.environ.get("AZIM_QUALITY", "1") != "0":
    CHEAP_MODELS = list(WRITE_MODELS)


# ---------------------------------------------------------------- the book and its reliable source
def load_json(path, default):
    try:
        return json.loads(path.read_text("utf-8")) if path.exists() else default
    except Exception as e:  # noqa: BLE001
        print(f"Could not read {path.name}: {e}", flush=True)
        return default


def save_json(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


SHORT_RETRIES = 2          # a book whose voice came out shorter than 3 minutes is tried again once; refused for good after this many failures


def rejected_titles(rejected):
    # a book refused only because its Plot was too long/short for the OLD limits is tried again (the limits changed)
    tag = f"[{PLOT_MIN_WORDS}-{PLOT_MAX_WORDS}]"
    # a famous book that failed only because its first script/voice was too short (a weak writing run) is NOT lost at the first failure
    short_n = {}
    for r in rejected:
        if isinstance(r, dict) and str(r.get("reason") or "").startswith("too short for a"):
            short_n[r.get("title_en")] = short_n.get(r.get("title_en"), 0) + 1
    return [r["title_en"] if isinstance(r, dict) else str(r) for r in rejected
            if not (isinstance(r, dict) and "no usable Plot section" in str(r.get("reason") or "")
                    and tag not in str(r.get("reason") or ""))
            and not (isinstance(r, dict) and str(r.get("reason") or "").startswith("too short for a")
                     and short_n.get(r.get("title_en"), 0) < SHORT_RETRIES)]


def reject_book(rejected, book, reason):
    """A book that can never work (no Wikipedia source, blocked by Gemini...) is never chosen again."""
    rejected.append({"title_en": book["title_en"], "reason": str(reason)[:200], "date": date.today().isoformat()})
    save_json(REJECTED_FILE, rejected)
    print(f"Book rejected for good: {book['title_en']} ({str(reason)[:120]})", flush=True)


def pick_book(posted, rejected, skip=()):
    """Step A: the next novel of azim_books_list.json (ordered by fame). Without that file Gemini picks a novel.
    skip = titles already tried in THIS run (a book refused for its Plot length came back again and again, 60 times)."""
    used = {norm(p["title_en"]) for p in posted} | {norm(x) for x in rejected_titles(rejected)} | {norm(x) for x in skip}
    used_fa = {norm_fa(p["title_fa"]) for p in posted if p.get("title_fa")}
    listed = load_json(BOOKS_FILE, [])
    if isinstance(listed, dict):
        listed = listed.get("books", [])
    if listed:
        for b in listed:
            try:
                tfa = str(b.get("title_fa") or "")
                if norm(b["title_en"]) in used or (tfa and norm_fa(tfa) in used_fa):
                    continue
                return {"title_en": b["title_en"], "title_fa": tfa,
                        "author_en": b["author_en"], "author_fa": str(b.get("author_fa") or ""),
                        "wikipedia_title_en": b.get("wiki_en", ""), "wikipedia_title_fa": b.get("wiki_fa", ""),
                        "book_type": b.get("book_type") or "novel"}
            except (KeyError, TypeError):
                continue
        raise RuntimeError("Every novel of azim_books_list.json is used or rejected")
    print("azim_books_list.json not found: Gemini picks the novel (slower, uses quota).", flush=True)
    all_titles = [p["title_en"] for p in posted] + rejected_titles(rejected) + list(skip)
    number = len(posted) + 1
    for _ in range(4):
        prompt = f"""You are the editor of a Persian channel that summarizes the most famous novels in the world.
This is video number {number} of {TOTAL_BOOKS}. Choose ONE very famous, world-renowned NOVEL that is NOT in
this already-used list: {json.dumps(all_titles, ensure_ascii=False)}.
Pick the most famous remaining ones first (world classics, global bestsellers, novels everybody knows).
Prefer a novel whose English Wikipedia article has a detailed "Plot" or "Synopsis" section.

Return JSON with exactly these keys:
- "title_en": English title
- "title_fa": Persian title (the form commonly used in Iran)
- "author_en": author name in English
- "author_fa": author name in Persian
- "wikipedia_title_en": the exact title of the English Wikipedia article about the novel
- "wikipedia_title_fa": the exact title of the Persian Wikipedia article about the novel, or "" if you are not sure"""
        data = gemini_json(prompt, minutes=8, models=CHEAP_MODELS)
        try:
            ok = (
                norm(data["title_en"]) not in used
                and norm_fa(data["title_fa"]) not in used_fa
                and data.get("title_fa") and data.get("author_fa") and data.get("author_en")
            )
        except Exception:  # noqa: BLE001
            ok = False
        if ok:
            data["book_type"] = "novel"
            return data
        time.sleep(5)
    raise RuntimeError("Could not get a valid new novel from Gemini")


WIKI_HEADERS = {"User-Agent": "azim-book-video-bot/1.0 (https://github.com/63hektor-droid/azim_books_bot; educational book summaries; GitHub Actions)"}
WIKI_ERRORS = {"n": 0}      # Wikipedia requests that failed for good (rate limit 429, network): then a book is NOT at fault
HEAD = re.compile(r"^(={2,6})\s*(.+?)\s*\1\s*$", re.M)
# level-2 headings that hold the story: "Plot", "Plot summary", "Plot introduction", "Synopsis", "Summary", "Story"
PLOT_HEAD = re.compile(r"^(plot|synopsis|summary|story|storyline)\b", re.I)
PLOT_SKIP = re.compile(r"adaptation|film|television|reception|translation|publication|criticism|history", re.I)
SIG_KEYS = re.compile(r"legacy|influence|reception|critical|significance|impact|awards?|controvers|cultural|themes?", re.I)


def wiki_api(lang, params):
    p = dict(params)
    p.update({"format": "json", "formatversion": 2})
    try:
        for wait in (0, 6, 20, 45):
            if wait:
                time.sleep(wait)
            r = requests.get(f"https://{lang}.wikipedia.org/w/api.php", params=p, headers=WIKI_HEADERS, timeout=40)
            if r.status_code != 429:
                break
        r.raise_for_status()
        time.sleep(0.6)                  # polite pause between Wikipedia requests
        return r.json()
    except Exception:
        WIKI_ERRORS["n"] += 1
        raise


def wiki_fulltext(lang, title):
    """(real title, plain text) of a Wikipedia article (redirects followed), or None."""
    try:
        d = wiki_api(lang, {"action": "query", "prop": "extracts", "explaintext": 1, "redirects": 1,
                            "titles": title})
        p = d["query"]["pages"][0]
        if p.get("missing") or not p.get("extract"):
            return None
        return p["title"], p["extract"]
    except Exception as e:  # noqa: BLE001
        print(f"Wikipedia ({lang}) error for '{title}': {e}", flush=True)
        return None


def wiki_title_fa(title_en):
    """The title of the PERSIAN Wikipedia article that is the interlanguage link of the English article (free, no Gemini
    call), without a trailing disambiguation like «(رمان)». "" when there is none."""
    try:
        d = wiki_api("en", {"action": "query", "prop": "langlinks", "lllang": "fa", "redirects": 1, "titles": title_en})
        links = (d["query"]["pages"][0].get("langlinks") or [])
        t = str(links[0]["title"]).strip() if links else ""
        return re.sub(r"\s*[(（][^)）]*[)）]\s*$", "", t).strip()
    except Exception as e:  # noqa: BLE001
        print(f"Persian title lookup failed ({e}).", flush=True)
        return ""


AUTHOR_FA_FIX = {            # a spelling that is wrong or unusual in Iran -> the spelling that Iranian readers know
    "لف تولستوی": "لئو تولستوی", "لو تولستوی": "لئو تولستوی", "لیو تولستوی": "لئو تولستوی", "لیف تولستوی": "لئو تولستوی",
    "لف نیکولایویچ تولستوی": "لئو تولستوی", "لف نیکلایویچ تولستوی": "لئو تولستوی", "لئو نیکولایویچ تولستوی": "لئو تولستوی",
    "لیو نیکولایویچ تولستوی": "لئو تولستوی", "لئو نیکلایویچ تولستوی": "لئو تولستوی",
    "فیودور داستایفسکی": "فئودور داستایفسکی", "فیودور میخایلوویچ داستایفسکی": "فئودور داستایفسکی",
    "فئودور میخایلوویچ داستایفسکی": "فئودور داستایفسکی", "فیودور داستایوسکی": "فئودور داستایفسکی",
    "آنتون چخوف": "آنتوان چخوف", "آنتون پاولوویچ چخوف": "آنتوان چخوف",
    "جان استاین بک": "جان اشتاین‌بک", "جان استاینبک": "جان اشتاین‌بک", "جان استین بک": "جان اشتاین‌بک", "جان استینبک": "جان اشتاین‌بک",
    "جان اشتاین بک": "جان اشتاین‌بک", "جان اشتاینبک": "جان اشتاین‌بک", "جان اشتاین‌بک": "جان اشتاین‌بک",
}
AUTHOR_EN_FA = {"leo tolstoy": "لئو تولستوی", "lev tolstoy": "لئو تولستوی", "leo nikolayevich tolstoy": "لئو تولستوی",
                "fyodor dostoevsky": "فئودور داستایفسکی", "fyodor dostoyevsky": "فئودور داستایفسکی",
                "anton chekhov": "آنتوان چخوف", "john steinbeck": "جان اشتاین‌بک"}


# Names that the voice read wrongly: the ONE spelling with vowel marks that the voice gets (subtitles show the name in English letters).
# «Steinbeck»: «ش» (not «س») and the letter «ب» with a fatha (the voice said «استاین‌بِک»).
FIXED_NAMES_FA = {"john steinbeck": "جان اِشتاین\u200cبَک", "steinbeck": "اِشتاین\u200cبَک",
                  "friedrich": "فِریدْریش", "edgar": "اِدگار", "edmund": "اِدموند"}      # «Friedrich»: the end is «ش» (the voice said «فردریخ» in one place and «فردریش» in another)


def _german_ich_fix(en, fa):
    """A name that ends in «-ich» (Friedrich, Heinrich, Ulrich...) is read with the sound «ش» at its end, never «خ», «چ» or «ک»."""
    words_en = str(en or "").split()
    if not words_en or not re.search(r"(?i)ich$", words_en[-1]):
        return fa
    parts = str(fa or "").split(" ")
    if parts and re.search(r"[\u062E\u0686\u06A9][\u064B-\u0655\u0670]*$", parts[-1]):
        parts[-1] = re.sub(r"[\u062E\u0686\u06A9][\u064B-\u0655\u0670]*$", "\u0634", parts[-1])
    return " ".join(parts)


def apply_fixed_names(names):
    """The name map of the video with the fixed spellings above (they win over the robot's spelling)."""
    out = {str(k).strip(): str(v).strip() for k, v in (names or {}).items()}
    for k in list(out):
        v = FIXED_NAMES_FA.get(" ".join(k.lower().split()))
        if v:
            out[k] = v
        else:
            out[k] = _german_ich_fix(k, out[k])
    # the same first name in a longer name (Friedrich Schmidt) is spelled the same way everywhere
    for k in list(out):
        first = " ".join(k.lower().split()).split(" ")[0] if k.strip() else ""
        if first in FIXED_NAMES_FA and " " in k.strip() and " ".join(k.lower().split()) not in FIXED_NAMES_FA:
            rest = out[k].split(" ", 1)[1] if " " in out[k] else ""
            out[k] = (FIXED_NAMES_FA[first] + " " + rest).strip()
    for k, v in FIXED_NAMES_FA.items():
        if not any(" ".join(x.lower().split()) == k for x in out):
            out[" ".join(w.capitalize() for w in k.split())] = v
    return out


def _fa_key(t):
    t = DIAC.sub("", str(t or "")).replace("\u200c", " ").replace("ي", "ی").replace("ك", "ک")
    return " ".join(t.split())


def fa_author(name_fa, name_en=""):
    """The Persian name of the author in the spelling that Iranian readers know (for example «لئو تولستوی», never
    «لف تولستوی»). The Persian Wikipedia title or Gemini can give another spelling: this table fixes it in code."""
    key = _fa_key(name_fa)
    fixed = {_fa_key(k): v for k, v in AUTHOR_FA_FIX.items()}
    if key in fixed:
        return fixed[key]
    en = " ".join(re.sub(r"[^a-z ]", " ", str(name_en or "").lower()).split())
    if en in AUTHOR_EN_FA:
        return AUTHOR_EN_FA[en]
    return str(name_fa or "").strip()


def fix_author_fa(book):
    """An author without a Persian name in the list: the title of the Persian Wikipedia article of the author (free, no
    Gemini call). Stays empty when there is none (the story spine then asks for it in its own call)."""
    if book.get("author_fa"):
        return book
    try:
        last = norm(book["author_en"].split()[-1])
        hits = [h_ for h_ in wiki_search("en", book["author_en"]) if last and last in norm(h_)]   # the same person, not a book
        if hits:
            t = wiki_title_fa(hits[0])
            if t:
                print(f"Persian author name from Persian Wikipedia: {t}", flush=True)
                book["author_fa"] = t
    except Exception as e:  # noqa: BLE001
        print(f"Persian author lookup failed ({e}).", flush=True)
    return book


def fix_title_fa(book):
    """The Persian title of the book comes from the list file or from Gemini and can be wrong (an invented or misspelled word
    that means nothing). The Persian Wikipedia title of the same book is the reference: when it exists and differs, it
    replaces the title."""
    title = wiki_title_fa(book.get("wikipedia_title_en") or book["title_en"])
    if title and norm_fa(title) != norm_fa(book.get("title_fa") or ""):
        print(f"Persian title corrected: '{book.get('title_fa')}' -> '{title}' (Persian Wikipedia).", flush=True)
        book["title_fa"] = title
    return book


def wiki_search(lang, query):
    try:
        d = wiki_api(lang, {"action": "query", "list": "search", "srsearch": query, "srlimit": 3})
        return [x["title"] for x in d["query"]["search"]]
    except Exception as e:  # noqa: BLE001
        print(f"Wikipedia search error: {e}", flush=True)
        return []


def split_wiki(text):
    """Return (intro, [(level-2 title, text including its sub-sections), ...])."""
    ms = list(HEAD.finditer(text))
    if not ms:
        return text.strip(), []
    lead = text[:ms[0].start()].strip()
    secs, cur_title, cur_parts = [], None, []
    for i, m in enumerate(ms):
        level, title = len(m.group(1)), m.group(2).strip()
        end = ms[i + 1].start() if i + 1 < len(ms) else len(text)
        body = text[m.end():end].strip()
        if level == 2:
            if cur_title is not None:
                secs.append((cur_title, "\n".join(cur_parts).strip()))
            cur_title, cur_parts = title, [body]
        elif cur_title is not None:
            cur_parts.append(f"{title}: {body}")
    if cur_title is not None:
        secs.append((cur_title, "\n".join(cur_parts).strip()))
    return lead, secs


def pick_significance(text):
    """Reception / legacy / influence / themes sections: facts for the closing wrap-up (why the novel matters)."""
    lead, secs = split_wiki(text)
    chosen = [(t, b) for t, b in secs if len(b) >= 80 and SIG_KEYS.search(t) and not PLOT_HEAD.match(t)]
    return "\n\n".join(f"[{t}]\n{b[:800]}" for t, b in chosen)


def pick_plot(text):
    """(lead, plot text) of an article: only the level-2 sections that tell the story."""
    lead, secs = split_wiki(text)
    chosen = [b for t, b in secs if len(b) >= 80 and PLOT_HEAD.match(t) and not PLOT_SKIP.search(t)]
    return lead, "\n\n".join(chosen)


# The plot / characters sections of the OTHER Wikipedias (free, same licence, no Gemini call). Another editor's summary of the
# same novel confirms the events, fills what the English one skips and shows the real meaning of a term.
EXTRA_LANGS = (("fa", "Persian"), ("fr", "French"), ("de", "German"), ("ru", "Russian"), ("es", "Spanish"))
PLOT_HEAD_LANG = {
    "fa": re.compile(r"^(خلاصه|داستان|طرح|پیرنگ|مضمون|پیرنگ)", re.I),
    "fr": re.compile(r"^(résumé|resume|intrigue|synopsis|histoire|argument|trame|contenu)", re.I),
    "de": re.compile(r"^(handlung|inhalt|inhaltsangabe|zusammenfassung|kurzinhalt)", re.I),
    "ru": re.compile(r"^(сюжет|содержание|краткое содержание)", re.I),
    "es": re.compile(r"^(argumento|sinopsis|resumen|trama)", re.I),
}
CHAR_HEAD = re.compile(r"^(characters?|main characters?|principal characters?|major characters?|cast of characters|cast)\b", re.I)
EXTRA_WORDS_MAX = int(os.environ.get("AZIM_EXTRA_WORDS") or 600)      # words taken from one other-language summary
EXTRA_SOURCES = int(os.environ.get("AZIM_EXTRA_SOURCES") or 3)       # at most this many other-language summaries


THEME_HEAD = re.compile(r"^(themes?|themes and motifs|analysis|interpretation|symbolism|style and themes|major themes|"
                        r"literary (?:analysis|significance)|meaning)\b", re.I)


def pick_themes(text):
    """The 'Themes' / 'Analysis' sections: the heart of the book (what it is REALLY about). Never a source of events."""
    lead, secs = split_wiki(text)
    return "\n\n".join(b for t, b in secs if len(b) >= 150 and THEME_HEAD.match(t))


def pick_characters(text):
    """The 'Characters' section of the English article: who is who (ages, roles, relations). Never a source of events."""
    lead, secs = split_wiki(text)
    chosen = [b for t, b in secs if len(b) >= 120 and CHAR_HEAD.match(t)]
    return "\n\n".join(chosen)


def fetch_extra_plots(title_en, en_words):
    """[(language name, plot text)] from other-language Wikipedias (interlanguage links of the English article). Any failure
    only means fewer extra sources: the English Plot alone is always enough."""
    out = []
    try:
        d = wiki_api("en", {"action": "query", "prop": "langlinks", "lllimit": "max", "redirects": 1, "titles": title_en})
        links = {x["lang"]: x["title"] for x in (d["query"]["pages"][0].get("langlinks") or [])}
    except Exception as e:  # noqa: BLE001
        print(f"Other-language Wikipedia links not found ({e}).", flush=True)
        return out
    for lang, name in EXTRA_LANGS:
        if len(out) >= EXTRA_SOURCES:
            break
        t = links.get(lang)
        if not t:
            continue
        try:
            found = wiki_fulltext(lang, t)
            if not found:
                continue
            lead, secs = split_wiki(found[1])
            plot = "\n\n".join(b for tt, b in secs if len(b) >= 80 and PLOT_HEAD_LANG[lang].match(tt.strip()))
            words = plot.split()
            if len(words) < max(150, int(en_words * 0.5)):          # a thin section adds nothing
                continue
            lead_w = " ".join(lead.split()[:180])
            out.append((name, (f"INTRODUCTION ({name}): {lead_w}\n\nPLOT: " if lead_w else "") + " ".join(words[:EXTRA_WORDS_MAX]),
                        f"https://{lang}.wikipedia.org/wiki/" + urllib.parse.quote(t.replace(" ", "_"))))
            print(f"Extra source: {name} Wikipedia plot, {len(words)} words (using {min(len(words), EXTRA_WORDS_MAX)}).", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"Extra source {lang} skipped ({e}).", flush=True)
    return out


def fetch_wiki(book):
    """The English Wikipedia article of the novel: lead, Plot section and a short 'significance' text."""
    last = (book["author_en"].replace("\u200c", "").lower().split() or [""])[-1]
    found = None
    for c in (book.get("wikipedia_title_en"), book["title_en"]):
        if c:
            found = wiki_fulltext("en", c)
            if found:
                break
    if not found:
        for t in wiki_search("en", f'{book["title_en"]} {book["author_en"]}'):
            found = wiki_fulltext("en", t)
            if found:
                break
    if not found:
        return None
    title, text = found
    if last and last not in text.replace("\u200c", "").lower():
        print(f"Wikipedia page '{title}' does not mention the author: ignored.", flush=True)
        return None
    lead, plot = pick_plot(text)
    return {"title": title, "lead": lead, "plot": plot, "plot_words": len(plot.split()),
            "sig": pick_significance(text), "chars": pick_characters(text),
            "themes": pick_themes(text)}


def attribution_text(src):
    """The credit under every video: what the text is made from (the Wikipedia article, with a link), who wrote it (the page
    history), the licence with its link, that the text was changed (summarised and rewritten) and that this video text is shared
    under the same licence (CC BY-SA 4.0 asks for exactly this)."""
    url = str(src.get("url") or "").strip()
    # VERY SHORT (user's decision, Nov 24, 2026): two lines, all inside the caption (no reply under the video any more).
    # CC BY-SA 4.0 still gets what it needs: the source (with its link), that the text was summarised, and the licence name.
    lines = ["منبع: ویکی‌پدیا (خلاصه‌شده) · مجوز CC BY-SA 4.0"]
    if src.get("gutenberg"):
        lines.append("متن کامل کتاب (دامنهٔ عمومی): Project Gutenberg")
    if url:
        lines.append(url)
    return "\n".join(lines)


GUTENBERG_ON = os.environ.get("AZIM_GUTENBERG", "1") != "0"


GUT_EXTRA = {"quotes": [], "angle": "", "used": False}


def _flat(t):
    return re.sub(r"[^a-z0-9]+", " ", str(t).lower()).strip()


def verified_quotes(quotes, full_text):
    """Only quotes that really stand in the book's own text (checked by code, not trusted): 4 to 30 words each, at most 4."""
    flat_full = " " + _flat(full_text) + " "
    out = []
    for q in quotes or []:
        q = " ".join(str(q).split()).strip(" \"“”")
        n = len(q.split())
        if 4 <= n <= 30 and (" " + _flat(q) + " ") in flat_full and q not in out:
            out.append(q)
    return out[:4]


def gutenberg_digest(book):
    """Public-domain novels only: the full text from Project Gutenberg (free, 2 s pause) is read by ONE Gemini call and turned into a
    chapter-by-chapter plot digest (order of events, who is who). Any problem returns "" and the Wikipedia source is used alone."""
    GUT_EXTRA.update({"quotes": [], "angle": "", "used": False})
    if not GUTENBERG_ON:
        return ""
    try:
        last = re.sub(r"[^a-z]", "", str(book.get("author_en") or "").lower().split()[-1]) if book.get("author_en") else ""
        r = requests.get("https://gutendex.com/books/", params={"search": f"{book['title_en']} {book.get('author_en') or ''}"},
                         headers=WIKI_HEADERS, timeout=40)
        time.sleep(2)
        if r.status_code != 200:
            return ""
        url = None
        for it in (r.json().get("results") or [])[:8]:
            names = " ".join(a.get("name", "") for a in (it.get("authors") or [])).lower()
            title_ok = norm(book["title_en"]) in norm(it.get("title") or "") or norm(it.get("title") or "") in norm(book["title_en"])
            fm = it.get("formats") or {}
            u = next((fm[k] for k in fm if k.startswith("text/plain") and not k.endswith(".zip")), None)
            if u and title_ok and last and last in re.sub(r"[^a-z ]", "", names):
                url = u
                break
        if not url:
            print("Gutenberg: no full text for this novel (not public domain or not found).", flush=True)
            return ""
        t = requests.get(url, headers=WIKI_HEADERS, timeout=90)
        time.sleep(2)
        if t.status_code != 200 or len(t.text) < 30000:
            return ""
        txt = t.text
        a = re.search(r"\*\*\* ?START OF[^\n]*\n", txt)
        b = re.search(r"\*\*\* ?END OF", txt)
        txt = txt[a.end():b.start()] if a and b and b.start() > a.end() else txt
        txt = re.sub(r"\r", "", txt)
        full_txt = txt
        if len(txt) > 330000:                       # a very long novel: 14 even slices across the whole book
            n_, sl = 14, 330000 // 14
            step = (len(txt) - sl) // (n_ - 1)
            txt = "\n[...]\n".join(txt[k * step:k * step + sl] for k in range(n_))
        prompt = f"""Below is the full text (or evenly spaced parts of it, separated by [...]) of the novel "{book['title_en']}" by {book.get('author_en')}.
Write a PLOT DIGEST in English of 700 to 1000 words: who the main people are (age or job, relation to the hero, what each wants),
then every important event in the exact order of the book, each with its cause and its result, and the ending. Only what the text
says; nothing from memory; write every name as in the text.
Also give "quotes": 3 to 5 SHORT exact quotations (5 to 25 words each, copied letter for letter from the text) of the most meaningful or beautiful
sentences, and "angle": ONE specific concrete observation about THIS book (a motif, a repeated image, a contrast, a detail of how the author
tells it) that a general summary would not mention, in one English sentence.
Return JSON {{"digest": "...", "quotes": ["..."], "angle": "..."}}
TEXT:
{txt}"""
        d = gemini_json(prompt, minutes=10, models=CHEAP_MODELS)
        dg = " ".join(str(d.get("digest") or "").split())
        if len(dg.split()) < 300:
            return ""
        GUT_EXTRA["quotes"] = verified_quotes(d.get("quotes"), full_txt)
        GUT_EXTRA["angle"] = " ".join(str(d.get("angle") or "").split())[:300]
        GUT_EXTRA["used"] = True
        print(f"Gutenberg: plot digest from the full text, {len(dg.split())} words, {len(GUT_EXTRA['quotes'])} verified quote(s).", flush=True)
        return dg
    except (GeminiBlocked, GeminiQuotaExhausted):
        raise
    except Exception as e:  # noqa: BLE001
        print(f"Gutenberg digest skipped: {e}", flush=True)
        return ""


def fetch_source(book):
    """Facts for the video: ONLY the Plot section of the English Wikipedia article (+ its introduction and a short
    significance text for the closing wrap-up). Nothing comes from memory. None if the novel has no usable Plot."""
    en = fetch_wiki(book)
    if not en or not en["plot"]:
        print("No Plot section on Wikipedia for this novel.", flush=True)
        return None
    pw = en["plot_words"]
    if pw < PLOT_MIN_WORDS or pw > PLOT_MAX_WORDS:
        print(f"The Plot section has {pw} words (allowed {PLOT_MIN_WORDS}-{PLOT_MAX_WORDS}): novel skipped.",
              flush=True)
        return None
    parts = ["INTRODUCTION (what the novel is, who wrote it, when):\n" + en["lead"][:900],
             f"PLOT (an editor-reviewed concise summary of the whole story, {pw} words; the ONLY source of "
             "the events):\n" + en["plot"]]
    n_core = len(parts)
    extra_urls = []
    for name_, txt_, url_ in fetch_extra_plots(en["title"], pw):
        extra_urls.append(url_)
        parts.append(f"SECOND SOURCE - PLOT from the {name_} Wikipedia (another editor's summary of the SAME novel: use it to "
                     "confirm events, to fill what the English PLOT skips and to understand a term; when they disagree the "
                     "English PLOT wins; write every name as in the English text):\n" + txt_)
    if en.get("themes"):
        parts.append("THEMES AND MEANING (what the book is REALLY about: use ONLY for the opening hook, the want and fear of the "
                     "heroes and the wrap-up; NEVER a source of events):\n" + " ".join(en["themes"].split()[:450]))
    if en.get("chars"):
        parts.append("CHARACTERS (only to know who is who: ages, roles and relations; NEVER a source of events):\n"
                     + " ".join(en["chars"].split()[:450]))
    if en["sig"]:
        parts.append("SIGNIFICANCE (themes, reception, legacy: use ONLY for the closing wrap-up, to say why the "
                     "novel matters):\n" + en["sig"][:1500])
    dg_ = gutenberg_digest(book)
    if dg_:
        parts.insert(2, "FULL-TEXT DIGEST (written from the book's own full text: it fixes the ORDER of events, who is who and every "
                        "cause and result; when it differs from the PLOT, use the digest for order and relations):\n" + dg_)
        n_core += 1
    core = list(parts[:n_core])
    if en["sig"]:
        core.append("SIGNIFICANCE (themes, reception, legacy: use ONLY for the closing wrap-up, to say why the "
                    "novel matters):\n" + en["sig"][:1500])
    url = "https://en.wikipedia.org/wiki/" + urllib.parse.quote(en["title"].replace(" ", "_"))
    print(f"Source: Wikipedia Plot section, {pw} words (+ {len(parts) - 2 - bool(en['sig'])} extra part(s)).", flush=True)
    return {"text": "\n\n".join(parts), "text_write": "\n\n".join(core), "en_words": pw, "url": url, "title": en["title"],
            "credit": "منبع خلاصه: ویکی‌پدیا (CC BY-SA)", "extra_urls": extra_urls,
            "gutenberg": bool(GUT_EXTRA["used"]), "quotes": list(GUT_EXTRA["quotes"]), "angle": GUT_EXTRA["angle"]}


def plan_length(src):
    """The narration is about as long as the Plot summary itself: short, dense, nothing added."""
    # every video must last more than 8 and less than 12 minutes: never fewer than MIN_WORDS, never more than MAX_WORDS
    w_ = src["en_words"]
    floor_ = MIN_WORDS if w_ >= 700 else min(MIN_WORDS, max(MIN_FINAL_WORDS, int(w_ * 1.3)))   # a SHORT Plot is not stretched far beyond its source (but stays above 3 minutes)
    target = int(max(floor_, min(MAX_WORDS, w_ * 1.2)))   # a Persian retelling is a little longer than the English Plot
    n = max(8, round(target / 58))
    lo, hi = max(5, n - 1), n + 1
    return lo, hi, f"{int(target * 0.9)} to {int(target * 1.1)}"


# ---------------------------------------------------------------- script
# The picture styles. The robot only CHOOSES a key (by the rules below); the exact style words are fixed here, so
# the robot can never invent a wrong or mixed style.
STYLES = {
    # ONE fixed style for ALL videos (the user's choice, Nov 19, 2026, from his 3 sample pictures): a hand-drawn PENCIL SKETCHBOOK
    # illustration - thin confident contour lines, loose visible sketch strokes, soft graphite shading with light hatching, large
    # expressive eyes, hair drawn as many fine flowing strands, semi-realistic attractive characters with animated-film appeal, on
    # white paper. Only the first 4 comma pieces go into most prompts, so the style is inside those 4 pieces.
    "storybook": (("finished hand-drawn pencil illustration with thin confident contour lines and clean precise fine hatching, "
                  "gray and black graphite pencil only with no color at all, "
                  "soft graphite shading with light hatching on white paper, "
                  "attractive semi-realistic characters with symmetrical faces and natural-size expressive eyes never a caricature, "
                  "hair of many fine flowing strand lines, "
                  "natural realistic human proportions with a real neck and shoulders and chest under a head of natural size and never a caricature and never a big head on a small body, "
                  "richly detailed backgrounds drawn with many small pencil-line objects and textures, "
                  "whole picture in this one style, never a photograph"),
                  "every book (this is the only style)"),
}
FIXED_STYLE = STYLES["storybook"][0]
STYLE_GUIDE = "\n".join(f'  * "{k}": use for {v[1]}.' for k, v in STYLES.items())

TONE_RULES = """- TONE AND FLOW: a warm storyteller who tells the story to ONE listener, like a friend on a quiet evening, with
  real feeling that follows the story: curiosity at the start, tension when things get hard, sadness or tenderness
  where the story is sad or tender, quiet hope or irony at the end. The feeling lives in the choice of words and in the
  rhythm, never in invented facts, never exaggerated, never theatrical, never a news-reader voice.
  The text must FLOW as ONE continuous story: every sentence grows out of the previous one through a connector or a
  reference («اما»، «بعد از آن»، «برای همین»، «در همین حال»، «تا این‌که»، «با این همه»، «چون»). It must NEVER be a list of
  short, separate statements. Sentences of 8 to 22 words (a few short ones only for emphasis), 3 to 5 sentences per
  paragraph, and the last sentence of a paragraph leads into the next paragraph.
  EVERYDAY WORDS: no old or bookish expression that a listener may not know (never «کند و بند»): say it in plain words.
  CAUSE-AND-EFFECT CHAIN: the story is told as one chain of links. Before the events, the hero and his or her goal are introduced; then
  every sentence is ONE link: what happens, why («چون…»), and what follows («پس…»، «در نتیجه…»); the next sentence starts from the
  result of this one. Every important event of the source is told, in the order of the source; a sentence that is
  not a link of the chain is not written.
  IMPORTANT EVENTS IN DETAIL (user rule, Dec 22, 2026): a turning point, crime, death, discovery, confrontation and the ending get 3 to 6 sentences that say
  exactly who, where, why, HOW it happened (step by step, with the object used) and what followed, only with facts of the source.
  NATURAL PERSIAN: never put a connector phrase at the start of every sentence; never «در نتیجه» or «برای همین» twice in one paragraph.
  CLARITY RULE (the listener must never be confused): at the FIRST mention every person gets a few words that tell who he or she
  is (age or job, and the relation to the hero); every place and time change is announced; a pronoun always points to ONE
  clear person; every event is told with its cause («چون…») and its result; the hero's goal is said before the events that
  serve it; a vague sentence («اوضاع بد شد») is replaced by the concrete thing that happened.
  ROSARY-THREAD RULE: every sentence after the first of a paragraph hangs on the one before it like a bead on a thread: it begins
  with a connector («چون»، «برای همین»، «اما»، «سپس»، «در نتیجه»، «تا این‌که») or with the person, thing or result of the sentence
  before it, and the thing the previous sentence ended with is the thing this one starts from. Two sentences in a row never begin
  with the same word. NEVER say the same fact twice: a sentence that repeats an earlier one is simply not written.
  Use vivid concrete verbs; show the character's state of mind when the source states it.
  Clean standard spoken Iranian Persian (no slang contractions such as «میگم» or «اون»); never stiff written-style forms
  such as «نمود»، «گردید»، «می‌باشد»، «لذا»، «مذکور»; no advertising tone.
  Punctuation guides the voice: commas for breath, «…» for suspense, «؟» for a real question (rare), «!» only for
  strong emotion.
  ACCURACY RULE (exact, never vague): every sentence states ONE concrete fact that the SOURCE TEXT states (who did what, to whom, where, why, with
  what result); a claim, motive, number or name that the source does not have is never written; who did what to whom is never swapped; the events keep
  EXACTLY the order of the source (a later event is never told earlier and then repeated); a sentence that is only a mood, a comment or a general
  remark is not written; an event is told with the thing that made it important (the cause, the price or the result).
  ROSARY-THREAD AND CLARITY RULE (exact, checked by code and by a viewer test): the story is ONE chain like beads on a thread: every sentence
  answers the question that the sentence before it raised (why? what happened next? with what result?) and begins with a connector
  («چون»، «برای همین»، «اما»، «بعد از آن»، «در نتیجه»، «تا این‌که») or with the name or pronoun that points back; every event is told as
  WANT or cause, then action, then result; a jump of place or time always has a bridge sentence («سه سال بعد»، «همان شب»، «در شهر دیگر»);
  every person is introduced ONCE, in the sentence where he or she first matters, with who he or she is (the relation to the hero or
  the job), never a bare name; one paragraph tells ONE important event of the spine from its cause to its result; no sentence that only
  comments, repeats or decorates. The viewer must be able to retell the whole story from the narration alone, with nothing unclear.
  MAKE THE LISTENER CURIOUS AND MOVED (a retelling that is only correct is boring): the video opens with ONLY the name of the book
  and its author (NO summary, NO hook, NO teaser: nothing of the story is told before its turn); the WANT and the FEAR of
  each hero (what he or she risks) are said in plain words the first time he or she matters; every turning point, loss,
  betrayal, discovery and the ending gets weight: a short sentence of its own and ONE concrete detail from the source (an
  object, a place, a spoken line, a gesture) that makes the moment memorable; a scene ends on the question or the tension that
  the next event answers; irony and the price of a choice are said when the source shows them. Everything comes from the
  source: nothing is invented and no spoiler comes before its turn.
- WHO IS WHO (user rule, Dec 14, 2026): the viewer must always know EVERY character, being or group: the FIRST time one appears OR is only
  talked about (a wizard the hero must visit, a king, a witch, a stranger, a group) say in the same or the next sentence WHO or WHAT it is,
  what it can do or why it matters, why it is part of the story right now and how it is related to the hero (friend, enemy, helper, goal,
  ruler). Nobody and nothing stays unexplained until later: a goal such as «go to the Wizard» is explained BEFORE the hero sets out.
- THE AUTHOR IS NAMED ONLY ONCE: in the opening title sentence. Never write another sentence about who wrote the book (no «this book was
  written by...», no «the author wrote...» with his or her name); a sentence is never told twice, in the same or in other words."""

MEANING_RULE = """- MEANING, NOT WORDS - THE LISTENER MUST NEVER HEAR SOMETHING ILLOGICAL. The source is English. Never translate word for
  word. Before you write a sentence, ask: "Is this sentence logical in the real world of THIS story? Could it really
  happen as I wrote it?" When the literal reading is impossible, absurd or silly (a spaceship that «commits suicide», a house
  that «dies», a city that «sleeps», an ocean that «thinks», a thing that does something only a person can do), the author
  meant something ELSE: a metaphor, a personification, irony, a euphemism, a technical term, a nickname, an idiom or a double
  meaning (ایهام). Find the real meaning from the whole story and the SOURCE TEXT, and write what REALLY happened in plain,
  natural Persian (for example a ship that «kills itself» = the ship destroys itself on purpose, so write that it destroyed
  itself). When a word has two meanings at once, write the meaning that the story needs; add the second one in a short
  clause only if the listener would miss the point without it. This applies to the NAMES, TITLES and NICKNAMES of the heroes too: a name can be a pun, a pen name or a double meaning (a
  narrator called «A Square» may really be a square-shaped being): decide what each hero REALLY is from the whole story and
  the source, never from the name read literally. Never invent a meaning that the source and the story do not
  support: when you are not sure, write the plain physical fact that the source states. Every sentence must make sense to a
  Persian listener who never read the book.
- FAMILY WORDS ARE TRANSLATED, NEVER WRITTEN BY SOUND: Ma / Mama / Mom = «مادر», Pa / Papa / Dad = «پدر», Grampa / Grandpa =
  «پدربزرگ», Granma / Grandma / Gran = «مادربزرگ», Uncle = «عمو» or «دایی», Aunt = «عمه» or «خاله» (as the family tree needs). NEVER
  «ما» for a mother, NEVER «پا» for a father, NEVER «گرن‌پا» or «گرن‌ما». When the book calls the mother «Ma Joad», write «مادرِ
  خانوادهٔ Joad» at her first mention and «مادر» after that."""

NAMES_RULE = """- NAMES: write the names of people, places, the novel and its author in ENGLISH (Latin) letters, as in the
  SOURCE TEXT (for example Holden, The Catcher in the Rye). SHORT NAMES: a long name misleads the listener. A person with
  a name of several parts (first name, middle name, patronymic, family name, title) is called ONLY by the FIRST name
  (Natasha Ilyinichna Rostova becomes Natasha; Prince Andrei Nikolayevich Bolkonsky becomes Andrei), in EVERY sentence,
  always the same short name; two people with the same first name are told apart by their role («Andrei, the prince»).
  A long place name is shortened to its main word. The title of the novel and the name of its author stay complete. A voice reads them in English. Everything else is
  Persian: never write any other English word and never write digits (numbers as Persian words). Put a space between a
  Persian word and a name, never glue Persian letters to a Latin name (no «Holden‌ی»). If grammar needs a suffix on a name,
  rephrase so that the name stands alone. ANIMALS AND THINGS ARE NEVER NAMES: a shark, a fish, a marlin, a boat, a sea, a
  harpoon... are written in PERSIAN (کوسه، ماهی، مارلین، قایق، دریا، نیزه), also at the start of a sentence, never in English
  letters and never with a capital letter."""


# Starting points that guarantee VARIETY (the source, the place, the era and the age always win over them).
DIVERSITY_SLOTS = (
    ("black hair", "tall and thin", "burnt orange"),
    ("blond hair", "short and round", "deep red"),
    ("red or copper hair", "broad-shouldered and muscular", "navy blue"),
    ("gray or white hair", "slim, of medium height", "mustard yellow"),
    ("dark brown hair", "small and frail", "purple"),
    ("light brown hair", "heavy and tall", "light gray"),
)


EYE_COLORS = ("dark brown eyes", "blue eyes", "green eyes", "hazel eyes", "gray eyes", "light brown eyes")
_VARIETY = {"offset": 0}        # set per book: the main character of one video never gets the same slot as in the next one


def set_variety(book):
    """The starting slots, the accessories and the face numbers are rotated by the title of the book, so the main
    characters of different videos do not all look alike (always the same hair, the same coat and the same hat)."""
    n = _VARIETY.get("n")                  # the number of videos already posted: video 1, 2, 3... get slot 1, 2, 3...
    if n is None:
        n = zlib.crc32(norm(book.get("title_en") or "").encode("utf-8"))
    _VARIETY["offset"] = n % len(DIVERSITY_SLOTS)


def diversity_text():
    off = _VARIETY["offset"]
    rows = "\n".join(f"  character {k + 1}: {DIVERSITY_SLOTS[(k + off) % len(DIVERSITY_SLOTS)][0]}; "
                     f"{DIVERSITY_SLOTS[(k + off) % len(DIVERSITY_SLOTS)][1]}; "
                     f"main outfit color {DIVERSITY_SLOTS[(k + off) % len(DIVERSITY_SLOTS)][2]}; "
                     f"{EYE_COLORS[(k * 5 + off * 2 + 1) % len(EYE_COLORS)]}"
                     for k in range(len(DIVERSITY_SLOTS)))
    return ("- VARIETY SLOTS (starting points so that nobody looks alike; the SOURCE, the place, the era, the gender and "
            "the age always win: when a slot does not fit a character, choose another hair color, eye color, build and "
            "outfit color that nobody else has). The look of every character comes from the source, the era, the job and these "
            "slots:\n" + rows)


# ----- every character gets a DIFFERENT hair color, shirt color and trousers/skirt color (checked by CODE, not only
# by the prompt): when two characters share one of them, the later one gets a free color from the palette.
_COLOR_FAMILIES = (
    ("black", "black"), ("white", "white"), ("gray", "gray"), ("grey", "gray"), ("silver", "gray"),
    ("red", "red"), ("crimson", "red"), ("maroon", "red"), ("burgundy", "red"), ("copper", "red"),
    ("auburn", "red"), ("ginger", "red"), ("pink", "pink"), ("orange", "orange"), ("yellow", "yellow"),
    ("mustard", "yellow"), ("gold", "yellow"), ("blond", "yellow"), ("green", "green"), ("olive", "green"),
    ("teal", "teal"), ("blue", "blue"), ("navy", "blue"), ("purple", "purple"), ("violet", "purple"),
    ("brown", "brown"), ("tan", "brown"), ("beige", "cream"), ("cream", "cream"),
)
OUTFIT_PALETTE = ("red", "navy blue", "forest green", "mustard yellow", "purple", "white", "black", "orange", "teal",
                  "brown", "gray", "pink")
HAIR_PALETTE = ("black", "blond", "copper red", "brown")


def color_family(s):
    s = str(s or "").lower()
    for key, fam in _COLOR_FAMILIES:
        if key in s:
            return fam
    return ""


def _swap_in(txt, olds, new, what):
    for w in olds:
        if what == "hair":      # the color word that stands in front of the word "hair"
            t2, n = re.subn(rf"\b{re.escape(w)}\b(?=(?:[\s-]+\w+){{0,2}}[\s-]+hair)", new, txt, count=1, flags=re.I)
            if n:
                return t2, True
        t2, n = re.subn(rf"\b{re.escape(w)}\b", new, txt, count=1, flags=re.I)
        if n:
            return t2, True
    return txt, False


def _swap_color(c, old, new, what):
    """Write the new color into the look sheet and the short tag instead of the old one (the exact old words first,
    then any word of the same color family). Only when the color is not written there, a short note is added."""
    fam = color_family(old)
    olds = ([str(old)] if old else []) + [k for k, f in _COLOR_FAMILIES if f == fam and k != str(old).lower()]
    for key in ("look_en", "tag_en"):
        txt = c.get(key) or ""
        if not txt:
            continue
        txt2, done = _swap_in(txt, olds, new, what)
        if not done:
            txt2 = txt.rstrip(". ") + f". The {what} color is {new}."
        c[key] = txt2


FACE_TYPES = (
    "a round face with full cheeks and a small snub nose",
    "a long narrow face with a high forehead and a long straight nose",
    "a square face with a strong jaw and a broad nose",
    "an oval face with high cheekbones and large almond-shaped eyes",
    "a heart-shaped face with a pointed chin and a small pointed nose",
    "an angular face with deep-set eyes, thick eyebrows and a hooked nose",
    "a soft wide face with a full chin and small close-set eyes",
    "a thin face with sharp cheekbones and hollow cheeks",
)
FACE_LIST_TXT = "; ".join(f"{k + 1} = {v}" for k, v in enumerate(FACE_TYPES))


def enforce_distinct_faces(chars, picks):
    """Every character gets a DIFFERENT face type (the program decides, not the robot): the type is written into the look
    sheet, from which the reference portrait is drawn, so no two reference faces start from the same description."""
    used = set()
    for k, c in enumerate(chars):
        if c.get("nonhuman"):
            continue                                   # a shape, an animal... has no human face type
        want = picks.get(k)
        if want is None or not (0 <= want < len(FACE_TYPES)) or want in used:
            order = [(x + _VARIETY["offset"]) % len(FACE_TYPES) for x in range(len(FACE_TYPES))]
            want = next((x for x in order if x not in used), k % len(FACE_TYPES))
        used.add(want)
        c["face_en"] = FACE_TYPES[want]
        c["look_en"] = str(c.get("look_en") or "").rstrip(". ") + f". Face: {FACE_TYPES[want]}."
    return chars


_LAYERS_M = ("a sleeveless vest over the shirt", "a long open coat over the shirt", "suspenders over the rolled-sleeve shirt",
             "a short jacket over the shirt", "a knitted sweater")
_LAYERS_F = ("a shawl over the blouse", "a long cardigan over the blouse", "an apron over the dress",
             "a short jacket over the blouse", "a knitted sweater")


def enforce_distinct_garments(chars):
    """Two characters never wear the same kind of upper garment: the later one gets another layer (vest, coat, shawl...)."""
    seen = set()
    for k, c in enumerate(chars):
        key = re.sub(r"[^a-z ]", "", str(c.get("top_en") or "").lower()).strip()
        if key and key in seen:
            text = (str(c.get("look_en") or "") + " " + str(c.get("tag_en") or "")).lower()
            female = bool(re.search(r"\b(woman|girl|female|lady|mother|daughter|wife|she)\b", text))
            pool = _LAYERS_F if female else _LAYERS_M
            for off in range(len(pool)):
                layer = pool[(k + off) % len(pool)]
                lk = re.sub(r"[^a-z ]", "", layer.lower())
                if lk not in seen:
                    print(f"Cast: {c.get('name')} wore the same kind of garment as another character: now '{layer}'.",
                          flush=True)
                    c["top_en"] = f"{c['top_en']} and {layer}"
                    c["look_en"] = str(c.get("look_en") or "").rstrip(". ") + f". Also wears {layer}."
                    key = re.sub(r"[^a-z ]", "", c["top_en"].lower()).strip()
                    break
        seen.add(key)
    return chars


_NEUTRAL_FAMILIES = ("black", "gray", "brown", "white", "cream")
_VIVID_TOPS = ("red", "mustard yellow", "forest green", "purple", "teal", "orange", "navy blue", "pink")


def enforce_vivid_tops(chars):
    """Free check in code: at most ONE character wears a dull top (black, gray, brown, white, cream); every other one gets
    a clear color, so that the viewer tells the people apart at first sight."""
    seen_dull = False
    for c in chars:
        val = str(c.get("top_color") or "").strip()
        fam = color_family(val)
        if not fam:
            continue
        if fam in _NEUTRAL_FAMILIES:
            if not seen_dull:
                seen_dull = True
                continue
            taken = {color_family(x.get("top_color") or "") for x in chars if x is not c}
            free = [v for v in _VIVID_TOPS if color_family(v) not in taken]
            if free:
                print(f"Cast: {c.get('name')} wore a dull top color '{val}': changed to '{free[0]}' (easier to tell apart).",
                      flush=True)
                _swap_color(c, val, free[0], "shirt")
                c["top_color"] = free[0]
    return chars


_FACIAL = ("clean-shaven", "a neat mustache", "a full beard", "a short stubble beard", "a goatee", "long sideburns")
# the words that are pasted into the pictures: a clean-shaven man must never get a mustache out of nothing
FACIAL_TEXT = {"clean-shaven": "clean-shaven with a bare smooth upper lip and chin"}
_FH_WORDS = re.compile(r"(?:\b(?:thick|bushy|neat|full|long|short|gray|grey|white|black|dark|brown|red|blond|trimmed|small|"
                       r"well-groomed)\s+){0,2}(?:mustache|moustache|beard|goatee|stubble|sideburns|whiskers)\b|\bclean[- ]shaven\b",
                       re.I)
_FEMALE_TXT = re.compile(r"\b(woman|girl|female|lady|mother|daughter|wife|she|queen|princess|maid|nun)\b", re.I)


def _norm_facial(v):
    v = str(v or "").lower()
    if not v.strip():
        return ""
    if re.search(r"clean|shaved|none|no facial|smooth", v):
        return "clean-shaven"
    if "goatee" in v:
        return "a goatee"
    if "stubble" in v:
        return "a short stubble beard"
    if "beard" in v:
        return "a full beard"
    if re.search(r"mustache|moustache", v):
        return "a neat mustache"
    if re.search(r"sideburn|whisker", v):
        return "long sideburns"
    return ""


_MALE_ONLY_RX = re.compile(r"[;,]?\s*\b(?:facial hair\s*:?\s*)?(?:clean[- ]shaven(?: with a bare smooth upper lip and chin)?|"
                           r"(?:a |an )?(?:short )?(?:stubble )?(?:beard|mustache|moustache|goatee)|(?:long )?sideburns)\b", re.I)


def feminine_face(c):
    """A woman or girl never carries a man's words («clean-shaven», beard...): the picture model drew her with a man's face."""
    head = " ".join(str(c.get(k) or "") for k in ("tag_en", "look_en"))[:120]
    if c.get("nonhuman") or not re.search(r"\b(?:woman|girl|female|lady)\b", head, re.I):
        return c
    for k in ("look_en", "tag_en", "key_en"):
        if c.get(k):
            c[k] = _MALE_ONLY_RX.sub("", str(c[k])).strip(" ,;")
    c["facial_hair"] = c["facial_en"] = ""
    if "feminine" not in str(c.get("key_en") or ""):
        c["key_en"] = (str(c.get("key_en") or "") + ", feminine face").strip(" ,")
    return c


def set_facial_hair(chars):
    """Free check in code: EVERY man of 16 or older has one stated kind of facial hair (clean-shaven is a state too), different
    from the other men (clean-shaven at most twice), written into his look sheet and his key line, so he is the same in every
    picture and nobody gets a mustache out of nothing. The state of the source wins."""
    used, clean = set(), 0
    off = _VARIETY.get("offset", 0)
    men = []
    for c in chars:
        text = " ".join(str(c.get(k) or "") for k in ("look_en", "tag_en"))
        try:
            age = int(re.findall(r"\d+", str(c.get("age") or ""))[0])
        except (IndexError, ValueError):
            age = 30
        if c.get("nonhuman") or _FEMALE_TXT.search(text) or age < 16:
            c["facial_en"] = ""
            continue
        men.append((c, text))
    for k, (c, text) in enumerate(men):
        fh = _norm_facial(c.get("facial_hair"))
        if not fh:
            m_ = _FH_WORDS.search(text)
            fh = _norm_facial(m_.group(0)) if m_ else ""
        if not fh or (c.get("facial_hair_in_source") is not True and (fh in used and fh != "clean-shaven" or (fh == "clean-shaven" and clean >= 2))):
            for step in range(len(_FACIAL)):
                cand = _FACIAL[(k + off + step) % len(_FACIAL)]
                if (cand not in used and cand != "clean-shaven") or (cand == "clean-shaven" and clean < 2 and not fh):
                    fh = cand
                    break
            else:
                fh = fh or "clean-shaven"
        used.add(fh)
        clean += fh == "clean-shaven"
        c["facial_en"] = fh
        for key in ("look_en", "tag_en"):
            t = _FH_WORDS.sub("", str(c.get(key) or ""))
            for _ in range(4):                                                   # «with a , brown hair» -> «, brown hair»
                t = re.sub(r"\b(?:with|and|a|an|the)\s*(?=[,;.]|$)", "", t)
            t = re.sub(r"[,;]\s*(?=[,;.])", "", t)
            t = re.sub(r"\s+([,;.])", r"\1", t)
            t = re.sub(r"^[,;\s]+", "", t)
            c[key] = " ".join(t.split())
        c["look_en"] = c["look_en"].rstrip(". ") + f". Facial hair: {FACIAL_TEXT.get(fh, fh)}."
    return chars


def enforce_distinct_cast(chars):
    """No two characters share a hair color, a shirt color or a trousers/skirt color (two old people may both have gray
    hair). Fills "key_en": the short who-wears-what line that is pasted into every picture of the person."""
    set_facial_hair(chars)
    humans = [c for c in chars if not c.get("nonhuman")]
    enforce_distinct_garments(humans)
    enforce_distinct_hairstyles(humans)
    enforce_vivid_tops(humans)
    used = {"hair_color": set(), "top_color": set(), "bottom_color": set()}
    for c in chars:
        if c.get("nonhuman"):                          # drawn as what it is: its key line is its short look
            c["key_en"] = char_tag(c)
            continue
        try:
            age = int(re.findall(r"\d+", str(c.get("age") or ""))[0])
        except (IndexError, ValueError):
            age = 0
        for field, what, palette in (("hair_color", "hair", HAIR_PALETTE), ("top_color", "shirt", OUTFIT_PALETTE),
                                     ("bottom_color", "trousers or skirt", OUTFIT_PALETTE)):
            val = str(c.get(field) or "").strip()
            fam = color_family(val)
            if not fam:
                continue
            old_ok = field == "hair_color" and age >= 60 and fam in ("gray", "white")
            if fam in used[field] and not old_ok:
                pool = (("gray", "white") + palette) if (field == "hair_color" and age >= 60) else palette
                free = [p for p in pool if color_family(p) not in used[field]]
                if free:
                    print(f"Cast: {c.get('name')} shared the {what} color '{val}': changed to '{free[0]}'.", flush=True)
                    _swap_color(c, val, free[0], what)
                    c[field] = free[0]
                    fam = color_family(free[0])
            used[field].add(fam)
        hair = " ".join(x for x in (c.get("hair_color"), c.get("hair_style")) if x)
        top = " ".join(x for x in (c.get("top_color"), c.get("top_en")) if x)
        bottom = " ".join(x for x in (c.get("bottom_color"), c.get("bottom_en")) if x)
        c["key_en"] = (f"{hair} hair, " if hair else "") + (f"{FACIAL_TEXT.get(c['facial_en'], c['facial_en'])}, " if c.get("facial_en") else "") \
                      + (f"wearing a {top}" if top else "") + \
                      (f" and {bottom}" if (top and bottom) else (f"wearing {bottom}" if bottom else ""))
        c["key_en"] = c["key_en"].strip(" ,")
        if body_trait(c):
            c["key_en"] = (c["key_en"] + ", " + body_trait(c)).strip(" ,")
    return chars


_ACCESSORIES_M = ("a flat cap", "a bow tie", "a long scarf", "a brimmed hat", "a leather belt with a buckle")   # no walking cane: a made-up cane confuses (a boy with a cane like the old man)
_ACCESSORIES_F = ("a headscarf", "a shawl over the shoulders", "a hair ribbon", "a white apron", "a bonnet",
                  "an embroidered collar")


_DARK_RX = r"(?:Moor|Moorish|[Bb]lack (?:man|woman|slave|general)|African)"
_DARK_LOOK = "Black African with very dark brown skin, shaded with dense dark pencil hatching, clearly darker than everyone else"


def apply_skin(chars, source_text=""):
    """A character that the source calls a Moor / a Black person is never drawn white (Othello, Dec 22, 2026)."""
    for c in chars:
        first = re.escape(str(c.get("name") or "").split()[0]) if str(c.get("name") or "").strip() else ""
        if not first or c.get("nonhuman"):
            continue
        rx = (rf"{_DARK_RX}(?: general| captain| prince)?,? {first}\b|\b{first}\b,? (?:(?:is|was) )?(?:a |an |the )?{_DARK_RX}")
        if re.search(rx, str(source_text)):
            for k in ("look_en", "tag_en", "key_en"):
                if "very dark brown skin" not in str(c.get(k) or "") and (c.get(k) or k == "look_en"):
                    c[k] = f"{_DARK_LOOK}; {c.get(k) or ''}"
    return chars


_JEWEL_WORDS = {r"necklace|pendant|locket|amulet": r"necklace|pendant|locket|amulet|گردنبند|گردن‌بند|طلسم",
                r"pocket[- ]watch(?: chain)?|watch chain": r"\bwatch\b|ساعت جیبی|ساعت مچی"}


def strip_jewelry_text(t, source_text=""):
    """No necklace and no watch chain unless the story speaks of one (user rule, Dec 22, 2026)."""
    t = str(t or "")
    for item, said in _JEWEL_WORDS.items():
        if re.search(said, str(source_text), re.I):
            continue
        t = re.sub(rf"(?:,\s*)?(?:\b(?:and|with|wearing)\s+)*(?:\b(?:a|an|the|his|her)\s+)?(?:[\w-]+\s+){{0,2}}?(?:{item})(?:\s+with\s+(?:a|an)\s+(?:[\w-]+\s+)?pendant)?", "", t, flags=re.I)
    return t.strip(" ,")


def strip_jewelry(chars, source_text=""):
    for c in chars:
        for k in ("look_en", "tag_en", "key_en", "signature_en"):
            if c.get(k):
                c[k] = strip_jewelry_text(c[k], source_text)
    return chars


_GRIM_RX = re.compile(r"\b(?:kill|murder|stab|strangl|smother|chok|slain|slay|dies\b|dying|death|dead\b|sword|dagger|hanged|noose|rage\b|furious|"
                      r"accus|betray|jealous|hatred|threaten|fight|attack|struggl|grief|weep)", re.I)


def grim_guard(sc, beat_text):
    """Nobody smiles while killing, fighting or grieving (Dec 22, 2026)."""
    keys = ("visual_en", "event_en", "emotion_en")
    if not _GRIM_RX.search(" ".join(str(sc.get(k) or "") for k in keys)):      # only the planned picture decides: the sentence may speak of an earlier death
        return sc
    for k in keys:
        if sc.get(k):
            sc[k] = re.sub(r"\b(?:smil(?:e|es|ed|ing|ingly)|grin(?:s|ned|ning)?|smirk\w*|laugh\w*)\b", "glaring", str(sc[k]), flags=re.I)
    sc["emotion_en"] = (str(sc.get("emotion_en") or "") + ", grim hard face, mouth closed, brows drawn down, angry or anguished eyes").strip(" ,")
    return sc


def closing_words(scenes, part=None):
    return sum(len(str(x.get("narration_fa") or "").split()) for x in scenes if x.get("part") in ((part,) if part else ("analysis", "wrap")))


def trim_closing(script, share=0.10):
    """The talk about the book after the story is at most one tenth of the video (user rule, Dec 22, 2026). Whole sentences only;
    every paragraph keeps at least one."""
    scenes = script["scenes"]
    story = sum(len(x["narration_fa"].split()) for x in scenes) - closing_words(scenes)
    budget = int(story * share / (1 - share))
    for part in ("analysis", "wrap"):
        while closing_words(scenes) > budget:
            cand = [x for x in scenes if x.get("part") == part and len(split_sentences(x["narration_fa"])) > 1]
            if not cand:
                break
            x = max(cand, key=lambda y: len(y["narration_fa"].split()))
            x["narration_fa"] = x["spoken_fa"] = " ".join(split_sentences(x["narration_fa"])[:-1])
    return script


def split_open(text):
    """(first question, title line) of the opening paragraph. Today's order: intro sentence + question + title and author.
    A script saved in the old order (title line first) is read correctly too."""
    t = str(text or "")
    if HOOK_INTRO not in t:
        return "", t.strip()
    before, _, after = t.partition(HOOK_INTRO)
    i = max(after.rfind("؟"), after.rfind("?"))
    q = after[:i + 1].strip() if i >= 0 else after.strip()
    rest = after[i + 1:].strip() if i >= 0 else ""
    return q, " ".join(x for x in (before.strip(), rest) if x)


def title_missing(open_text, book):
    fa = str(book.get("title_fa") or "").strip()
    return bool(re.search(r"[\u0600-\u06FF]", fa)) and fa not in split_open(open_text)[1]


def make_open(question, title_line):
    """The very first words of the video are the question; the name of the book and the author come after it."""
    return " ".join(x for x in (HOOK_INTRO, question.strip(), title_line.strip()) if x)


def hook_question(text):
    q = split_open(text)[0]
    return q, len(split_sentences(q)) if q else 0


def ensure_hook(script, book):
    """The first question has at least two sentences (user rule, Dec 22, 2026)."""
    op = next((x for x in script["scenes"] if x.get("part") == "open"), None)
    if op is None:
        return script
    q, title_line = split_open(op["narration_fa"])
    if q:                                           # a saved script in the old order: the question moves to the start
        op["narration_fa"] = op["spoken_fa"] = make_open(q, title_line)
    n = len(split_sentences(q)) if q else 0
    if not q or n >= 2:
        return script
    try:
        d = gemini_json(f"""Rewrite this Persian curiosity question about the novel "{book['title_en']}" as 2 or 3 short natural Persian sentences
(20 to 40 words): first one or two sentences that set up the dilemma, then the question ending with «؟». No plot event, no name, no English letters.
QUESTION: {q}
Return JSON {{"hook": "..."}}""", minutes=3, models=WRITE_MODELS)
        new = " ".join(str((d or {}).get("hook") or "").split())
        if len(split_sentences(new)) >= 2 and new.endswith(("؟", "?")) and not re.search(r"[A-Za-z0-9]", new):
            op["narration_fa"] = op["spoken_fa"] = make_open(new, title_line)
            script["hook"] = new
    except GeminiQuotaExhausted:
        raise
    except Exception as e:  # noqa: BLE001
        print(f"First question not lengthened: {str(e)[:80]}", flush=True)
    return script


def accept_edit(old, new, known=()):
    """A proofread paragraph is used only when nothing is lost: same length, no digits, no new English name, fixed intro kept."""
    lat = lambda t: set(re.findall(r"[A-Za-z]+", t))
    return bool(new) and 0.85 <= len(new.split()) / max(len(old.split()), 1) <= 1.15 and lat(new) <= (lat(old) | set(known)) \
        and not re.search(r"[0-9۰-۹]", new) and (HOOK_INTRO in new) == (HOOK_INTRO in old)


STRONG_MODELS = list(dict.fromkeys([GEMINI_MODEL, "gemini-3.6-flash", "gemini-flash-latest"]))


def tidy_text(text):
    """Writing errors that code can fix for sure: a word glued to an English name, a vowel mark hanging on an English name."""
    t = str(text or "")
    t = re.sub(r"([\u0621-\u064A\u067E-\u06CC\u06C0\u0654])(?=[A-Z])", r"\1 ", t)
    t = re.sub(r"([A-Za-z])(?=[\u0621-\u064A\u067E-\u06CC])", r"\1 ", t)
    return re.sub(r"([A-Za-z])[\u064B-\u0652\u0654]+", r"\1", t)


def text_key(scenes):
    return hashlib.sha1("|".join(str(x.get("narration_fa") or "") for x in scenes).encode("utf-8")).hexdigest()


def final_polish(script, book):
    """Right before the voice: ONE strong-model edit of the whole finished text. No strong model -> TextNotReady (the video waits)."""
    scenes = script["scenes"]
    for x in scenes:
        x["narration_fa"] = x["spoken_fa"] = tidy_text(x.get("narration_fa"))
    if script.get("manual") or script.get("polished") == text_key(scenes):
        return script                               # a hand-written text is read exactly as it was written
    rows = [{"i": i, "fa": x["narration_fa"]} for i, x in enumerate(scenes)]
    known = set(re.findall(r"[A-Za-z]+", " ".join(r["fa"] for r in rows)))
    prompt = f"""You are the chief Persian (Iranian) editor of a narrated video about "{book['title_en']}". This text is read aloud by one
narrator and shown as subtitles. Rewrite each paragraph into flawless, natural, fluent spoken-literary Persian:
correct spelling, half-spaces and punctuation; no translated-sounding or childish sentences; no sentence that says again what the
sentence before it said; do not chain sentences with «چون», «برای همین», «تا ... و» again and again; short clear sentences with commas and
full stops where a narrator breathes. A person has ONE name, always written the same way, in English letters (never also in Persian
letters, never half Persian half English); leave a space between a Persian word and an English name.
Keep every fact and the order; do not add information; keep each paragraph about the same length. No digits.
Keep «{HOOK_INTRO}» and the question after it at the very start of their paragraph.
TEXT: {json.dumps(rows, ensure_ascii=False)}
Return JSON {{"scenes": [{{"i": 0, "fa": "..."}}]}}"""
    try:
        d = gemini_json(prompt, minutes=10, models=STRONG_MODELS)
        got = {int(r["i"]): tidy_text(" ".join(str(r.get("fa") or "").split())) for r in d["scenes"]}
        if len([i for i in got if 0 <= i < len(rows)]) < 0.8 * len(rows):
            raise ValueError("the edit is incomplete")
    except Exception as e:  # noqa: BLE001
        raise TextNotReady(str(e)[:150]) from e
    n = 0
    for i, row in enumerate(rows):
        new = got.get(i, "")
        if new and new != row["fa"] and accept_edit(row["fa"], new, known):
            scenes[i]["narration_fa"] = scenes[i]["spoken_fa"] = new
            n += 1
    script["polished"] = text_key(scenes)
    print(f"Final Persian edit (strong model): {n} of {len(rows)} paragraphs rewritten.", flush=True)
    return script


def persian_edit(script, book):
    """ONE proofreading call for the finished text: correct natural Persian, places in Persian, English names in the right place."""
    if script.get("proofread"):
        return script
    rows = [{"i": i, "fa": x["narration_fa"]} for i, x in enumerate(script["scenes"])]
    prompt = f"""You are a strict Persian (Iranian) copy editor. Proofread the narration of a video about "{book['title_en']}".
Fix ONLY the language: grammar, natural Persian word order (verb at the end), missing «را» or prepositions, broken or translated-sounding
sentences, repeated connector phrases («در نتیجه», «برای همین», «پس از آن» must not open sentence after sentence), punctuation.
Countries and cities are written in their usual Persian form (ونیز, قبرس, لندن). Names of PEOPLE stay in English letters and stand where a
Persian name would stand in the sentence, with any title before them («سردار Othello»); never glue a suffix to them; a sentence does not
begin with an English name when it can begin with a Persian word.
Keep every fact, the order and the number of sentences; do not add or remove information. Keep «{HOOK_INTRO}» unchanged.
TEXT: {json.dumps(rows, ensure_ascii=False)}
Return JSON {{"scenes": [{{"i": 0, "fa": "..."}}]}}"""
    try:
        d = gemini_json(prompt, minutes=8, models=WRITE_MODELS)
        n = 0
        for r in (d.get("scenes") or []) if isinstance(d, dict) else []:
            i, new = int(r.get("i", -1)), " ".join(str(r.get("fa") or "").split())
            if 0 <= i < len(rows) and new != rows[i]["fa"] and accept_edit(rows[i]["fa"], new):
                script["scenes"][i]["narration_fa"] = script["scenes"][i]["spoken_fa"] = new
                n += 1
        script["proofread"] = True
        print(f"Persian proofreading: {n} of {len(rows)} paragraphs improved.", flush=True)
    except GeminiQuotaExhausted:
        raise
    except Exception as e:  # noqa: BLE001
        print(f"Persian proofreading skipped: {str(e)[:100]}", flush=True)
    return script


def rebeat(scenes):
    """After a text edit: the subtitle/picture parts are cut again from the new text into the SAME number of parts, so the
    pictures that already exist still fit."""
    for s in scenes:
        beats = s.get("beats")
        if not beats or s.get("cast_names") or " ".join(" ".join(beats).split()) == " ".join(s["narration_fa"].split()):
            continue
        w, n = s["narration_fa"].split(), len(beats)
        total, cuts = sum(map(len, beats)) or 1, [0]
        acc = 0
        ends = [k + 1 for k, x in enumerate(w) if x[-1:] in ".!؟؛،:"]
        for k in range(n - 1):
            acc += len(beats[k])
            aim = round(len(w) * acc / total)
            near = [e for e in ends if abs(e - aim) <= 5 and cuts[-1] < e < len(w)]
            cut = min(near, key=lambda e: abs(e - aim)) if near else aim
            cuts.append(max(cuts[-1] + 1, min(cut, len(w) - (n - 1 - k))))
        cuts.append(len(w))
        s["beats"] = [" ".join(w[cuts[k]:cuts[k + 1]]) or w[-1] for k in range(n)]
    return scenes


def add_signatures(chars):
    """Every person gets ONE different accessory (hat, glasses, shawl...) that is pasted into all of his or her pictures,
    so even small figures differ at first sight. Not for children; not when the sheet already has the same kind of item."""
    for k, c in enumerate(chars):
        try:
            age = int(re.findall(r"\d+", str(c.get("age") or ""))[0])
        except (IndexError, ValueError):
            age = 30
        if age < 12 or c.get("signature_en") or c.get("nonhuman"):
            continue
        text = (str(c.get("look_en") or "") + " " + str(c.get("tag_en") or "")).lower()
        female = bool(re.search(r"\b(woman|girl|female|lady|mother|daughter|wife|she)\b", text))
        pool = _ACCESSORIES_F if female else _ACCESSORIES_M
        for off in range(len(pool)):
            acc = pool[(k + off + _VARIETY["offset"]) % len(pool)]
            key = acc.split()[-1]
            if k == 0 and re.search(r"\b(cap|hat|bonnet|headscarf)\b", acc):
                continue                          # the main character never gets a hat by default
            if key not in text:
                c["signature_en"] = acc
                c["key_en"] = (str(c.get("key_en") or "") + f", with {acc}").strip(" ,")
                break
    return chars


_CANE_RX = re.compile(r"(?:,\s*|\s+)?(?:and\s+|with\s+|holding\s+|leaning on\s+|carrying\s+)?(?:an?\s+|his\s+|her\s+)?(?:[\w-]+\s+)?"
                      r"(?:walking cane|walking stick|cane)\b", re.I)


def drop_unsupported_cane(chars, source_text=""):
    """A walking cane is drawn ONLY when the source itself speaks of one (a cane that nobody wrote made the young helper look
    like the old man). Free check in code."""
    if re.search(r"\b(?:cane|walking stick|crutch)\b", str(source_text or ""), re.I):
        return chars
    for c in chars:
        for k_ in ("look_en", "tag_en", "key_en", "signature_en"):
            v = str(c.get(k_) or "")
            if v and _CANE_RX.search(v):
                c[k_] = " ".join(_CANE_RX.sub("", v).split()).strip(" ,")
    return chars


_ONE_LEG_CHAR_RX = re.compile(r"one[- ]legged|one leg\b|peg[- ]leg|wooden leg|missing (?:a |his |one )?leg|lost (?:a |his |one )?leg|amputee", re.I)
ONE_LEG_EN = "a man with exactly ONE leg: the other trouser leg is empty and pinned up, leaning on a wooden crutch"
_HUNCH_RX = re.compile(r"hunch|hump|crooked back|bent back|stooped", re.I)
HUNCH_EN = "a grown ADULT man (not a boy) with a big visible hunchback hump on his back and a stooped body"


def body_trait(c):
    """A visible body trait of the source (a hunchback) is pasted into every picture of the character: the picture model
    otherwise draws a normal, graceful and even child-like person."""
    t = " ".join(str(c.get(k) or "") for k in ("look_en", "tag_en", "signature_en"))
    if c.get("nonhuman"):
        return ""
    if _ONE_LEG_CHAR_RX.search(t):
        return ONE_LEG_EN if not re.search(r"peg|wooden leg", t, re.I) else "a man with one real leg and one thin wooden peg leg"
    return HUNCH_EN if _HUNCH_RX.search(t) else ""


_FEM_RX = re.compile(r"\b(?:woman|women|girl|female|lady|mother|wife|queen|grandmother|maid|nun|princess|she|her)\b", re.I)
_MAL_RX = re.compile(r"\b(?:man|men|boy|male|gentleman|father|husband|king|grandfather|monk|prince|he|his|him)\b", re.I)
_OLDW_RX = re.compile(r"\b(?:old|elderly|aged|aging|ageing|gray[- ]haired|grey[- ]haired|white[- ]haired|wrinkled|senior)\b", re.I)


def identity_word(c):
    """«elderly woman», «young man», «boy»...: the gender and the age group of a human character from his or her sheet (\"\" = unknown).
    One fixed word pair in EVERY prompt: an old man can never turn into an old woman and a young man can never turn into a child."""
    if not isinstance(c, dict) or c.get("nonhuman"):
        return ""
    txt = " ".join(str(c.get(k) or "") for k in ("look_en", "tag_en", "key_en"))
    fem, mal = len(_FEM_RX.findall(txt)), len(_MAL_RX.findall(txt))
    m0, f0 = _MAL_RX.search(txt), _FEM_RX.search(txt)
    if not (fem or mal):
        return ""
    female = (fem > mal) or (fem == mal and f0 and m0 and f0.start() < m0.start())
    try:
        age = int(re.findall(r"\d+", str(c.get("age") or ""))[0])
    except (IndexError, ValueError):
        age = 0
    if 0 < age < 13:
        return "little girl" if female else "little boy"
    if 13 <= age < 18:
        return "teenage girl" if female else "teenage boy"
    base = "woman" if female else "man"
    if age >= 60 or (not age and _OLDW_RX.search(txt)):
        return "elderly " + base
    if 18 <= age <= 32:
        return "young " + base
    return base


def lock_identity(chars):
    """Free fix in code, run once after the cast is designed: the look sheet and the face tag of every human start with the fixed
    gender + age words (see identity_word), so that a picture can never turn an old man into an old woman or a young man into a child.
    A monster or any other creature wears NO human clothes (user error, Dec 6, 2026)."""
    for c in chars or []:
        if not isinstance(c, dict):
            continue
        if c.get("nonhuman"):
            sp_ = " ".join(str(c.get(k) or "") for k in ("species_en", "look_en"))
            if re.search(r"monster|dragon|beast|dinosaur|demon|creature|giant|ogre|troll|alien|werewolf|vampire|serpent", sp_, re.I):
                for k_ in ("look_en", "tag_en", "key_en"):
                    if c.get(k_):
                        c[k_] = _strip_creature_clothes(str(c[k_]))
                if "no clothes" not in str(c.get("look_en") or "").lower():
                    c["look_en"] = (str(c.get("look_en") or "").rstrip(" .") + ". Bare creature: its own skin, fur or scales, no clothes, no shoes, no hat.").strip()
            continue
        w = identity_word(c)
        if not w:
            continue
        gw = "woman" if "woman" in w or "girl" in w else "man"
        for k_ in ("tag_en", "look_en"):
            v_ = " ".join(str(c.get(k_) or "").split())
            if not v_:
                continue
            head = " ".join(v_.split()[:14]).lower()
            has_g = re.search(r"\b(?:woman|women|girl|female|lady|mother|wife|queen|grandmother|nun|princess)\b" if gw == "woman" else
                              r"\b(?:man|men|boy|male|gentleman|father|husband|king|grandfather|monk|prince)\b", head)
            if not has_g:
                c[k_] = f"{w}, {v_}"
    return chars


def char_tag(c):
    """A SHORT face tag (the image model reads only the first ~250 tokens, so long sheets get cut)."""
    t = " ".join(str(c.get("tag_en") or "").split())
    t = t or " ".join(str(c.get("look_en") or "").split()[:26])
    _w = identity_word(c)
    if _w and _w.split()[-1] not in t.lower() and not re.search(r"\b(?:woman|girl|lady|mother|wife|queen|man|boy|father|husband|king)\b", t.lower()):
        t = f"{_w}, {t}"
    tr = body_trait(c)
    return (t + ", " + tr) if (tr and "hump" not in t.lower()) else t


PLACES_SPEC = """- "locations": the 4 to 10 places where the story really happens (one for EVERY different kind of place in which an
  important event takes place: the jungle, a fence, a laboratory, a road in the storm...), most important first, each {{"id": "short_snake_case",
  "name_en": "...", "detail_en": "90 to 120 English words: the concrete look of this place in that era, in this order:
  kind of building or landscape and its size; walls, floor, ceiling or ground and their materials, colors and state (new,
  worn, cracked, wet, dusty); windows, doors, stairs, lamps or other light sources; furniture, machines, tools and
  other objects with their colors; plants, water, sky and weather; typical light and its color; what is seen far away; small
  signs of life or age (stains, scratches, marks, mist, smoke, reflections); and the 3 or 4 objects or features of this
  place that the EVENTS of the story need (the bed of a death, the door of a flight, the table of a quarrel, the bench of a
  trial...).
  Geographically and historically correct for THIS story; take it from the SOURCE TEXT, and where the source is silent
  choose what surely fits the place and the era (never modern things in an old story)."}}"""


def clean_locations(raw):
    out = []
    for x in raw or []:
        if isinstance(x, dict) and str(x.get("id") or "").strip() and str(x.get("detail_en") or "").strip():
            out.append({"id": re.sub(r"[^a-z0-9_]+", "_", str(x["id"]).strip().lower()).strip("_") or f"place_{len(out)}",
                        "name_en": " ".join(str(x.get("name_en") or x["id"]).split()),
                        "detail_en": " ".join(str(x["detail_en"]).split())})
    return out[:7]


NIGHTWEAR = re.compile(r"\b(pajamas?|pyjamas?|nightgowns?|nightdress(?:es)?|nightshirts?|nightwear|sleepwear|night clothes|"
                       r"nightclothes|nightcaps?|bath ?robes?|dressing gowns?|negligees?)\b", re.I)
DAY_CLOTHES_RULE = "real daytime clothes that show his or her job and the era"
BED_WORDS = re.compile(r"\b(bed|beds|bedroom|sleep|sleeps|sleeping|asleep|slept|wake|wakes|woke|waking|dream|dreams|nightgown|"
                       r"pajamas?|pyjamas?|nightwear|sleepwear|bathroom|bath|hospital|sickbed|deathbed|cot)\b", re.I)


MODERN_ERA = re.compile(r"future|space|modern|science|robot|galaxy|planet|\b(19[3-9]\d|20\d\d)\b|twentieth|21st|20th", re.I)


def fix_nightwear(chars, source_text="", era=""):
    """Free check in code: a character whose look sheet says pajamas / nightgown / bathrobe gets real day clothes instead
    (the reference portrait and every picture copy the look sheet, so one such word dresses the hero in pajamas for the
    whole video). Not changed when the SOURCE itself says that the person lives in such clothes."""
    if NIGHTWEAR.search(str(source_text or "")):
        return chars
    for c in chars:
        if not isinstance(c, dict):
            continue
        text = " ".join(str(c.get(k) or "") for k in ("look_en", "tag_en", "top_en", "bottom_en"))
        if not NIGHTWEAR.search(text):
            continue
        female = bool(re.search(r"\b(woman|girl|female|lady|mother|daughter|wife|she)\b", text.lower()))
        modern = bool(MODERN_ERA.search(str(era or "")))
        if NIGHTWEAR.search(str(c.get("top_en") or "")):
            c["top_en"] = "work jacket over a shirt" if (modern or not female) else "blouse with a fitted jacket"
        if NIGHTWEAR.search(str(c.get("bottom_en") or "")):
            c["bottom_en"] = "trousers" if (modern or not female) else "long skirt"
        for k in ("look_en", "tag_en"):
            v = str(c.get(k) or "")
            if NIGHTWEAR.search(v):
                c[k] = " ".join(NIGHTWEAR.sub("daytime clothes", v).split())
        print(f"Cast: {c.get('name')} was dressed in night clothes: changed to day clothes.", flush=True)
    return chars


def design_places(book, src, era):
    """Only for an OLD saved script that has no places yet (one cheap Gemini call)."""
    prompt = f"""You are a film production designer. Design the places of the novel "{book['title_en']}" by {book['author_en']}
(era and place: {era}) for a picture video.

SOURCE TEXT:
{src['text']}

Return JSON with exactly this key:
{PLACES_SPEC}"""
    try:
        return clean_locations(gemini_json(prompt, minutes=5, models=CHEAP_MODELS).get("locations"))
    except (GeminiBlocked, GeminiQuotaExhausted):
        raise
    except Exception as e:  # noqa: BLE001
        print("Place design skipped:", e, flush=True)
        return []


_EYE_WORDS = re.compile(r"(?:\b(?:black|dark|brown|blue|green|hazel|gray|grey|amber|violet|light|pale|deep|bright|honey)[ -]?){1,3}eyes?\b",
                        re.I)
_HEADWEAR = re.compile(r"(?:,\s*|\s+)(?:and\s+|with\s+)?(?:an?\s+)?(?:[\w-]+\s+){0,2}(?:hat|cap|bonnet|beret|fedora|bowler|headscarf)\b", re.I)
_HEAD_JOBS = re.compile(r"soldier|sailor|\bnun\b|judge|officer|guard|priest|knight|captain|police|general|pilot|king|queen|"
                        r"emperor|chef|cook|nurse|admiral|cowboy|monk|bishop", re.I)
_TOP_ROTATION = ("deep red", "navy blue", "mustard yellow", "purple", "teal", "burnt orange", "olive green", "burgundy",
                 "sky blue", "forest green")
_DEFAULT_EYES = ("brown", "blue", "green", "hazel", "gray", "amber")


_HUMAN_SPECIES = re.compile(r"^(human|person|people|man|woman|boy|girl|child|lady|gentleman|a human|a man|a woman|a boy|a girl)\b", re.I)


def vary_free_traits(chars, natural_hair, natural_eyes):
    """Free check in code. What the SOURCE does not say about a character (hair color, eye color, color of the outfit) is
    decided by the program, round robin over the videos (the number of videos already posted), inside what is natural for
    the people of that place and time. So the main characters of two videos never share hair, eyes and coat color, and
    nobody gets black eyes only because the image model does that when nothing is written."""
    off = _VARIETY["offset"]
    hair_list = [str(x).strip().lower() for x in (natural_hair or []) if str(x).strip()]
    eye_list = [str(x).strip().lower() for x in (natural_eyes or []) if str(x).strip()] or list(_DEFAULT_EYES)
    used_eyes = set()
    for k, c in enumerate(chars):
        if c.get("nonhuman"):
            continue
        if c.get("hair_in_source") is not True and hair_list and c.get("hair_color"):
            pick = hair_list[(k + off) % len(hair_list)]
            if color_family(pick) and color_family(pick) != color_family(c["hair_color"]):
                print(f"Cast: {c.get('name')} hair '{c['hair_color']}' is not in the source: set to '{pick}' (variety).", flush=True)
                _swap_color(c, c["hair_color"], pick, "hair")
                c["hair_color"] = pick
        eye = str(c.get("eye_color") or "").strip().lower() if c.get("eyes_in_source") is True else ""
        if not eye:
            eye = eye_list[(k * 2 + off) % len(eye_list)]
            for step in range(len(eye_list)):
                if eye_list[(k * 2 + off + step) % len(eye_list)] not in used_eyes:
                    eye = eye_list[(k * 2 + off + step) % len(eye_list)]
                    break
        used_eyes.add(eye)
        c["eye_color"] = eye
        for key in ("look_en", "tag_en"):
            t = _EYE_WORDS.sub("", str(c.get(key) or ""))
            if k == 0 and not _HEAD_JOBS.search(t):          # the main character wears no default hat or cap
                t = _HEADWEAR.sub("", t)
            t = re.sub(r"[,;]\s*(?=[,;.])", "", t)
            t = re.sub(r"\s+([,;.])", r"\1", t)
            c[key] = " ".join(t.split())
        c["look_en"] = c["look_en"].rstrip(". ") + f". Eyes: {eye} eyes; eyebrows the color of the hair."
        if (c.get("outfit_color_in_source") is not True and c.get("top_color")
                and not _HEAD_JOBS.search(str(c.get("look_en") or "") + " " + str(c.get("tag_en") or ""))):
            options = [x for x in _TOP_ROTATION[(k * 3 + off) % len(_TOP_ROTATION):] + _TOP_ROTATION[:(k * 3 + off) % len(_TOP_ROTATION)]
                       if not (k == 0 and color_family(x) == "green")]
            pick = options[0]
            if color_family(pick) != color_family(c["top_color"]) or k == 0:
                print(f"Cast: {c.get('name')} outfit color '{c['top_color']}' is not in the source: set to '{pick}' (variety).",
                      flush=True)
                _swap_color(c, c["top_color"], pick, "shirt")
                c["top_color"] = pick
    return chars


def apply_age_gaps(chars, relations):
    """A pair whose age difference matters in the story (a wife much older than her husband...) really gets that difference in
    code: the older one is aged up and described with the signs of that age, so the two never look the same age."""
    byname = {str(c.get("name") or "").strip().lower(): c for c in chars if isinstance(c, dict)}
    for r in relations or []:
        if not isinstance(r, dict):
            continue
        old = byname.get(str(r.get("older") or "").strip().lower())
        young = byname.get(str(r.get("younger") or "").strip().lower())
        try:
            gap = int(float(str(r.get("gap_years")).strip()))
        except (TypeError, ValueError):
            continue
        if not old or not young or old is young or gap < 10 or old.get("nonhuman") or young.get("nonhuman"):
            continue
        try:
            ya, yb = int(float(str(old.get("age") or 0))), int(float(str(young.get("age") or 0)))
        except (TypeError, ValueError):
            continue
        if ya and yb and ya - yb >= gap:
            continue                                   # the sheets already show the gap
        base = yb or max(ya - gap, 18)
        new_age = min(max(base + gap, ya), 90)
        if new_age >= 65:
            sign, hair = "an old person with white hair, deep wrinkles and a slightly stooped back", "white"
        elif new_age >= 50:
            sign, hair = "a clearly older person with gray hair, wrinkles around the eyes and mouth and a mature body", "gray"
        else:
            sign, hair = "a mature person with a few gray streaks in the hair and fine lines around the eyes", old.get("hair_color") or ""
        old["age"] = new_age
        old["look_en"] = f"Aged about {new_age} years, {sign}; " + str(old.get("look_en") or "")
        old["tag_en"] = f"aged about {new_age}, {sign}; " + str(old.get("tag_en") or "")
        if hair:
            old["hair_color"] = hair
        old["age_fixed"] = True
        print(f"Age gap: {old['name']} (about {new_age}) is {gap} years older than {young['name']} (about {yb or '?'}).", flush=True)
    return chars



_GLASSES_RX = re.compile(r"\b(?:glasses|spectacles|spectacled|bespectacled|eyeglasses|specs)\b", re.I)
_GLASSES_STRIP = re.compile(r"(?:,\s*|\s+)?(?:and\s+|with\s+|wearing\s+)?(?:an?\s+|his\s+|her\s+)?(?:[\w-]+\s+){0,3}?(?:eye)?(?:glasses|spectacles)\b", re.I)
_GLASSES_NOT_WORN = re.compile(r"\b(?:take|takes|took|taken|steal|steals|stole|use|uses|used|borrow|borrows|borrowed|snatch\w*|focus\w*|lens\w*|fire|smash\w*|break|breaks|broke)\b", re.I)
GLASSES_EN = "simple round thin-framed eyeglasses with two clear equal round lenses, clearly visible on the face"


def _glasses_in_sentence(src_, first):
    """True when ONE sentence of the source says that THIS person wears glasses (not that somebody takes or uses them)."""
    for sent in re.split(r"(?<=[.!?])\s+", src_):
        if (re.search(rf"(?<![A-Za-z]){re.escape(first)}(?![A-Za-z])", sent) and _GLASSES_RX.search(sent)
                and not _GLASSES_NOT_WORN.search(sent)):
            return True
    return False


def apply_glasses(chars, source_text=""):
    """A character who wears glasses in the SOURCE (the bespectacled boy) is drawn WITH glasses in every picture, and
    nobody else gets glasses. The flag \"glasses\" comes from the cast design; a script that has no flag yet is decided by
    the source sentences. Free check in code. It can run again on the same characters."""
    src_ = str(source_text or "")
    has_any = bool(_GLASSES_RX.search(src_))
    for c in chars or []:
        if not isinstance(c, dict) or c.get("nonhuman"):
            continue
        first = (re.findall(r"[A-Za-z][A-Za-z'’\-]+", str(c.get("name") or "")) or [""])[0]
        if "glasses" in c:
            want = bool(c.get("glasses")) and has_any
        else:
            want = bool(has_any and first and _glasses_in_sentence(src_, first))
        c["glasses"] = want
        keys = ("look_en", "tag_en", "key_en", "signature_en")
        if not want:
            for k in keys:
                v = str(c.get(k) or "")
                if v and _GLASSES_RX.search(v):
                    c[k] = " ".join(_GLASSES_STRIP.sub("", v).split()).strip(" ,")
            continue
        if not _GLASSES_RX.search(str(c.get("look_en") or "")):
            c["look_en"] = str(c.get("look_en") or "").rstrip(". ") + f". Wears {GLASSES_EN}."
        if not _GLASSES_RX.search(str(c.get("tag_en") or "")):
            c["tag_en"] = (str(c.get("tag_en") or "").rstrip(" ,.") + ", wearing round thin-framed glasses").strip(" ,")
        if not _GLASSES_RX.search(str(c.get("key_en") or "")):
            c["key_en"] = (str(c.get("key_en") or "").rstrip(" ,.") + ", wearing round thin-framed glasses").strip(" ,")
        print(f"Cast: {c.get('name')} wears glasses in the source: drawn with glasses in every picture.", flush=True)
    return chars


# Every person of one gender gets another KIND of hairstyle (the picture model otherwise gives everybody the same one).
_HAIR_CLASSES = (("bald", r"bald|shaved|buzz"), ("bun", r"\bbun\b|\bknot\b|chignon"), ("braid", r"braid|plait|pigtail"),
                 ("ponytail", r"ponytail|pony tail|tied[- ]back"), ("bob", r"\bbob\b|chin-length"), ("curly", r"curl|afro|ringlet"),
                 ("long", r"long|shoulder|waist|flowing"), ("short", r"short|crop|close-cut|neat|side-part|parted|slicked"))
_HAIR_POOL_M = {"short": "short neat side-parted", "curly": "thick curly", "ponytail": "wavy tied-back ponytail",
                "long": "long straight loose", "bald": "thin, receding, short"}
_HAIR_POOL_F = {"bun": "tied-up bun", "braid": "long-braided", "bob": "chin-length bob-cut",
                "long": "long loose wavy", "ponytail": "high-ponytail", "curly": "voluminous curly shoulder-length",
                "short": "short cropped"}


def _hair_class(style):
    t = str(style or "").lower()
    for k, pat in _HAIR_CLASSES:
        if re.search(pat, t):
            return k
    return ""


def enforce_distinct_hairstyles(chars):
    """Free check in code: two people of the same gender never share the same kind of hairstyle (long, short, curly, a bun,
    a braid, a ponytail, a bob, bald). The later one gets a free kind; the new style replaces the old one in the look sheet."""
    used = {True: set(), False: set()}
    for k, c in enumerate(chars):
        if c.get("nonhuman"):
            continue
        text = (str(c.get("look_en") or "") + " " + str(c.get("tag_en") or ""))
        female = bool(_FEMALE_TXT.search(text))
        try:
            age = int(re.findall(r"\d+", str(c.get("age") or ""))[0])
        except (IndexError, ValueError):
            age = 30
        old = str(c.get("hair_style") or "").strip()
        cls = _hair_class(old)
        if cls and cls in used[female]:
            pool = _HAIR_POOL_F if female else _HAIR_POOL_M
            free = [(kk, v) for kk, v in pool.items() if kk not in used[female] and not (kk == "bald" and age < 40)]
            if age < 14:
                free = [(kk, v) for kk, v in free if kk in ("short", "curly", "braid", "ponytail", "bob", "long")] or free
            if free:
                cls, new = free[k % len(free)]
                print(f"Cast: {c.get('name')} had the same kind of hairstyle as another character: now '{new}'.", flush=True)
                changed = False
                for key in ("look_en", "tag_en"):
                    v = str(c.get(key) or "")
                    if old and old.lower() in v.lower():
                        c[key] = re.sub(re.escape(old), new, v, count=1, flags=re.I)
                        changed = True
                if not changed:
                    c["look_en"] = str(c.get("look_en") or "").rstrip(". ") + f". Hair: {c.get('hair_color') or ''} hair, {new}."
                c["hair_style"] = new
        if cls:
            used[female].add(cls)
    return chars


_TITLE_WORDS = {"mr", "mrs", "ms", "miss", "dr", "sir", "lady", "lord", "old", "young", "the", "captain", "father", "mother", "uncle", "aunt",
                "king", "queen", "prince", "princess", "count", "countess", "madame", "monsieur", "master", "mister", "saint", "st"}
_KILL_VERBS = r"(?:kill|kills|killed|murder|murders|murdered|execute|executes|executed|hang|hangs|hanged|strangle|strangles|strangled|drown|drowns|drowned|slay|slays|slew)"
_DIE_VERBS = (r"(?:dies|died|die|is killed|was killed|gets killed|is murdered|was murdered|is hanged|was hanged|is executed|was executed|"
              r"drowns|drowned|is drowned|was drowned|commits suicide|kills himself|kills herself|takes his own life|takes her own life|perishes|perished)")
DEATH_FA = re.compile(r"(?:کشته\s*(?:شد|می\s*‌?شد|شدند)|کشتندش|کشتند|جان\s*باخت|جان\s*سپرد|از\s*دنیا\s*رفت|درگذشت|به\s*قتل\s*رسید|اعدام\s*شد|"
                      r"غرق\s*شد|دار\s*زده\s*شد|خودکشی\s*کرد|جانش\s*را\s*از\s*دست\s*داد|چشم\s*از\s*جهان\s*فرو\s*بست|را\s*کشت(?![\u0600-\u06FF])|"
                      r"او\s*را\s*کشت|زندگی\s*را\s*بدرود\s*گفت)")


def death_key(name):
    """The first real name of a person, lower case («Mr. Smith» -> «smith»; «Piggy» -> «piggy»)."""
    toks = re.findall(r"[A-Za-z][A-Za-z'’\-]+", str(name or ""))
    toks = [t for t in toks if t.lower().strip(".") not in _TITLE_WORDS] or toks
    return toks[0].lower() if toks else ""


def infer_deaths(events, chars):
    """Free check in code: an event whose \"dies\" list is empty although its sentence says that a character of the cast is killed or
    dies (\\"X is killed\\", \\"Y kills X\\", \\"X drowns\\") gets that character in its \"dies\" list. So the dead are also found when
    the spine forgot them. Returns how many events were completed."""
    names = [str(c.get("name")) for c in (chars or []) if isinstance(c, dict) and c.get("name") and not c.get("nonhuman")]
    done = 0
    for e in events:
        if e.get("dies"):
            continue
        t = str(e.get("what_en") or "")
        found = []
        for n in names:
            k = re.escape(death_key(n))
            if not k:
                continue
            nm = rf"(?<![A-Za-z]){k}(?![A-Za-z])"
            if (re.search(rf"{nm}\s+(?:[\w'’-]+\s+){{0,2}}?{_DIE_VERBS}\b", t, re.I)
                    or re.search(rf"\b{_KILL_VERBS}\s+(?!by\b|at\b)(?:the\s+|his\s+|her\s+|their\s+)?(?:[\w'’-]+\s+){{0,2}}?{nm}", t, re.I)
                    or re.search(rf"{nm}\s+(?:[\w'’-]+\s+){{0,2}}?(?:killed|murdered|hanged|executed|drowned)\s+by\b", t, re.I)):
                found.append(n)
        if found:
            e["dies"] = found[:3]
            done += 1
    return done


def drop_dead_from_pic(sc, is_dead):
    """A character who died in an earlier picture is in NO later picture: not among the people, not in the picture text, not in the count."""
    present = list(sc.get("characters_present") or [])
    gone = [n for n in present if is_dead(n)]
    if not gone:
        return sc
    sc["characters_present"] = [n for n in present if n not in gone]
    for nm in gone:
        k = re.escape(death_key(nm))
        if not k:
            continue
        rx = re.compile(rf"(?<![A-Za-z]){k}(?![A-Za-z])", re.I)
        for key in ("visual_en", "event_en", "visual_full_en", "gentle_en"):
            v = str(sc.get(key) or "")
            if v and rx.search(v):
                parts = [x for x in re.split(r"(?<=[.!?])\s+", v) if not rx.search(x)]
                sc[key] = " ".join(parts)
        sc["must_show"] = [x for x in (sc.get("must_show") or []) if not rx.search(str(x))]
        sc["others"] = [x for x in (sc.get("others") or []) if not rx.search(str(x))]
    sc["people_en"] = ""            # the count is made again from the people who are really drawn
    return sc


def design_cast(book, src):
    """Step B0: BEFORE the script is written, design the era and ONE fixed look sheet for every important character
    (ages that fit the family, very different faces and bodies, different clothes, true to the era)."""
    set_variety(book)
    prompt = f"""You are a film casting director and a costume designer. Design the characters of a picture video about
the novel "{book['title_en']}" by {book['author_en']}.

Who the characters are comes ONLY from the SOURCE TEXT. What the source does not say, you decide so that it fits the
era, the place and the story.

SOURCE TEXT:
{src['text']}

Return JSON with exactly these keys:
{PLACES_SPEC}
- "era_en": the time and place of the story in one short English phrase (for example "provincial Russia, 1860s").
- "natural_hair_colors": 3 to 5 plain color words (black, dark brown, brown, light brown, blond, copper red, gray) that are
  natural for the people of THIS place and time. "natural_eye_colors": 3 to 5 plain color words (brown, hazel, green, blue,
  gray, amber) that are natural for them.
- "costume_en": 20 to 35 English words: what ordinary people of THAT time, place and social classes really wore
  (garments, fabrics, hats, shoes): daytime and working clothes, never nightwear; for a future, space or invented world: what
  its people wear at work. Historically correct: nothing modern in an old story.
- "characters": the important characters, at most 8, most important first (include a parent or other person who drives a main event), each {{"name": "...", "look_en": "...", "tag_en": "...",
  "age": 30, "face_type": 3, "hair_color": "...", "hair_style": "...", "top_en": "...", "top_color": "...", "bottom_en": "...", "bottom_color": "...",
  "eye_color": "...", "hair_in_source": false, "eyes_in_source": false, "outfit_color_in_source": false,
  "species_en": "human", "species_note_en": "", "facial_hair": "clean-shaven", "facial_hair_in_source": false, "glasses": false}}.
  CREATURES: an important non-human being that appears in several events of the story (a dinosaur species, a monster, a
  dragon, a wolf pack, a ship, a machine) is cast as a character too (use the free places of the cast), with "species_en" and
  a look sheet, so that it looks the same in every picture and is drawn whenever the story speaks of it.
  SPECIES CHECK (do it BEFORE the look sheets): decide what every character REALLY is from the whole source, never from the
  name or the title read literally (a name can be a pun, a pen name or a double meaning). "species_en" is "human" for a
  person, otherwise exactly what the character is (for example "a flat geometric square", "a rabbit", "a robot", "a
  talking teapot"), and "species_note_en" is one sentence about a double meaning or a literal-translation trap, or "". A
  character that is NOT human is drawn as what it is, never as a person: its "look_en" (25 to 60 English words) describes its
  body (the shape and size, colors, markings, how many parts it has, eyes and mouth if it has them, how it moves and ONE
  distinctive feature), "tag_en" is a short version, and "face_type" 0, "age" 0 and every hair, top, bottom and eye field "".
  A race or species of ANIMALS (wise horses, talking dogs, apes...) is cast as that animal even when it thinks and speaks like a person:
  its "look_en" describes an ANIMAL body (four legs, hooves or paws, fur, mane, tail, an animal head), never a human body, human face or
  human clothes.
  The three booleans are true ONLY when the SOURCE TEXT itself states this person's hair color, eye color, or the color of
  his or her clothes (otherwise false: the program then varies them). Headwear (hat, cap, bonnet, headscarf) is written ONLY
  when the job, the weather or the custom of the era requires it (a soldier, a sailor, a nun, a judge); never as a default
  accessory.
  "name" is the name in English letters: ONLY the FIRST name (or the shortest known name; no middle name, patronymic,
  family name or title), written the same way in every text. "look_en" is ONE look sheet of 55 to 75 English words in
  this fixed order: gender and exact age in years; body build; skin tone; eyes (color and shape);
  eyebrows; mouth and lips; hair (color, length, style); facial hair; ONE distinctive feature (scar, mole,
  freckles; eyeglasses ONLY for a person whom the SOURCE TEXT itself describes with glasses or spectacles: then "glasses" is true and the look sheet says
  simple round thin-framed eyeglasses with two clear equal lenses; nobody else wears glasses); the DAY OUTFIT with colors (see the OUTFIT rule below). It is pasted into EVERY picture of this
  character and never changes, so describe the character in the MAIN period of the story. Only appearance: no mood,
  no action, no names of actors. "tag_en" is the SHORT version of the same look: 14 to 20 English words with only what
  makes this person recognizable at first sight (gender and age, hair color and style, ONE distinctive feature, build,
  main outfit color). It never contradicts "look_en".
  FACE: "face_type" is the NUMBER of the face from this list that fits the character's age and gender: {FACE_LIST_TXT}.
  Every character gets a DIFFERENT number. Do NOT write the face shape, cheeks, jaw or nose in "look_en" or "tag_en": the
  program adds the face from your number.
  The extra keys say the same thing in one word or two: "age" is a number of years; "hair_color" (one plain color word:
  black, blond, copper red, brown, gray or white), "hair_style" (for example "short curly", "long braided"), "top_en" (the
  upper garment, for example "linen shirt"), "top_color", "bottom_en" (trousers, skirt or long dress) and "bottom_color"
  (one plain color word each). They must agree with "look_en".

- "relations": a list (empty when there is none) of {{"older": "name", "younger": "name", "kind": "spouse", "gap_years": 25}} for EVERY
  pair of characters whose AGE DIFFERENCE matters in the story: a husband and wife or lovers where the source says that one is much
  older or younger than the other, a guardian and a ward, a teacher and a student. "older" and "younger" are names exactly as in
  "characters"; "gap_years" is the number of years between them (at least 10; the number from the source, otherwise your best fit).

Rules:
- AGE GAP (very important): when the source says (or the story needs) that a spouse or lover is MUCH older or younger than the
  other (for example a wife who is much older than her husband), the two ages differ by that gap and BOTH look sheets show it
  plainly: the older one with gray or white hair, wrinkles and an older body, the younger one with a young face and body. Two people
  who look the same age are never allowed in that case.
- AGES: use the ages of the source; otherwise decide them so they fit the story and the family tree. A parent is at least
  18 years older than his or her child, grandparents are older than parents, a teenager looks like a teenager and an old
  person looks old. The age must FIT THE ROLE: a person who marries, is engaged, is a bride or a groom, has a love story,
  has children or works at an adult job is drawn as a grown person of at least 18 years (when the source gives a younger
  age, choose 18 to 20 for the look sheet); a child is never a bride, a groom or a lover, and never wears a wedding dress.
  A child looks like a child and a grown person never looks like a child. A character that the source calls OLD (an old sailor, an
  old man, an old woman) is at least 60 years old with white or gray hair, deep wrinkles and an aged body, never young.
- FACES: every character has a clearly different face: a different face shape, hair color and style, eye color and
  distinctive feature. Skin tone fits the place and the people of the story. Nobody looks like a twin of somebody else
  unless the source says they are twins.
- BODIES: every character gets a DIFFERENT build (for example thin, heavy, muscular, short, very tall, frail,
  broad-shouldered, round). A build is never copied from the main character unless the source says so; at most ONE
  character is heavy unless the source says that more are.
- CLOTHES: every character wears a different outfit with different main colors, true to his or her job, class, age and
  the era, and historically correct for that time and place. STRICT: no two characters have the same "hair_color", the same
  "top_color" or the same "bottom_color" (only two old people may both have gray hair), and the garments ("top_en",
  "bottom_en") differ in cut too (one in a long coat, one in a waistcoat, one in a shawl and a long skirt...). Choose
  colors that are far apart (red / navy blue / green / yellow / purple / white / black), never two shades of one color.
  A mother and her daughter, or two brothers, also differ in hair style and in clothes colors.
- CLOTHES FIT THE JOB: the outfit shows the real job and class of the person (a merchant in a merchant's coat or
  waistcoat, a farmer in work clothes, a priest in a cassock, a nurse in a nurse's dress); uniforms and armor ONLY for
  soldiers, officers or guards. Say the job at the start of "look_en".
- SIGNATURE BODY TRAIT (very important): a visible body trait that the SOURCE gives a character (a hunchback or hump, a limp, one eye,
  ONE LEG or a wooden leg, one arm, a giant or very small body) is written FIRST in "look_en" and "tag_en" with the real adult age of the source (a hunchback man is a
  grown man with a big hump on the back and a stooped body, NEVER a boy and never straight and graceful). This trait overrides
  the attractive-cast rule below.
- ATTRACTIVE CAST (work hard on it): every main character is good-looking in the way of an animated feature film: a harmonious, appealing, symmetrical face
  with big bright expressive eyes, clear skin, stylish well-groomed hair, a confident posture, elegant detailed clothes of the era, and a fit or graceful figure that suits the age; write the build in "look_en"
  (slim, athletic, graceful, broad-shouldered...). Keep what the source says (old, ill, ugly, fat, scarred) only when the story
  needs it.
- FACIAL HAIR: every man of 16 or older has "facial_hair": exactly one of "clean-shaven", "a neat mustache", "a full beard",
  "a short stubble beard", "a goatee" or "long sideburns"; "facial_hair_in_source" is true only when the SOURCE states it. Women
  and children: "".
- OUTFIT = DAY CLOTHES (very important): "look_en", "top_en" and "bottom_en" describe what the person wears while ACTING in the
  main part of the story: real day clothes or work clothes of that era, place and job (in a story set in the future, in space
  or in an invented world: what the people there wear for their work, for example a crew uniform, a work jumpsuit, a lab
  coat, a protective suit, a long coat). NEVER nightwear: no pajamas, nightgown, nightshirt, bathrobe or dressing gown, and no
  plain loose pale cotton set that looks like pajamas, unless the source clearly says that this very person stays in bed or in
  night clothes for the whole story. A person who is in bed in one scene still has day clothes as the usual outfit. Give every
  outfit a clear cut (collar, belt, buttons, pockets, boots or shoes), a texture and a strong color, so that it can never be
  mistaken for sleepwear.
- SKIN AND ORIGIN: when the source calls a character a Moor, Black, African, Asian..., "look_en" and "tag_en" BEGIN with that skin tone and origin.
- NO necklace, pendant, locket or watch chain unless the source speaks of one.
- Never contradict the source (gender, age, hair, body, job, family relations).
""" + diversity_text() + "\n"
    try:
        d = gemini_json(prompt, minutes=8, models=WRITE_MODELS)
        locations = clean_locations(d.get("locations"))
        era = " ".join(str(d.get("era_en") or "").split())
        costume = " ".join(str(d.get("costume_en") or "").split())
        chars, picks = [], {}
        for c in d.get("characters") or []:
            if isinstance(c, dict) and str(c.get("name") or "").strip() and str(c.get("look_en") or "").strip():
                try:
                    picks[len(chars)] = int(str(c.get("face_type")).strip()) - 1
                except (TypeError, ValueError):
                    pass
                chars.append({"name": str(c["name"]).strip(), "look_en": " ".join(str(c["look_en"]).split()),
                              "tag_en": " ".join(str(c.get("tag_en") or "").split()),
                              **{k: (c.get(k) if k == "age" else " ".join(str(c.get(k) or "").split()))
                                 for k in ("age", "hair_color", "hair_style", "top_en", "top_color", "bottom_en",
                                           "bottom_color", "eye_color")},
                              "hair_in_source": c.get("hair_in_source") is True,
                              "eyes_in_source": c.get("eyes_in_source") is True,
                              "outfit_color_in_source": c.get("outfit_color_in_source") is True,
                              "species_en": " ".join(str(c.get("species_en") or "human").split()),
                              "species_note_en": " ".join(str(c.get("species_note_en") or "").split()),
                              "facial_hair": " ".join(str(c.get("facial_hair") or "").split()),
                              "facial_hair_in_source": c.get("facial_hair_in_source") is True,
                              "glasses": c.get("glasses") is True,
                              "nonhuman": not _HUMAN_SPECIES.match(" ".join(str(c.get("species_en") or "human").split()) or "human")})
        chars = vary_free_traits(chars[:8], d.get("natural_hair_colors"), d.get("natural_eye_colors"))
        chars = apply_age_gaps(chars, d.get("relations"))
        chars = fix_nightwear(chars, src["text"], era)
        chars = unique_scars(add_signatures(enforce_distinct_cast(enforce_distinct_faces(chars, picks))))
        chars = drop_unsupported_cane(chars, src["text"])
        chars = apply_skin(strip_jewelry(chars, src["text"]), src["text"])
        chars = apply_glasses(chars, src["text"])
        chars = [feminine_face(c) for c in lock_identity(chars)]
        if not era:
            return None
        print(f"Cast designed: {len(chars)} character(s), era: {era}", flush=True)
        return {"era_en": era + (f". Clothing of that time: {costume}" if costume else ""), "characters": chars[:8],
                "locations": locations}
    except (GeminiBlocked, GeminiQuotaExhausted):
        raise
    except Exception as e:  # noqa: BLE001
        print("Cast design skipped:", e, flush=True)
        return None


def cast_prompt(cast):
    """The fixed cast, pasted into the script prompt."""
    if not cast or not cast.get("characters"):
        return ""
    sheets = json.dumps(cast["characters"], ensure_ascii=False)
    return ("\nCHARACTERS (already designed: faces, ages, bodies and clothes are FIXED, do not change them):\n"
            f"{sheets}\nERA AND PLACE: {cast['era_en']}\n"
            "In your JSON copy these sheets unchanged into the key \"characters\". In \"characters_present\" and in the "
            "\"outline\" use ONLY these names. The video must introduce these heroes to the viewer early, by name, with "
            "their relation to each other and what each of them wants.\n")


# ---------------------------------------------------------------- story spine
def plan_events(src):
    """How many key events the story spine may have: about one per 60 words of the Plot, 8 to 14 (a longer video tells more)."""
    return max(10, min(18, round(src["en_words"] / 55)))


def repair_with_timeline(events, timeline, lo):
    """Free check in code (no Gemini call): (1) every timeline point of weight 5 that no event covers is added as an event at
    its place in time (an important event can no longer be missing); (2) an event made only of weight 1 or 2 points is
    removed while there are more events than the minimum."""
    if not timeline or not events:
        return events
    weight = {t["n"]: t["weight"] for t in timeline}
    added = 0
    for t in sorted(timeline, key=lambda x: x["n"]):
        if t["weight"] < 5 or any(t["n"] in e.get("covers", []) for e in events):
            continue
        at = 0
        for k, e in enumerate(events):
            if e.get("covers") and min(e["covers"]) < t["n"]:
                at = k + 1
        events.insert(at, {"id": 0, "who_en": "", "what_en": t["what_en"], "where_en": "", "because_en": "",
                           "role_en": "turning point", "quote_en": "", "flashback": False, "covers": [t["n"]]})
        added += 1
    removed = 0
    for e in list(events):
        cv = [weight[n] for n in e.get("covers", []) if n in weight]
        if cv and max(cv) <= 2 and len(events) > max(lo, 6):
            events.remove(e)
            removed += 1
    for n, e in enumerate(events, 1):
        e["id"] = n
    if added or removed:
        print(f"Story spine check: {added} important event(s) added from the timeline, {removed} minor event(s) removed.",
              flush=True)
    return events


def clean_spine(d, lo, relax=0):
    """A usable story spine or None. Events are numbered 1..n again, in the order they were given."""
    if not isinstance(d, dict):
        return None
    events = []
    for x in d.get("events") or []:
        if isinstance(x, dict) and str(x.get("what_en") or "").strip():
            events.append({"id": len(events) + 1,
                           "who_en": " ".join(str(x.get("who_en") or "").split()),
                           "what_en": " ".join(str(x["what_en"]).split()),
                           "where_en": " ".join(str(x.get("where_en") or "").split()),
                           "because_en": " ".join(str(x.get("because_en") or "").split()),
                           "role_en": " ".join(str(x.get("role_en") or "").split()),
                           "quote_en": " ".join(str(x.get("quote_en") or "").split())[:240],
                           "dies": [str(n).strip() for n in (x.get("dies") if isinstance(x.get("dies"), list) else []) if str(n).strip()][:4],
                           "flashback": bool(x.get("flashback"))})
    if len(events) < max(5, lo - 1 - relax):
        print(f"Story spine rejected: the model gave {len(events)} events, {max(5, lo - 1 - relax)} are needed.", flush=True)
        return None
    heroes = []
    for h in d.get("heroes") or []:
        if isinstance(h, dict) and str(h.get("name") or "").strip():
            heroes.append({"name": str(h["name"]).strip(), "role_en": " ".join(str(h.get("role_en") or "").split())})
    timeline = []
    for t in d.get("timeline") or []:
        try:
            if isinstance(t, dict) and str(t.get("what_en") or "").strip():
                timeline.append({"n": int(str(t.get("n")).strip()), "what_en": " ".join(str(t["what_en"]).split())[:160],
                                 "weight": max(1, min(5, int(str(t.get("weight") or 3).strip()[:1])))})
        except (TypeError, ValueError):
            continue
    covers = {}
    for x, e in zip([x for x in (d.get("events") or []) if isinstance(x, dict) and str(x.get("what_en") or "").strip()], events):
        cv = []
        for v in (x.get("covers") or []):
            try:
                cv.append(int(str(v).strip()))
            except (TypeError, ValueError):
                pass
        e["covers"] = cv
    events = repair_with_timeline(events, timeline, lo)
    wmap = {t["n"]: t["weight"] for t in timeline}
    for e in events:                 # how heavy the event is for the story (the heaviest timeline point that it tells)
        cv = [wmap[n] for n in e.get("covers", []) if n in wmap]
        e["weight"] = max(cv) if cv else 3
        e.setdefault("dies", [])
    return {"logline": " ".join(str(d.get("logline") or "").split()), "heroes": heroes[:4], "events": trim_events(events, 14),
            "world_en": " ".join(str(d.get("world_en") or "").split()),
            "subjects": [{"en": " ".join(str(x.get("en") or "").split())[:200],
                          "fa": [DIAC.sub("", str(w)).strip() for w in (x.get("fa") or []) if str(w).strip()][:4]}
                         for x in (d.get("subjects") or []) if isinstance(x, dict) and str(x.get("en") or "").strip()
                         and x.get("fa")][:6],
            "title_fa": " ".join(str(d.get("title_fa") or "").split()),
            "author_fa": " ".join(str(d.get("author_fa") or "").split()),
            "ending_en": " ".join(str(d.get("ending_en") or "").split()),
            "idea_en": " ".join(str(d.get("idea_en") or "").split()),
            "author_en": " ".join(str(d.get("author_en") or "").split())}


def _norm_en(t):
    return re.sub(r"[^a-z0-9 ]+", "", str(t).lower().replace("-", " "))


_ORDER_STATE = {"checked": False}


def order_events_by_source(events, text):
    """Free check in code (no Gemini call): the position of every event's source quote inside the source text. When the
    story is told in the order of the source (no flashback) and an event stands before an earlier one, the events are
    sorted back into the order of the source. Events whose quote is not found keep their place."""
    src_n = _norm_en(text)
    _ORDER_STATE["checked"] = False
    pos = []
    for e in events:
        q = _norm_en(e.get("quote_en") or "")
        words = q.split()
        at = -1
        for n in (len(words), 8, 5):          # the whole quote, then its first 8 / 5 words
            if n and len(words) >= n and at < 0:
                at = src_n.find(" ".join(words[:n]))
        pos.append(at)
    if any(e.get("flashback") for e in events) or sum(1 for x in pos if x >= 0) < max(4, len(events) - 2):
        return events, 0
    known = [(x, k) for k, x in enumerate(pos) if x >= 0 and 0 < k < len(events) - 1]   # first = start, last = ending: fixed
    if len(known) < 2:
        return events, 0
    _ORDER_STATE["checked"] = True
    order = [k for _, k in sorted(known)]
    moved = sum(1 for a, b in zip(order, sorted(order)) if a != b)
    if not moved:
        return events, 0
    slots = sorted(k for _, k in known)
    out = list(events)
    for slot, k in zip(slots, order):
        out[slot] = events[k]
    for n, e in enumerate(out, 1):
        e["id"] = n
    return out, moved


def trim_events(events, cap=14):
    """More events than the cap: the LIGHTEST events leave (never the first, the last, a turning point, the crisis, the climax or a
    weight-5 event), not the tail of the list (the ending must never be cut off). Events are numbered 1..n again."""
    ev = list(events)
    while len(ev) > cap:
        cands = [k for k in range(1, len(ev) - 1)
                 if str(ev[k].get("role_en") or "").strip().lower() not in _CRITICAL_ROLES and int(ev[k].get("weight") or 3) < 5]
        if not cands:
            cands = list(range(1, len(ev) - 1))
        k = min(cands, key=lambda i: (int(ev[i].get("weight") or 3), -i))
        print(f"Story spine: more than {cap} events: the lightest one (#{ev[k].get('id')}, weight {ev[k].get('weight', 3)}) was removed, not the ending.", flush=True)
        ev.pop(k)
    for n, e in enumerate(ev, 1):
        e["id"] = n
    return ev


def order_events_by_timeline(events):
    """Free check in code: the timeline of the spine lists the plot points in the order of the source, and every event says which
    points it tells (\"covers\"). An event that tells earlier points than the event before it is put back in front of it. Not used
    when an event is a flashback. Returns (events, how many moved)."""
    if any(e.get("flashback") for e in events):
        return events, 0
    keyed = [(k, min(e["covers"])) for k, e in enumerate(events) if e.get("covers")]
    if len(keyed) < max(4, len(events) - 2):
        return events, 0
    srt = sorted(keyed, key=lambda x: x[1])
    moved = sum(1 for a, b in zip(keyed, srt) if a[0] != b[0])
    if not moved:
        return events, 0
    out = list(events)
    for (slot, _), (k, _) in zip(keyed, srt):
        out[slot] = events[k]
    for n, e in enumerate(out, 1):
        e["id"] = n
    return out, moved


def review_spine(sp, src):
    """ONE cheap Gemini call (the light models have their own free quota) that reads the finished spine against the source:
    an event that the source does not support is removed; an essential point that no event tells is added (at most 2 each).
    Any problem here leaves the spine as it is."""
    try:
        events = [{"id": e["id"], "what_en": e["what_en"], "weight": e.get("weight", 3), "role_en": e.get("role_en", ""),
                   "flashback": bool(e.get("flashback"))} for e in sp["events"]]
        prompt = f"""You are a strict story editor. SOURCE TEXT:
{str(src.get('text') or '')[:14000]}

STORY SPINE (the events a short video will tell, in order): {json.dumps(events, ensure_ascii=False)}
Check it against the SOURCE only:
1. "invented": ids of events that the source does NOT support (nothing like it happens in the source). Normally [].
2. "missing": at most 2 ESSENTIAL points that no event tells and without which the cause-and-effect chain, a turning point, the climax or
   the ending cannot be understood. Each {{"after_id": id of the event after which it happens, "who_en": "...", "what_en": "ONE plain sentence",
   "where_en": "...", "because_en": "what caused it", "role_en": "turning point|crisis|climax|complication", "dies": []}}. Normally [].
3. "order": the ids of ALL events in the order in which they happen according to the SOURCE. The current order is almost always right: then return [].
   Give the full list only when an event clearly stands before the event that causes it, or before an earlier event of the source (an earlier
   event told after a later one, the ending before something that happens earlier). An event marked "flashback" stays where it is.
Return JSON {{"invented": [], "missing": [], "order": []}}."""
        out = gemini_json(prompt, minutes=4, models=CHEAP_MODELS)
        bad = {int(x) for x in (out.get("invented") or []) if str(x).lstrip("-").isdigit()}
        ev = [e for e in sp["events"] if e["id"] not in bad] if len(sp["events"]) - len(bad) >= 5 else list(sp["events"])
        cur_ids = [e["id"] for e in ev]
        order_ = [int(x) for x in (out.get("order") or []) if str(x).lstrip("-").isdigit() and int(x) in cur_ids]
        if order_ and sorted(order_) == sorted(cur_ids) and order_ != cur_ids and not any(e.get("flashback") for e in ev):
            by_id = {e["id"]: e for e in ev}
            ev = [by_id[i] for i in order_]
            print("Story spine review: the order of the events was corrected from the source.", flush=True)
        added = 0
        for m_ in (out.get("missing") or [])[:2]:
            if not isinstance(m_, dict) or not str(m_.get("what_en") or "").strip() or not str(m_.get("after_id") or "").lstrip("-").isdigit():
                continue
            pos = next((k for k, e in enumerate(ev) if e["id"] == int(m_["after_id"])), None)
            if pos is None:
                continue
            ev.insert(pos + 1, {"id": 0, "who_en": " ".join(str(m_.get("who_en") or "").split()), "what_en": " ".join(str(m_["what_en"]).split()),
                                "where_en": " ".join(str(m_.get("where_en") or "").split()), "because_en": " ".join(str(m_.get("because_en") or "").split()),
                                "role_en": " ".join(str(m_.get("role_en") or "turning point").split()), "quote_en": "", "flashback": False,
                                "dies": [str(n) for n in (m_.get("dies") or []) if str(n).strip()][:3], "covers": [], "weight": 5})
            added += 1
        for n, e in enumerate(ev, 1):
            e["id"] = n
        if bad or added:
            print(f"Story spine review: {len(bad)} unsupported event(s) removed, {added} essential event(s) added.", flush=True)
        sp["events"] = trim_events(ev, 14)
    except (GeminiBlocked, GeminiQuotaExhausted):
        pass
    except Exception as e:  # noqa: BLE001
        print("Story spine review skipped:", e, flush=True)
    return sp


def build_spine(book, src, cast, relax=0):
    """Step B1 (ONE Gemini call, English): BEFORE any Persian is written, decide WHAT the viewer must be told: the
    heroes and the few main events in order, each joined to the one before by its cause. The narration is then written
    event by event, so a sentence that serves no event cannot enter the video."""
    n = plan_events(src)
    lo, hi = max(6, n - 1), n + 1
    names = [c["name"] for c in (cast or {}).get("characters", [])]
    names_txt = (f"\nCHARACTER NAMES to use (exactly as written): {json.dumps(names, ensure_ascii=False)}\n"
                 if names else "")
    prompt = f"""You are a story editor. Prepare the SUMMARY SPINE of the novel "{book['title_en']}" by {book['author_en']}:
the few things that a viewer who NEVER read the book must be told, in order, to understand the WHOLE story.

SOURCE TEXT (the only truth; use nothing else). It may hold several summaries of the same novel (English PLOT first, then
summaries from other-language Wikipedias, then CHARACTERS): tell every event ONCE; when they disagree the English PLOT wins;
use the other summaries to confirm an event, to fill a gap that the English one skips and to understand the real meaning of
a term. Names always as in the English text.
{src['text']}
{names_txt}
Return JSON with exactly these keys:
- "logline": ONE English sentence: who the hero is, what he or she wants and what stands in the way, AT THE START of the story
  (NEVER an outcome, a death, a result or how it ends; it is only a note for the program and is NEVER said in the video).
- "heroes": 2 to 4 objects {{"name": "...", "role_en": "..."}}: only the people without whom the story cannot be told.
  "name" is ONLY the FIRST name (or the shortest known name) of the person; "role_en" 6 to 14 English words that introduce this person to a viewer (age or job,
  relation to the other heroes, what he or she wants), only from the source. Say what the hero REALLY is (a person, an
  animal, a shape, a machine, a creature), judged from the whole source and not from the name read literally.
- "subjects": 0 to 6 objects {{"en": "10 to 20 English words: how this thing looks", "fa": ["1 to 4 Persian words that a narrator
  would use for it"]}}: the creatures, animals, monsters, vehicles, machines, cages, fences and other THINGS (not people) that
  are central to the events (for a story about dinosaurs: the dinosaur kinds; for a story about a ship: the ship); [] when
  the story has none.
- "title_fa" and "author_fa": the Persian title commonly used in Iran for this book (when there is no common one, translate the
  MEANING of the English title word by word, never invent a word and never guess by sound) and the Persian name of the author.
- "world_en": ONE English sentence, or "" : when the heroes are NOT ordinary people of our world (geometric shapes, animals,
  objects, machines, fantasy or science-fiction beings) or the world works by rules the viewer does not know, say plainly what
  the heroes are and how their world works, in simple words; "" for an ordinary story.
- "timeline": EVERY plot point of the source in order, 12 to 30 objects {{"n": 1, "what_en": "at most 14 words", "weight": 5}}.
  "weight" says how much the story needs this point: 5 = without it the main conflict or the ending cannot be understood (the
  event that starts the conflict, every turning point, the climax, the ending, every event that changes what the hero has,
  knows, wants or is); 4 = a major cause or a major result of a weight-5 point; 3 = helps to understand; 2 = a side episode, a
  side person, a journey, a repeated episode; 1 = a detail, a description, a mood.
- "events": {lo} to {hi} objects, in the order of the story, each {{"id": 1, "who_en": "...", "what_en": "...",
  "where_en": "...", "because_en": "...", "dies": [], "covers": [1, 2]}}. The events are BUILT FROM THE TIMELINE: "covers" lists the "n" of
  the timeline points that the event tells (one event may merge several neighbouring points). EVERY timeline point with weight
  5 or 4 is covered by an event, so that nothing important is missing; a point with weight 1 or 2 is covered only when it is
  the cause of a heavier point (then merge it into that event); events are never made of weight 1 or 2 points alone.
    "who_en": the people who act (with a few words of role for anyone who is not a hero);
    "what_en": ONE English sentence: what REALLY happens, in plain literal facts that a viewer could picture (a concrete
      event, not a description). When the source says it with a metaphor, a personification, a euphemism or a technical
      word (a ship that «kills itself», a city that «dies»), write the real event behind it (the ship destroys itself on
      purpose), judged from the whole story;
    "where_en": the place (and the time if it changes);
    "because_en": what in the PREVIOUS event caused this one ("" for event 1);
    "dies": the names (as in "heroes" or as in the source) of the characters who DIE or are KILLED in this event ([] when nobody dies).
  Every event object also has: "role_en" (exactly one of: "setup", "inciting incident", "turning point", "complication",
  "crisis", "climax", "resolution": the job of this event in the story), "quote_en" (the English sentence of the SOURCE TEXT
  that this event comes from, copied word for word, at most 30 words) and "flashback" (true only if the event happened BEFORE
  the previous event in time; otherwise false).
  Rules for the events:
  * ORDER (very important): the events are in the order in which they HAPPEN in the story's time, from the beginning to the
    true ending, even if the book or the source starts with a prologue, a frame story, a scene from the end or a flashback:
    such a part is moved to its true place in time (a flashback that must stay is marked "flashback": true and its "what_en"
    starts with the time: «years earlier», «as a child»...). The LAST event is the real ending: nothing that happens after
    the climax comes before it, and no earlier event contains the final outcome. Never move an event before the event that
    causes it.
  * IMPORTANCE: choose ONLY the events that carry the story: the situation, the event that starts the conflict, every turning
    point, the climax and the ending. If the source has more events than {hi}, drop the least important ones (a side
    character, a journey, a repeated episode, a detail) and fold their cause into the next event's "because_en". A viewer must
    understand the whole story from these events alone, with no gap in the chain of cause and effect.
  * Event 1 is the situation at the start. The last event is the ending (how the story ends for the hero).
  * REMOVAL TEST: an event is listed only if removing it would break the chain of cause and effect, or would hide a turning
    point, the climax or the change of the hero. Episodes, side characters, trips, descriptions and details are NOT events.
  * COMPLETE FIRST: the list of events must let a viewer understand the WHOLE story, with every important event told (all
    weight 5 and 4 points). When there are more heavy points than {hi} events, merge neighbouring points into one event; do
    NOT throw a heavy point away. Never add a weight 3, 2 or 1 point as an event of its own (a lighter point appears only inside the "because_en" of the heavier event that needs it): a short, complete story that tells only what matters is the goal; an unimportant event is NEVER told.
  * Every event follows from the one before it (a real cause, not just \"then\"). Together they tell the whole story from
    the beginning to the end, with nothing important missing.
  * Only facts of the PLOT in the source text.
- "ending_en": ONE sentence: how the story ends and what has changed.
- "idea_en": the MESSAGE of the novel (its central idea, what the author wants the reader to understand) in ONE English
  sentence, taken ONLY from the INTRODUCTION, THEMES or SIGNIFICANCE part of the source (\"\" if the source has none).
- "author_en": ONE English sentence: who wrote the novel and when it was published, ONLY from the INTRODUCTION (\"\" if the
  source does not say)."""
    d = gemini_json(prompt, minutes=8, models=WRITE_MODELS)
    sp = clean_spine(d, lo, relax)
    if sp:
        sp["events"], moved = order_events_by_source(sp["events"], src["text"])
        if moved:
            print(f"Story spine: {moved} event(s) were put back into the order of the source.", flush=True)
        elif not _ORDER_STATE["checked"]:          # the quotes could not be found: the timeline of the source decides the order
            sp["events"], moved2 = order_events_by_timeline(sp["events"])
            if moved2:
                print(f"Story spine: {moved2} event(s) were put back into the order of the source timeline.", flush=True)
        print(f"Story spine: {len(sp['events'])} main events, {len(sp['heroes'])} heroes. Logline: {sp['logline'][:110]}",
              flush=True)
    return sp


PARTS = ("open", "heroes", "story", "wrap")


def _norm_wrap(t):
    return t.replace("\u200c", "").replace(" ", "")


_CRITICAL_ROLES = ("inciting incident", "turning point", "crisis", "climax", "resolution")


def protected_events(spine):
    """The ids of the events that are the HEART of the story (the weight-5 events, the inciting incident, the turning points,
    the crisis, the climax, the resolution and the last event). A video that is too long loses its LIGHT events first."""
    ev = (spine or {}).get("events") or []
    prot = {e["id"] for e in ev if str(e.get("role_en") or "").strip().lower() in _CRITICAL_ROLES or int(e.get("weight") or 3) >= 5}
    if ev:
        prot.add(ev[-1]["id"])
    return prot


def kind_fa(book):
    """The Persian word for the work: a play is never called «رمان» (E133)."""
    kind = str((book or {}).get("book_type") or "").lower()
    return {"play": "نمایشنامهٔ", "epic": "حماسهٔ", "poem": "منظومهٔ"}.get(kind, "رمان")


def open_line(book):
    """The opening sentence of EVERY video: the PERSIAN translation of the book title comes first (the viewer must understand the name), then
    the original title in English letters, then the author (user rule, Dec 6, 2026: «اسم کتاب در اول ویدئو حتما ترجمه شود»)."""
    ten, tfa, aen = str(book.get("title_en") or "").strip(), str(book.get("title_fa") or "").strip(), str(book.get("author_en") or "").strip()
    if tfa and tfa.lower() != ten.lower() and re.search(r"[\u0600-\u06FF]", tfa):
        return f"در این ویدیو، {kind_fa(book)} «{tfa}»، با نام اصلی {ten}، نوشتهٔ {aen}، را مرور می‌کنیم."
    return f"در این ویدیو، {kind_fa(book)} {ten}، نوشتهٔ {aen}، را مرور می‌کنیم."


def tagged_to_scenes(raw, n_ev, strict=True, max_words=None, open_text="", protected=None):
    """The writer tags EVERY sentence with the story event it tells (or with its part). The program joins the
    sentences of a scene into the narration and DROPS every sentence whose tag is not allowed for its part, so that a
    sentence that serves no event never reaches the video. Returns (scenes, problems)."""
    problems, scenes, covered, last_ev, dropped = [], [], set(), 0, 0

    def need_of(x):
        try:
            return max(1, min(3, int(str(x.get("need") if x.get("need") is not None else 2).strip()[:1] or 2)))
        except (TypeError, ValueError):
            return 2

    support, dropped_need = {}, 0         # event number -> how many sentences with NEED 2 or 3 tell it
    for s in raw or []:
        if isinstance(s, dict) and str(s.get("part") or "").strip().lower() == "story":
            for x in s.get("sentences") or []:
                if isinstance(x, dict):
                    t = str(x.get("ev") if x.get("ev") is not None else "").strip()
                    if t.isdigit() and need_of(x) >= 2:
                        support[int(t)] = support.get(int(t), 0) + 1
    over = set()                                   # ids of NEED 2 sentences removed because the narration is too long
    if max_words:
        def ev_num(x):
            t = str(x.get("ev") if x.get("ev") is not None else "").strip()
            return int(t) if t.isdigit() else None

        total_w, cands = 0, []
        for s in raw or []:
            if not isinstance(s, dict):
                continue
            is_story = str(s.get("part") or "").strip().lower() == "story"
            for x in s.get("sentences") or []:
                if not isinstance(x, dict):
                    continue
                nw, e_ = len(str(x.get("fa") or "").split()), ev_num(x)
                if is_story and need_of(x) == 1 and e_ is not None and support.get(e_, 0) >= 1:
                    continue                       # already removed as decoration
                total_w += nw
                if is_story and need_of(x) == 2 and e_ is not None:
                    cands.append((nw, e_, id(x)))
        prot_ = protected or set()
        for nw, e_, xid in sorted(cands, key=lambda c: (c[1] in prot_, -c[0])):          # light events first, the heart last
            if total_w <= max_words:
                break
            if support.get(e_, 0) >= 2:            # the event keeps at least one other sentence with NEED 2 or 3
                support[e_] -= 1
                total_w -= nw
                over.add(xid)
    for s in raw or []:
        if not isinstance(s, dict):
            continue
        part = str(s.get("part") or "").strip().lower()
        if part not in PARTS:
            problems.append(f"unknown part '{part}'")
            continue
        if part == "heroes":                 # no overview of the heroes before the story (user's decision, Nov 24, 2026)
            print("Script check: a 'heroes' overview scene was removed: the story starts right after the title line.", flush=True)
            continue
        keep, ev_ids = [], []
        for x in s.get("sentences") or []:
            if not isinstance(x, dict):
                dropped += 1
                continue
            fa = " ".join(str(x.get("fa") or "").replace("ي", "ی").replace("ك", "ک").split())
            tag = str(x.get("ev") if x.get("ev") is not None else "").strip().lower()
            if not fa:
                continue
            num = int(tag) if tag.isdigit() and 1 <= int(tag) <= n_ev else None
            if part in ("open", "heroes"):
                ok = tag == "intro"
            elif part == "wrap":
                ok = tag == "wrap" or num is not None
            else:
                ok = num is not None
                if ok and need_of(x) == 1 and support.get(num, 0) >= 1:
                    dropped_need += 1             # decoration: its event is already told by other sentences
                    continue
                if ok and id(x) in over:
                    dropped_need += 1             # an explanation that the length of the video cannot afford
                    continue
                if ok and num < last_ev:
                    if not strict:                # last attempt: a sentence that jumps back is deleted, not kept
                        dropped += 1
                        continue
                    problems.append(f"event {num} is told after event {last_ev}")
            if not ok:
                dropped += 1
                continue
            if part == "story":
                last_ev = max(last_ev, num)
                covered.add(num)
            if num is not None:
                ev_ids.append(num)
            keep.append(fa)
        if not keep:
            continue
        scenes.append({"part": part, "narration_fa": " ".join(keep), "ev_ids": sorted(set(ev_ids)),
                       "source_en": str(s.get("source_en") or ""),
                       "characters_present": [str(n) for n in (s.get("characters_present") or [])],
                       "setting_en": str(s.get("setting_en") or ""), "action_en": str(s.get("action_en") or ""),
                       "mood_en": str(s.get("mood_en") or "")})
    for x in scenes:                         # the opening is ONLY the title line: a longer one hides a summary or a teaser
        if x["part"] == "open" and open_text and (len(x["narration_fa"].split()) > 36 or ("«" in open_text and "«" not in x["narration_fa"])):
            print("Script check: the opening was longer than a title line: replaced by the plain title line.", flush=True)
            x["narration_fa"] = open_text
    if open_text and scenes and not any(x["part"] == "open" for x in scenes):
        scenes.insert(0, {"part": "open", "narration_fa": open_text, "ev_ids": [], "source_en": "", "characters_present": [],
                          "setting_en": "", "action_en": "", "mood_en": ""})
        print("Script check: the opening scene was missing: a plain one was added.", flush=True)
    scenes.sort(key=lambda x: {"open": 0, "heroes": 1, "story": 2, "wrap": 3}[x["part"]])     # a misplaced part goes to its place
    seq = "".join({"open": "o", "heroes": "h", "story": "s", "wrap": "w"}[x["part"]] for x in scenes)
    if not re.fullmatch(r"oh?s{3,}w{1,3}", seq):
        problems.append(f"the order of the parts is '{seq}' (needed: open, heroes, story..., wrap...)")
    missing = [k for k in range(1, n_ev + 1) if k not in covered]
    if missing:
        problems.append(f"events never told: {missing}")
    wraps = [x for x in scenes if x["part"] == "wrap"]
    if wraps and "جمعبندی" not in _norm_wrap(wraps[0]["narration_fa"]):
        problems.append("the first wrap-up scene does not contain «جمع‌بندی»")
    if dropped:
        print(f"Script check: {dropped} sentence(s) without a valid event tag were removed.", flush=True)
    if dropped_need:
        print(f"Script check: {dropped_need} decorative sentence(s) (need 1) were removed.", flush=True)
    if not strict:                    # last attempt: only a broken structure is refused, the rest is repaired by the gate
        problems = [p for p in problems if "order of the parts" in p]
    return scenes, problems



_SOFT1 = ((r"\b(?:abus(?:e|es|ed|ing|ive)|molest\w*|rap(?:e|es|ed|ist)|tortur\w*)\b", "harsh treatment"),
          (r"\b(?:beat(?:s|en|ing)?|flog(?:s|ged|ging)?|whipp?(?:s|ed|ing)?|thrash\w*)\b", "punish"),
          (r"\b(?:sexual\w*|naked|nude|erotic\w*)\b", "private"))
_SOFT2 = ((r"\b(?:kill(?:s|ed|ing)?|murder\w*|slaughter\w*|suicide|hang(?:s|ed|ing)?|stab\w*|shot|shoot\w*)\b", "meet a sad end"),
          (r"\b(?:blood\w*|gore|wound\w*|corpse\w*|dead|death|dies|died|dying)\b", "loss"))


def _soft_text(t, level):
    t = str(t or "")
    for pat, new in _SOFT1 + (_SOFT2 if level >= 2 else ()):
        t = re.sub(pat, new, t, flags=re.I)
    return t


def _fa_sentences(x):
    """A list of Persian sentences from whatever the model returned (strings or {"fa": ...} objects)."""
    out = []
    for it in (x if isinstance(x, list) else [x]):
        if isinstance(it, dict):
            it = it.get("fa") or it.get("text") or ""
        it = " ".join(str(it or "").replace("ي", "ی").replace("ك", "ک").split())
        if it:
            out.append(it)
    return out


def write_scenes_chunked(book, src, spine, cast, words, author_src, author_g, soft=1):
    """The reliable way to write the script (used when the one-call script failed or was blocked): the narration is written EVENT BY
    EVENT (3 events per call) from the spine only, so the ORDER and the coverage are fixed by the program, every event gets its own
    words, and the raw source text (which can trigger the safety filter) is never sent. Returns {"characters":..., "scenes": raw}
    in the same format as the one-call script."""
    nums = [int(x) for x in re.findall(r"\d+", str(words))] or [560, 860]
    lo_w, hi_w = nums[0], nums[-1]
    n_ev = len(spine["events"])
    per_ev = int(max(38, min(90, ((lo_w + hi_w) / 2 - 150) / max(n_ev, 1))))
    names = [c["name"] for c in (cast or {}).get("characters", [])] if cast else [h["name"] for h in spine["heroes"]]
    rules = f"""RULES FOR THE PERSIAN NARRATION:
- A gifted Iranian storyteller telling a story to ONE listener who never read the book. Correct, natural, flowing Persian: complete
  sentences (subject, object, verb at the end), one tense (simple past), one idea per sentence, short enough for one breath, each
  sentence joined to the one before by a connector (سپس، پس از آن، اما، چون، برای همین، در همان حال) or by its content.
- Only the facts given below; never add a fact, name, date or number. Introduce every person with a few words of role at his or her FIRST
  mention; a pronoun always points to the one person named in the sentence before it. Say where and when when the place changes.
- YEARS: say a year like «هزار و هفتصد و هشتاد» (1780), NEVER «هفده صد و هشتاد». NUMBERS: separate Persian words, a separate «و», never glued, never digits.
- THE THREAD OF A ROSARY (the most important rule): the story is ONE unbroken chain. Every event follows from the one before it, in the exact given order:
  nothing is skipped, nothing is moved, nothing is told twice. Before an event, the listener must already know everything it needs: if it
  needs something not told yet (who somebody is, what a place or a rule is, what happened in between), tell it first in ONE short setup
  sentence taken from the facts. EVERY person, group, place or thing is introduced the FIRST time it appears with a few words that say who or
  what it is AND why it is part of the story now; nothing and nobody appears out of the blue.
- PLAIN WORDS: say plainly WHAT people or animals DO. No poetic, figurative or vague phrases, no idioms translated word by word (never
  «در میان هیاهو», «پایکوبی مستانه»); when a phrase could be understood in two ways, use simple concrete words.
- No English loanwords. Everyday words. No emojis, no brackets. At most two ezafe links in a row.
- SIGNPOSTS: when an event happens long after the one before it, or tells something that happened EARLIER (a flashback), or the place changes, its first sentence says so plainly
  («بیست سال بعد»، «چند روز بعد»، «در همان شب»، «سال‌ها پیش»، «در شهر دیگری») - only when the facts give that time or place; never invent one; never go back and forth in time without saying so.
{MEANING_RULE}
{TONE_RULES}
{NAMES_RULE}"""
    clean = lambda e: {k: (v if k == "id" else _soft_text(v, soft)) for k, v in e.items() if k in ("id", "who_en", "what_en", "where_en", "because_en", "role_en", "weight")}

    # ---- 1) the opening and the heroes
    heroes = spine["heroes"]
    p1 = f"""Write the opening of a Persian video that summarizes the novel "{book['title_en']}" by {book['author_en']}.
{rules}
AUTHOR SENTENCE SOURCE: {author_src}
AUTHOR GENDER: {author_g}
HEROES: {json.dumps([{'name': h['name'], 'role_en': _soft_text(h.get('role_en'), soft)} for h in heroes], ensure_ascii=False)}
{('WORLD: ' + spine['world_en']) if spine.get('world_en') else ''}
Return JSON {{"open": [1 or 2 short Persian sentences, 14 to 34 words in all: ONLY the PERSIAN TRANSLATION of the title of the novel («{book.get('title_fa') or book['title_en']}», written in Persian letters inside « »), then its original title in English letters, then the name of its author in English letters and,
only if the author sentence source says so, when it was published; NOTHING about the story: no summary, no hook, no hero, no problem, no teaser, no situation],
"heroes": []}}"""
    d1 = gemini_json(p1, minutes=8, models=WRITE_MODELS)
    open_s, heroes_s = _fa_sentences(d1.get("open")), []       # no "heroes" overview any more: the story starts right after the title line
    if not open_s:
        raise RuntimeError("no opening from the event-by-event writer")

    def scene(part, sents, ev=None, need=2, extra=None):
        extra = extra or {}
        return {"part": part, "source_en": "", "characters_present": extra.get("characters_present") or [],
                "setting_en": extra.get("setting_en") or "", "action_en": extra.get("action_en") or "", "mood_en": extra.get("mood_en") or "",
                "sentences": [{"fa": t, "ev": ("intro" if part in ("open", "heroes") else "wrap" if part == "wrap" else ev), "need": need}
                              for t in sents]}

    raw = [scene("open", open_s)]
    if len(heroes) >= 2 and heroes_s:
        raw.append(scene("heroes", heroes_s))

    # ---- 2) the story, 3 events per call, in the order of the spine
    evs = spine["events"]
    prev_fa, prev_en = "", ""
    for a in range(0, n_ev, 3):
        part_ev = evs[a:a + 3]
        last_chunk = a + 3 >= n_ev
        got = {}
        told_ = " ".join(" ".join(x["fa"] for x in sc_["sentences"]) for sc_ in raw)
        introduced = [n for n in names if n and n in told_]
        for attempt in range(2):
            p2 = f"""Write the Persian narration of {len(part_ev)} consecutive events of the novel "{book['title_en']}".
{rules}
CHARACTER NAMES (exactly as written): {json.dumps(names, ensure_ascii=False)}
THE WHOLE STORY IN BRIEF (only to place these events; never tell the later ones): {json.dumps([{'id': e['id'], 'what_en': _soft_text(e.get('what_en'), soft)} for e in evs], ensure_ascii=False)}
ALREADY INTRODUCED TO THE LISTENER: {json.dumps(introduced, ensure_ascii=False)}
NOT YET INTRODUCED (introduce each of them with who/what it is and why it is here, the first time it appears): {json.dumps([n for n in names if n not in introduced], ensure_ascii=False)}
THE EVENT BEFORE THESE (already told; do not tell it again): {_soft_text(prev_en, soft) or '(none: this is the first event after the introduction)'}
LAST PERSIAN SENTENCE ALREADY SAID: {prev_fa or '(none)'}
EVENTS TO TELL NOW, in this order: {json.dumps([clean(e) for e in part_ev], ensure_ascii=False)}
For EACH event write ONE scene of 2 to 4 flowing Persian sentences ({per_ev - 12} to {per_ev + 12} words in all) that tells WHAT happens and WHY (its cause).
Write every event so that a listener who has never read the book understands it completely: WHO does it (the name or the role the listener already knows), WHAT exactly happens, WHY, and WHAT it causes; the result of one event is the reason of the next, so the story reads like one chain with no gap, no vague sentence ("things got worse", "a strange event happened") and no sentence that only decorates or repeats.
An event whose "weight" is 5, or whose "role_en" is inciting incident, turning point, crisis, climax or resolution, is the HEART of the story: give it 3 to 5 sentences ({per_ev} to {per_ev + 35} words) with the action, its cause and its result. An event with weight 3 or less gets ONE short sentence (12 to 22 words).
The first sentence of the first scene continues from the last sentence already said through a connector.
{'This is the LAST chunk: the last event is the ending and may tell how it ends.' if last_chunk else 'NEVER tell, hint at or foreshadow the outcome or anything that happens after these events (no teaser, no «later», no ending).'}
Return JSON {{"scenes": [{{"ev": <event id>, "sentences": [{{"fa": "ONE Persian sentence", "need": 3 or 2}}], "characters_present": [names from the list that are visible],
"setting_en": "where (place, time, light)", "action_en": "exactly what happens in the picture: who does what", "mood_en": "..."}}]}} with exactly one scene per event, in order."""
            try:
                d2 = gemini_json(p2, minutes=8, models=WRITE_MODELS)
            except GeminiBlocked:
                if soft < 2:
                    raise
                raise
            got = {}
            for sc in d2.get("scenes") or []:
                if isinstance(sc, dict) and str(sc.get("ev", "")).strip().isdigit():
                    got[int(str(sc["ev"]).strip())] = sc
            if all(e["id"] in got and _fa_sentences(got[e["id"]].get("sentences")) for e in part_ev):
                break
            print(f"Event-by-event writer: events {[e['id'] for e in part_ev]} incomplete, asking again.", flush=True)
            got = {}
        if not got:
            raise RuntimeError("the event-by-event writer could not write events " + str([e["id"] for e in part_ev]))
        for e in part_ev:
            sc = got[e["id"]]
            sents = []
            for x in (sc.get("sentences") or []):
                t = _fa_sentences(x)
                if t:
                    try:
                        nd = max(2, min(3, int(str(x.get("need", 2))[:1]))) if isinstance(x, dict) else 2
                    except (TypeError, ValueError):
                        nd = 2
                    sents.append((t[0], nd))
            r_ = scene("story", [t for t, _ in sents], ev=e["id"], extra=sc)
            for k_, (_, nd) in enumerate(sents):
                r_["sentences"][k_]["need"] = nd
            raw.append(r_)
            prev_fa = sents[-1][0] if sents else prev_fa
            prev_en = e.get("what_en", "")

    # ---- 3) the closing wrap-up (only the meaning of the book)
    p3 = f"""Write the closing wrap-up of a Persian video about the novel "{book['title_en']}".
{rules}
FACTS: central idea: {spine.get('idea_en') or '(none)'} | how it ends: {spine.get('ending_en') or '(none)'} | situation: {spine.get('logline') or ''}
Return JSON {{"wrap": [3 or 4 SHORT Persian sentences, 55 words at most]}}. The first sentence starts with the words «در جمع‌بندی». It is NOT a second
summary: do NOT retell the plot, name no person or place of the plot; use general concrete nouns. Sentence 1: say EXACTLY what the book is about at its
core, with its real subject in plain concrete words (for example «قدرت و خیانت به آرمان‌ها», never vague words like «زندگی» or «انسانیت» alone);
sentence 2: what the author wants to warn about or say to the reader, concretely; sentence 3: why it still matters today (a real situation in
general terms); the last sentence: short and memorable."""
    d3 = gemini_json(p3, minutes=8, models=WRITE_MODELS)
    wr = _fa_sentences(d3.get("wrap"))
    if not wr:
        raise RuntimeError("no wrap-up from the event-by-event writer")
    if "جمعبندی" not in _norm_wrap(wr[0]):
        wr[0] = "در جمع‌بندی، " + wr[0]
    if len(wr) >= 3:
        raw += [scene("wrap", wr[:2]), scene("wrap", wr[2:])]
    else:
        raw.append(scene("wrap", wr))
    return {"characters": [], "scenes": raw}




def plain_sense_pass(data, spine):
    """ONE Gemini call: sentences that are not plain natural Persian, are figurative filler or a word-by-word translated idiom, could be
    misread, or are not supported by the facts of their event are rewritten in plain words (same content, same number of sentences)."""
    try:
        facts = {e["id"]: e.get("what_en", "") for e in spine["events"]}
        items = []
        for si, sc in enumerate(data["scenes"]):
            for ti, t in enumerate(split_sentences(sc["narration_fa"])):
                items.append({"scene": si, "i": ti, "events": sc.get("ev_ids") or [], "fa": t})
        if not items:
            return data
        prompt = f"""You are a strict editor of Persian narration for a video that retells a novel to a listener who never read it.
Find every sentence that: is not natural, clear Persian; says nothing concrete (who does what); is poetic or figurative filler or an idiom translated
word by word (for example «در میان هیاهو در پایکوبی مستانه شرکت کرد»); has a word that could be misread as something else (an uproar is not a creature);
or tells something that the FACTS of its events do not support.
FACTS by event id: {json.dumps(facts, ensure_ascii=False)}
SENTENCES: {json.dumps(items, ensure_ascii=False)}
Return JSON {{"bad": [{{"scene": 0, "i": 0, "fa": "the same sentence rewritten in plain, correct, concrete Persian, same content, using only the facts, not longer"}}]}}
(an empty list when all sentences are fine)."""
        out = gemini_json(prompt, minutes=6, models=WRITE_MODELS)
        fixes = {}
        for x in out.get("bad") or []:
            if isinstance(x, dict) and str(x.get("scene", "")).isdigit() and str(x.get("i", "")).isdigit() and str(x.get("fa") or "").strip():
                fixes[(int(x["scene"]), int(x["i"]))] = " ".join(str(x["fa"]).replace("ي", "ی").replace("ك", "ک").split())
        if not fixes:
            return data
        n = 0
        for si, sc in enumerate(data["scenes"]):
            sents = split_sentences(sc["narration_fa"])
            for ti in range(len(sents)):
                if (si, ti) in fixes and 3 <= len(fixes[(si, ti)].split()) <= max(len(sents[ti].split()) + 6, 12):
                    sents[ti] = fixes[(si, ti)]
                    n += 1
            sc["narration_fa"] = " ".join(sents)
        print(f"Plain-sense check: {n} unclear sentence(s) rewritten in plain words.", flush=True)
        return data
    except (GeminiBlocked, GeminiQuotaExhausted):
        raise
    except Exception as e:  # noqa: BLE001
        print(f"Plain-sense check skipped: {e}", flush=True)
        return data


def remove_spoilers(data, spine):
    """ONE cheap Gemini call: sentences of the opening, the heroes scene and the first half of the story that tell or hint at how the
    story ENDS are deleted (the ending belongs to the last scenes only). The opening is never left empty."""
    try:
        evs = spine["events"]
        n_ev = len(evs)
        tail = [e for e in evs if e["id"] >= max(n_ev - 2, 2)]
        items = []
        for si, sc in enumerate(data["scenes"]):
            early = sc["part"] in ("open", "heroes") or (sc["part"] == "story" and max(sc.get("ev_ids") or [0]) <= max(1, int(n_ev * 0.6)))
            if early:
                for ti, t in enumerate(split_sentences(sc["narration_fa"])):
                    items.append({"scene": si, "i": ti, "fa": t})
        if not items:
            return data
        prompt = f"""The ENDING of a story: {spine.get('ending_en', '')}
The last events: {json.dumps([e.get('what_en', '') for e in tail], ensure_ascii=False)}
Below are Persian sentences from the START of a video about this story. Which of them tell, hint at or foreshadow the ENDING or the last events
(a death, a marriage, an escape, who wins, how it all turns out, «in the end», «finally», «later he will»)? A sentence that only tells the
situation at the start or an early event is fine.
SENTENCES: {json.dumps(items, ensure_ascii=False)}
Return JSON {{"spoilers": [{{"scene": 0, "i": 0}}]}} (an empty list when there is none)."""
        out = gemini_json(prompt, minutes=4, models=CHEAP_MODELS)
        bad = {(int(x["scene"]), int(x["i"])) for x in (out.get("spoilers") or []) if isinstance(x, dict)
               and str(x.get("scene", "")).isdigit() and str(x.get("i", "")).isdigit()}
        if not bad:
            return data
        new = []
        for si, sc in enumerate(data["scenes"]):
            sents = split_sentences(sc["narration_fa"])
            keep = [t for ti, t in enumerate(sents) if (si, ti) not in bad]
            if len(keep) != len(sents):
                print(f"Spoiler check: {len(sents) - len(keep)} sentence(s) of scene {si + 1} ({sc['part']}) told the ending too early: removed.", flush=True)
            if not keep:
                if sc["part"] == "story":
                    keep = sents[:1]
                else:
                    continue
            sc["narration_fa"] = " ".join(keep)
            new.append(sc)
        data["scenes"] = new
        return data
    except (GeminiBlocked, GeminiQuotaExhausted):
        raise
    except Exception as e:  # noqa: BLE001
        print(f"Spoiler check skipped: {e}", flush=True)
        return data


RUN_STATUS = {"icon": "", "text": "", "lines": []}


def set_status(icon, text):
    RUN_STATUS["icon"], RUN_STATUS["text"] = icon, text


def status_line(text):
    RUN_STATUS["lines"].append(text)


def write_run_summary():
    """One short summary on the page of the GitHub run (Summary tab): what this run did, or why it made no video. Never raises."""
    try:
        path = os.environ.get("GITHUB_STEP_SUMMARY")
        if not path:
            return
        icon = RUN_STATUS["icon"] or "ℹ️"
        text = RUN_STATUS["text"] or "اجرا تمام شد و ویدئویی ساخته نشد (دلیل در لاگ)."
        body = [f"## {icon} {text}", ""] + [f"- {x}" for x in RUN_STATUS["lines"]]
        if CALLS_BY_MODEL:
            body += ["", "### مصرف Gemini در این اجرا", "", "| مدل | تعداد تماس |", "|---|---|"]
            body += [f"| {m} | {n} |" for m, n in sorted(CALLS_BY_MODEL.items())]
            body += ["", "| مرحله: مدل | تعداد |", "|---|---|"]
            body += [f"| {k} | {n} |" for k, n in sorted(CALLS_BY_STEP.items())]
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(body) + "\n")
    except Exception:  # noqa: BLE001
        pass


DRAFT_SAVER = {}                 # set by main(): saves the draft script (book, source, draft) as the pending script
MAX_DEFERS = int(os.environ.get("AZIM_MAX_DEFERS") or 1)       # a video waits for a clean story check at most this many runs


def recheck_story(data, book, src):
    """The viewer test on a finished script again. A paragraph that changed loses its diacritized voice text (the voice then
    reads the subtitle text itself), so the subtitles and the voice always say the same words."""
    before = [s_.get("narration_fa") for s_ in data["scenes"]]
    data = story_gate(data, book, src)
    for s_, b_ in zip(data["scenes"], before):
        if s_.get("narration_fa") != b_:
            s_["spoken_fa"] = s_["narration_fa"]
    return data

MIN_OK_WORDS = int(os.environ.get("AZIM_MIN_OK_WORDS") or 1080)   # story + analysis; below this the video is shorter than 8 minutes


SHORT_WAITS = 3      # how many times a finished script waits for the Gemini voice before the book is given up


def note_voice_wait(pending):
    pending["voice_wait_days"] = sorted(set(pending.get("voice_wait_days") or []) | {pacific_today()})
    pending["attempts"] = max(0, int(pending.get("attempts", 0)) - 1)          # waiting is not a failed try
    return pending


def wait_for_main_voice(pending, engine):
    """The backup voice (Pocket TTS) reads faster, so a script can be long enough for Gemini and too short for it."""
    if pending is None or engine == "gemini" or int(pending.get("short_waits") or 0) >= SHORT_WAITS:
        return False
    pending["short_waits"] = int(pending.get("short_waits") or 0) + 1
    return True


def adds_latin_or_digit(old, new, known):
    """True when a longer scene brought a NEW English word or a new digit. The English names already in the script stay (the user's rule)."""
    words = set(re.findall(r"[A-Za-z]+", new)) - set(known)
    digits = set(re.findall(r"[0-9]+", new)) - set(re.findall(r"[0-9]+", old))
    return bool(words or digits)


def expand_short_script(script, book, src, target_words):
    """The narration is too short for a 3-minute video: the story scenes are told again a little LONGER (more cause, action and
    result of the SAME event, only facts of the source), instead of rejecting a good book. Returns the script (unchanged when it failed)."""
    scenes = script["scenes"]
    cur = sum(len(x.get("narration_fa", "").split()) for x in scenes)
    idx = [i for i, x in enumerate(scenes) if x.get("part") == "story" and x.get("narration_fa")]
    if not idx or cur >= target_words:
        return script
    extra = max(1, int((target_words - cur) / len(idx)))
    rows = [{"i": i, "fa": scenes[i]["narration_fa"]} for i in idx]
    prompt = f"""You are a gifted Iranian storyteller. The Persian narration of a video about the novel "{book['title_en']}" is too short
({cur} words; it must have at least {target_words}). Rewrite EVERY scene below a little LONGER: add about {extra} Persian words to each, by telling
the SAME event more fully (who does what, why, and what follows), only with facts of the SOURCE TEXT. Keep every sentence that exists, in its place.
Do NOT add a new person, a new event, a hint of the ending, an opinion, a repeated sentence, English letters or digits. Natural, flowing Persian
(complete sentences, verb at the end, connectors between sentences, one tense, simple past, numbers as words).
The names written in English letters in SCENES stay exactly as they are; "no English letters" means: add no other English word.

SOURCE TEXT:
{src.get('text_write') or src['text']}

SCENES: {json.dumps(rows, ensure_ascii=False)}

Return JSON exactly: {{"scenes": [{{"i": <same number>, "fa": "the longer Persian text of this scene"}}]}}"""
    known = {w for x in scenes for w in re.findall(r"[A-Za-z]+", x.get("narration_fa", ""))}
    changed = False
    for att in range(2):
        try:
            d = gemini_json(prompt, minutes=8, models=WRITE_MODELS)
        except GeminiQuotaExhausted:
            raise
        except Exception as e:  # noqa: BLE001
            print(f"Length repair: Gemini failed ({str(e)[:80]}).", flush=True)
            continue
        got = {}
        for r in (d.get("scenes") or []) if isinstance(d, dict) else []:
            try:
                i, t = int(r["i"]), str(r["fa"]).strip()
            except Exception:  # noqa: BLE001
                continue
            old = scenes[i]["narration_fa"] if i in idx else ""
            added = adds_latin_or_digit(old, t, known)
            if old and len(old.split()) < len(t.split()) <= len(old.split()) * 3 and not added:
                got[i] = t
            else:
                print(f"Length repair: scene {i} not used ({len(old.split())} -> {len(t.split())} words, "
                      f"new English word or digit: {added})", flush=True)
        if not got:
            print(f"Length repair: no longer scene was returned (story scenes: {len(idx)}).", flush=True)
        if got:
            changed = True
            for i, t in got.items():
                scenes[i]["narration_fa"] = t
                scenes[i]["spoken_fa"] = t              # the voice reads the same plain text as the subtitle
            script = drop_repeated_sentences(script, book=book)
            new = sum(len(x.get("narration_fa", "").split()) for x in scenes)
            print(f"Length repair: {len(got)} scene(s) told longer, {cur} -> {new} words (needed {target_words}).", flush=True)
            if new >= target_words:
                break
            cur = new
    if changed:
        script["visual_version"] = None                 # the sentences changed: the pictures are planned again
    return script



def _sent_words(t):
    t = DIAC.sub("", str(t or "")).replace("\u200c", " ").replace("ي", "ی").replace("ك", "ک")
    return [w for w in re.findall(r"[\w]+", t.lower(), flags=re.UNICODE) if len(w) > 1]


_AUTHOR_VERBS = re.compile(r"نوشت|نگاشت|نوشته|نویسنده|تألیف|تالیف|خلق کرد|منتشر|به قلم|قلم")


def _author_tokens(book):
    """Name pieces of the author in Latin and Persian letters (3+ letters): a sentence with such a piece AND a writing verb says who wrote the book."""
    toks = set()
    for k_ in ("author_en", "author_fa"):
        for w in re.findall(r"[A-Za-z\u0600-\u06FF][A-Za-z\u0600-\u06FF'’\-]{2,}", DIAC.sub("", str((book or {}).get(k_) or ""))):
            toks.add(w.lower())
    for en, fa in AUTHOR_EN_FA.items():
        if (book or {}).get("author_en") and en in str(book.get("author_en")).lower():
            for w in re.findall(r"[\u0600-\u06FF]{3,}", DIAC.sub("", fa)):
                toks.add(w)
    return toks


def is_author_sentence(text, book):
    """True when the sentence says who wrote the book («این کتاب را ال فرانک بام نوشت»): it is only allowed once, in the opening title line."""
    t = DIAC.sub("", str(text or "")).replace("\u200c", " ").replace("ي", "ی").replace("ك", "ک")
    if not _AUTHOR_VERBS.search(t):
        return False
    if re.search(r"این\s+(?:کتاب|رمان|داستان|اثر)\s+را\s+.{0,60}?(?:نوشت|نگاشت|خلق کرد)", t):
        return True
    toks = _author_tokens(book)
    low = t.lower()
    return bool(toks) and sum(1 for w in toks if w in low) >= 1 and bool(re.search(r"نوشت|نگاشت|نوشته|تألیف|تالیف|خلق کرد|منتشر|به قلم", t))


def drop_repeated_sentences(data, window=10, limit=0.72, book=None):
    """Free check in code (no Gemini call): several sentences were told again one after another. A sentence is removed when its words
    are almost the same as the words of one of the 10 sentences before it (or one is inside the other), and when the paragraph, the
    opening, the author and the wrap-up keep at least one sentence. The first telling stays."""
    scenes = data.get("scenes") or []
    seen = []                                   # word sets of the sentences kept so far
    removed = 0
    author_told = False                         # the title line («نوشتهٔ ...») is the ONE sentence that names the author
    for sc in scenes:
        if sc.get("part") == "author":
            continue
        sents = split_sentences(sc.get("narration_fa") or "")
        spoken = split_sentences(sc.get("spoken_fa") or "") if sc.get("spoken_fa") else []
        keep, keep_sp = [], []
        for n_, t in enumerate(sents):
            w = set(_sent_words(t))
            dup = False
            if book and is_author_sentence(t, book):
                if author_told:
                    dup = True
                else:
                    author_told = True
            if not dup and len(w) >= 4:
                for old in seen[-window:]:
                    if len(old) < 4:
                        continue
                    inter = len(w & old)
                    if inter / len(w | old) >= limit or (inter / min(len(w), len(old)) >= 0.9 and min(len(w), len(old)) >= 5):
                        dup = True
                        break
            if dup and (keep or len(sents) > 1):
                removed += 1
                print(f"Repeated sentence removed: {t[:70]}", flush=True)
                continue
            keep.append(t)
            if len(spoken) == len(sents):
                keep_sp.append(spoken[n_])
            seen.append(w)
        if keep and len(keep) != len(sents):
            sc["narration_fa"] = " ".join(keep)
            # the voice text loses the same sentence (it keeps its vowel marks); when it does not match, it says the plain text
            sc["spoken_fa"] = " ".join(keep_sp) if len(keep_sp) == len(keep) else sc["narration_fa"]
    if removed:
        print(f"Repeat check: {removed} repeated sentence(s) removed.", flush=True)
    return data


def polish_script(data, book, src):
    """All the steps after the draft: viewer test with repair, wrap-up scrub, fact check + voice text, a second connection check
    when the fact check cut a link, cast scene, sanitize, pictures. Gemini quota problems pass up (the draft is already saved)."""
    spine = data.get("spine") or {}
    data = story_gate(data, book, src)       # blind test with sentence-level repair
    data = scrub_wrap(data, spine)           # the wrap-up never retells the story or names a hero
    data = review_script(data, book, src)    # facts + wording + voice text (last: the voice text must fit the final text)
    data = drop_repeated_sentences(data, book=book)     # free check in code: a sentence that repeats an earlier one is removed
    if len(unlinked_sentences(data["scenes"])) > 2:      # the review may have cut a link: one more look
        print("Connection check after the review: several sentences do not follow from the one before: viewer test again.", flush=True)
        data = recheck_story(data, book, src)
    if CAST_SCENE:
        data = add_cast_scene(data)
    data = sanitize_narration(data, book)
    data = drop_repeated_sentences(data, book=book)     # once more after the last text changes
    data["polished"] = True
    return align_visuals(data, book, src)


def story_verdict(script):
    """(clean?, reason). A story is NOT clean when the viewer test did not run, or when it still found a key event that the viewer
    did not hear, or more than 5 confusing / more than 5 unnecessary sentences. A script of an older version (no notes) is clean."""
    g = script.get("gate_notes") or {}
    if not g:
        return True, ""
    if g.get("skipped"):
        return False, "the viewer test did not run (" + str(g["skipped"])[:80] + ")"
    if g.get("repair_failed") and (g.get("missing") or g.get("confusing") or g.get("irrelevant")):
        return False, "the repair of the found problems failed (" + str(g["repair_failed"])[:60] + ")"
    if g.get("missing"):
        return False, f"key events the viewer did not hear: {g['missing']}"
    if len(g.get("confusing") or []) > 5:
        return False, f"{len(g['confusing'])} confusing sentences"
    if len(g.get("irrelevant") or []) > 5:
        return False, f"{len(g['irrelevant'])} sentences the story does not need"
    return True, ""


def write_scenes(book, src, plan):
    """Step B: first the SPINE (what must be told), then the narration written sentence by sentence from the spine."""
    min_sc, max_sc, words = plan
    if "author_gender" not in book:
        book["author_gender"] = author_gender(book)
    cast = design_cast(book, src)
    cast_block = cast_prompt(cast)
    spine = None
    for att_ in range(3):
        spine = build_spine(book, src, cast, relax=att_ * 2)
        if spine:
            spine = review_spine(spine, src)
            for k_ in ("title_fa", "author_fa"):
                if not book.get(k_) and spine.get(k_):
                    book[k_] = spine[k_]
                    print(f"Persian {k_[:-3]} from the story spine: {book[k_]}", flush=True)
        if spine:
            break
        time.sleep(5)
    if not spine:
        raise RuntimeError("Could not build the story spine from Gemini")
    n_ev = len(spine["events"])
    author_src = spine["author_en"] or f"(the source does not say when it was published: only say that {book['author_en']} wrote it)"
    spine_json = json.dumps({"logline": spine["logline"], "world_en": spine.get("world_en", ""), "heroes": spine["heroes"],
                             "events": [{k: v for k, v in e.items() if k != "covers"} for e in spine["events"]],
                             "ending_en": spine["ending_en"]}, ensure_ascii=False)
    author_g = {"woman": "the author is a woman", "man": "the author is a man"}.get(book.get("author_gender"),
                                                                                      "(not known: do not say anything that depends on it)")
    use_chunks = os.environ.get("AZIM_ONE_CALL") != "1"      # the story is written event by event (a rosary thread) unless asked otherwise
    for attempt in range(4):
        prompt = f"""You are a gifted Iranian storyteller and radio host. Write the script of a video that summarizes the
novel "{book['title_en']}" by {book['author_en']} for a Persian-speaking audience.

Use ONLY the facts in the SOURCE TEXT below (taken from Wikipedia). Never add a fact, name, date, number, quote or
opinion that is not in the source. The STORY SPINE below was already decided: it lists the main events, in order, each
with its cause. The viewer never read the book and cannot go back: after this video he must know who the heroes are,
what they want, what happens in order and why, and how it ends. You tell the spine event by event and NOTHING else.

SOURCE TEXT:
{src.get('text_write') or src['text']}

STORY SPINE (the events to tell, in this order; "id" is the event number used for the tags):
{spine_json}
AUTHOR SENTENCE SOURCE (for the opening scene only): {author_src}
AUTHOR GENDER (a fact; every word about the author, in the message too, fits it): {author_g}
CENTRAL IDEA (for the wrap-up only): {spine['idea_en'] or '(none)'}
{cast_block}
Return JSON with exactly these keys:
- "characters": a list of the important characters of the story (at most 6), each {{"name": "...", "look_en": "..."}}.
  "name" in English letters exactly as in the source; "look_en" one fixed look sheet of 35 to 55 English words (gender,
  exact age, face, skin tone, eyes, hair, one distinctive feature, usual clothes with colors). If CHARACTERS are given
  above, copy them unchanged. Empty list if there are no characters.
- "scenes": a list of scene objects in EXACTLY this order of "part" ({min_sc} to {max_sc + 2} scenes in all):
    1. ONE scene with part "open": the introduction, 1 or 2 short sentences (14 to 34 words): ONLY the PERSIAN TRANSLATION of the title of the
       novel (the Persian title of the book, always translated, in Persian letters), then its original title in English letters, then the author's
       name in English letters and, only if the AUTHOR SENTENCE SOURCE says so, when it was published. NOTHING about the story: no
       summary, no hook, no situation, no hero, no problem, no teaser and no question about the plot (the story starts only after
       the introduction). Nothing else about the author (no biography), no praise.
    2. NO "heroes" scene and NO summary of any kind: right after the introduction the first "story" scene starts telling the
       first event of the spine (direct narration). Every hero is introduced inside the story, at his or her FIRST appearance.
    3. The scenes with part "story": together they tell EVERY event of the spine, in order. Each scene tells ONE event or two
       closely linked events, 2 to 5 flowing sentences (as many as the event needs, 35 to 75 words), every event with its cause.
    4. TWO scenes (three at most) with part "wrap" = the closing wrap-up. The first one starts with the Persian words
       «در جمع‌بندی». It is NOT a second summary: the viewer has just watched the whole story, so do NOT retell the story,
       its events or its ending again, not even in short and not even in other words (no sentence about what somebody did,
       found, lost, killed, escaped or decided; no past-tense story verbs at all). It is written like this, 4 sentences:
       sentence 1 («در جمع‌بندی، ...»): the one central idea of the book beneath the plot; sentence 2: the message of the
       author to the reader; sentence 3: why it matters (its influence, its readers, how it was received: only facts of the
       SIGNIFICANCE text; when the text has none, the author's idea of what the story warns or teaches); sentence 4: short and
       memorable. In 4 to 6 flowing sentences say: (a) what this book is REALLY about beneath the plot, one
       clear idea (from CENTRAL IDEA and the SIGNIFICANCE text); (b) the MESSAGE of the book to the reader, said as the author's
       message; (c) why it matters: its influence, how it was received or why people still read it (only facts of the
       SIGNIFICANCE text, skip what the text does not support); (d) the very last sentence is short and memorable. At most ONE
       short clause may point to the ending (never a list of events). No new events, no empty praise. In the wrap-up NEVER name a
       hero or any other character of the story and NEVER tell what somebody did: it speaks only about the book (its idea, its
       message, its readers, its influence). The program deletes every wrap-up sentence that names a hero or retells the plot.
       LENGTH AND WORDS: the whole wrap-up is 3 or 4 SHORT sentences, 45 words at most. Every noun in it is a GENERAL noun
       (کتاب, انسان, قدرت, آزادی, علم, ترس, امید, جامعه): never a person, a creature, a place or an object of the plot (no
       «جزیره», «پارک», «دایناسور» in a book about dinosaurs): it is the meaning of the book, not its story.
  Every scene is {{"part": "...", "sentences": [{{"fa": "ONE Persian sentence", "ev": TAG, "need": NEED}}, ...], "source_en": "the English
  sentence of the SOURCE TEXT this scene is based on (copy it, at most 45 words)", "characters_present": [names from
  "characters" that this scene is about or that are visible], "setting_en": "where the picture takes place (place, time,
  light)", "action_en": "exactly what is happening in the picture: who does what", "mood_en": "..."}}.
  The TAG "ev" of EVERY sentence:
    * "open" and "heroes" scenes: the word "intro";
    * "story" scenes: the NUMBER of the spine event that this sentence tells (or the cause that leads into it). Every sentence
      of a story scene carries an event number. A sentence that tells no event of the spine is NOT part of this video: the
      program deletes it. The numbers never go backwards and every event number is used;
    * "wrap" scenes: the word "wrap".
  The NEED of EVERY sentence is a number: 3 = the viewer cannot follow the story without it (an event, its cause, the
  introduction of a hero, a turning point, the ending); 2 = it makes an event or its cause clear (a short link, a place, a
  word of explanation); 1 = it only adds color, mood, description or a detail. Write a sentence with NEED 1 only if you
  cannot do without it; the program deletes the sentences with NEED 1 of the story part.

Rules for the narration:
- Total narration: {words} Persian words. Stay close to the source and the spine; never pad.
- EVENT WEIGHT (the spine gives every event a "weight" from 1 to 5 and a "role_en"): the events with weight 5 and every inciting
  incident, turning point, crisis, climax and the ending are the HEART of the story: tell them fully (3 to 5 sentences with the
  action, its cause and its result), never shorter than the other events. An event with weight 3 or less is told in TWO short
  sentences (never fewer than two, the video must last more than 8 minutes). When the video must stay short, the program cuts the light events first and NEVER touches the heart of the story.
- ONLY WHAT MATTERS: tell the important events of the spine completely and clearly (who, what, why, what follows) and leave
  out everything else, even if the source mentions it: minor characters, side episodes, small details, names that no later
  event needs. A listener must never be confused by a person or a place that does not matter to the story.
  A short summary keeps ONLY the spine: one clear step for every event, in one or two sentences; no names of side people (a
  name is given only to a hero or to a person that a later event needs), no dates and numbers unless the story needs them, no
  description of a place unless the place matters, no second example, no explanation longer than a few words.
  WORLD: when the spine has a "world_en" that is not empty, the first story sentences say it plainly
  in simple words as a part of the narration of the first event, and a hero who is not an ordinary person is called by what he or she is the first time
  (never leave the listener asking "what is this?").
  SENTENCE TEST: before you keep a sentence ask "if I delete it, does the viewer lose a hero, a cause, a turning point, the
  climax or the ending?" If not, do not write it. A sentence that only decorates, repeats, describes a mood or names a side
  person is deleted. Better a complete, clear summary than a padded one, BUT the total must still reach the word count above (never below its lower number).
- NO SURPRISE PEOPLE: a person is named ONLY if he or she is a hero or acts in an event of the spine; the FIRST time a name is
  said (after the heroes scene) the same sentence says who that person is (relation or job: «پدرِ ...»، «خدمتکارِ خانه»); a
  person who is not in the spine is never mentioned, and nobody appears for the first time in the last scenes or the wrap-up.
- CORRECT, FLOWING PERSIAN (a sentence that is broken or in English word order confuses the listener): every sentence is complete
  (subject, object, verb at the end) in natural Persian word order, never a word-for-word translation; each sentence is linked to
  the one before it by a connector (سپس، پس از آن، اما، چون، برای همین، در همان حال) or by its content; one tense (simple past)
  for the whole story; one idea per sentence, short enough to say in one breath.
- THE ENDING ONLY AT THE END (the listener gets confused when it comes early): no sentence before the last story scene tells
  or hints at the final outcome (a death, a marriage, an escape, who did it, how it ends); the last event and its result are told
  ONLY in the last story scene, after everything else.
- THE ESSENCE: the listener must grasp the heart of the book: what the hero wants and what stands in the way. Every event is told
  as a step of this one main line, in plain words of cause and effect; never lose the main line in side facts. What it cost and
  what the story finally shows come only at the end, never before.
- ORDER: tell the events exactly in the order of the spine, ONE straight line from the first event to the last. NEVER jump
  ahead to the ending or to a later event and then come back (no teaser, no hint of the end before the wrap-up); never
  mention a later event before its turn; say «قبل از آن» or «سال‌ها پیش» only when the spine marks a flashback.
- NO FILLER, NO IRRELEVANT SENTENCE: every sentence of the story part is an event of the spine or the cause that links two
  events. Forbidden there: opinions, praise, the author's life, reception, comparisons with other works, background facts,
  descriptions and details that the following events do not need, a person or a place that no event needs.
- NO AMBIGUITY (the listener never read the book and cannot go back): (1) every person is introduced with a few words of role
  («فلانی، دختر ...») at the FIRST mention, and a name that was not introduced is never used; the heroes too are introduced
  inside the story at their first appearance (there is no separate introduction of the heroes); (2) a pronoun («او»، «آن‌ها»، «این») always points to the
  ONE person or group named in the sentence before it; if two people of the same gender are in that sentence, repeat the
  name; (3) say where and when a new situation takes place whenever it changes; (4) explain every special term, title or
  custom in a few words the first time it appears; (5) write the cause with the effect («چون»، «برای همین»، «در نتیجه»)
  instead of only listing events; (6) one scene = one event and all its facts belong to that event.
- CONTINUITY: the first sentence of every scene picks up exactly where the last sentence of the previous scene stopped (same
  person, time or problem) through a connector that shows cause or time («برای همین»، «چند روز بعد»، «در نتیجه»، «اما»،
  «تا این‌که»); never start a scene from nowhere and never jump to a new subject without a bridge. Whenever a person appears
  again after a gap, remind the viewer who he or she is in a few words.
{MEANING_RULE}
{TONE_RULES}
{NAMES_RULE}
- The voice engine can fail on very long noun chains: at most TWO consecutive ezafe links in a noun phrase (never
  "noun of noun of noun of noun"); prefer verbs and clauses over long genitive chains.
- Correct grammar and spelling, proper half-spaces. It will be read aloud: no emojis, no brackets, no abbreviations.
- YEARS: say a year like «هزار و هفتصد و هشتاد» (for 1780), NEVER «هفده صد و هشتاد»: the style of «seventeen hundred» is wrong in Persian.
- NUMBERS: write every number as separate Persian words with spaces and a separate «و» («هفتاد و هفت», «بیست و پنج», «صد و بیست»),
  never as one glued word («هفتادوهفت»), and never with digits.
- Never use English loanwords or words that sound English (for example «پادکست»، «ویدئو»، «آنلاین»، «لایک»،
  «اپلیکیشن»، «استایل»): use the Persian word. Never say the video is a podcast.
- Use everyday words that any listener understands at once. Avoid rare, archaic, heavy literary or Arabic words.
- Do not quote the book at length; paraphrase.

Rules for the visuals:
- Each picture must show EXACTLY what the narration says at that moment (concrete scene, people, objects, action).
- No text, letters, numbers, charts or logos in the pictures. No real celebrities. No scenes copied from films."""
        data = None
        if attempt == 0 and not use_chunks:
            try:
                data = gemini_json(prompt, minutes=15, models=WRITE_MODELS)
            except GeminiBlocked as e:
                print(f"The one-call script was blocked ({e}): it is written event by event from the spine.", flush=True)
                use_chunks = True
        if data is None:
            try:
                try:
                    data = write_scenes_chunked(book, src, spine, cast, words, author_src, author_g, soft=1 + min(attempt, 1))
                except GeminiBlocked as e:
                    print(f"The event-by-event writer was blocked ({e}): the events are told in softer words.", flush=True)
                    data = write_scenes_chunked(book, src, spine, cast, words, author_src, author_g, soft=2)
            except GeminiQuotaExhausted:
                raise
            except GeminiBlocked:
                raise
            except Exception as e:  # noqa: BLE001
                print(f"Event-by-event script attempt {attempt + 1} failed: {e}", flush=True)
                time.sleep(5)
                continue
        data["style_key"] = "storybook"
        data["art_style_en"] = FIXED_STYLE                # one fixed style for every video
        print("Picture style: storybook (fixed)", flush=True)
        if cast:                                          # the fixed, designed cast replaces the robot's own sheets
            data["characters"] = cast["characters"]
            data["era_en"] = cast["era_en"]
            data["locations"] = cast.get("locations") or []
        try:
            hi_words = int(re.findall(r"\d+", words)[-1]) if re.findall(r"\d+", words) else None
            scenes, problems = tagged_to_scenes(data.get("scenes"), n_ev, strict=attempt < 3,
                                                max_words=int(hi_words * 1.2) if hi_words else None,
                                                protected=protected_events(spine),
                                                open_text=open_line(book))
        except Exception as e:  # noqa: BLE001
            scenes, problems = [], [f"unreadable script: {e}"]
        if cast:
            okn = {c["name"] for c in cast["characters"]}
            for s in scenes:
                s["characters_present"] = [n for n in s["characters_present"] if n in okn]
        for s in scenes:                                   # fields that the picture planner needs
            first = next((e for e in spine["events"] if e["id"] in (s.get("ev_ids") or [])), None)
            s["setting_en"] = s["setting_en"] or (first["where_en"] if first else "") or "the main place of the story"
            s["action_en"] = s["action_en"] or (first["what_en"] if first else "") or "the main hero in the key situation"
        n_w = sum(len(str(s_.get("narration_fa") or "").split()) for s_ in scenes)
        if n_w < int(MIN_FINAL_WORDS * 0.9) and not problems:
            problems = [f"the narration has only {n_w} words: a video must last more than 8 minutes"]
        ok = (len(scenes) >= 6 and not problems and len(scenes) <= max_sc + 4 and has_wrapup(scenes)
              and data.get("art_style_en"))
        if ok:
            data["scenes"] = scenes
            data.setdefault("characters", [])
            data["outline"] = spine["events"]
            data["subjects"] = spine.get("subjects", [])
            data["spine"] = spine
            try:
                data = remove_spoilers(data, spine)       # the opening never tells the ending
                data = plain_sense_pass(data, spine)      # plain, concrete, supported sentences
            except (GeminiBlocked, GeminiQuotaExhausted):
                pass
            data["polished"] = False
            if DRAFT_SAVER.get("fn"):                # the draft is saved now: if the Gemini quota ends in a later step, the next run continues from here
                try:
                    DRAFT_SAVER["fn"](data)
                except Exception as e:  # noqa: BLE001
                    print("Draft not saved:", e, flush=True)
            return polish_script(data, book, src)
        print(f"Script attempt {attempt + 1} rejected: {problems or 'too few or too many scenes / no wrap-up'}", flush=True)
        time.sleep(5)
    raise RuntimeError("Could not get a valid script (spine and closing wrap-up) from Gemini")


_RETELL_VERBS = re.compile(r"(کشت|فرار کرد|گرفتار شد|حمله کرد|پیدا کرد|رفت|دید|گفت|شد\b|کرد\b|برگشت|مرد\b|ماند)")


def scrub_wrap(data, spine):
    """Free check in code (no Gemini call): a sentence of the closing wrap-up that names a hero of the story or that mostly
    repeats the words of the story is a second retelling: it is deleted (the first wrap-up sentence with «جمع‌بندی» stays).
    Nothing is deleted when fewer than two wrap-up sentences would remain."""
    names = set()
    for h in (spine or {}).get("heroes", []):
        for tok in re.findall(r"[A-Za-z][A-Za-z'’-]{2,}", str((h or {}).get("name") or "")):
            names.add(tok.lower())

    def toks(t):
        return {w for w in re.findall(r"[\u0600-\u06FF]{5,}", DIAC.sub("", t))}
    story = set()
    for sc in data["scenes"]:
        if sc["part"] == "story":
            story |= toks(sc["narration_fa"])
    plan, kept_total, removed = [], 0, 0
    first, carry = True, False
    for sc in data["scenes"]:
        if sc["part"] != "wrap":
            continue
        keep = []
        for sent in split_sentences(sc["narration_fa"]):
            low = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z'’-]{2,}", sent)}
            tk = toks(sent)
            retell = bool(low & names) or (len(tk) >= 3 and len(tk & story) / len(tk) >= 0.3) \
                or bool(_RETELL_VERBS.search(DIAC.sub("", sent)) and len(tk & story) >= 1) or len(tk & story) >= 4
            if retell:
                removed += 1
                if first and "جمعبندی" in _norm_wrap(sent):
                    carry = True                      # the marker «در جمع‌بندی» moves to the next sentence that stays
            else:
                if carry:
                    sent = "در جمع‌بندی، " + sent.lstrip()
                    carry = False
                keep.append(sent)
            first = False
        plan.append((sc, keep))
        kept_total += len(keep)
    if removed and kept_total >= 2:
        scenes = []
        for sc in data["scenes"]:
            if sc["part"] != "wrap":
                scenes.append(sc)
                continue
            keep = next(k for s_, k in plan if s_ is sc)
            if keep:
                sc["narration_fa"] = " ".join(keep)
                scenes.append(sc)
        if sum(1 for s_ in scenes if s_["part"] == "wrap") >= 1 and has_wrapup(scenes):
            data["scenes"] = scenes
            print(f"Wrap-up check: {removed} sentence(s) that retold the story or named a hero were deleted.", flush=True)
    return cap_wrap(data)


ANALYSIS_WORDS = int(os.environ.get("AZIM_ANALYSIS_WORDS") or 80)


CHANNEL_THEME = "کلاسیک‌های جهان و درس‌هایشان برای امروز"
# Four different shapes for the hook question and the order of the analysis (YouTube: no two videos from one template).
# The shape follows from the title, so it is the same when a run is repeated.
ANALYSIS_SHAPES = [
    ("a question about the central idea of the book",
     "the author and his or her time, then the meaning of the book, then the lesson for today"),
    ("a question that begins with what the hero (or a person like the hero) would do, WITHOUT naming the hero",
     "the meaning of the book first, then the author and his or her time, then the lesson for today"),
    ("a question about a contrast or a surprise inside the book's idea",
     "the lesson for today first, then the meaning of the book, then the author and his or her time"),
    ("a question that speaks to the viewer's own life and the theme of the book",
     "why people still read it first, then the meaning of the book, then the author, then the lesson for today"),
]


HOOK_INTRO = "می‌خواهیم به چرایی این سوال برسیم که:"      # user rule (Dec 19, 2026): intro sentence + PAUSE + the question + PAUSE
HOOK_PAUSE_MID = 0.8       # silence between the intro sentence and the question (about 1 s with the natural pause; user, Dec 29, 2026)
HOOK_PAUSE_END = 0.8       # silence after the question, before the story starts


def hook_parts(text):
    """(intro, question, title line) of an opening paragraph that holds the first question of the story, else None."""
    q, title_line = split_open(text)
    return (HOOK_INTRO, q, title_line) if q else None


def add_hook_pause(wav, text):
    """The voice of the opening paragraph: intro sentence, PAUSE, the question, PAUSE, then the title line. Returns the voice to use."""
    parts = hook_parts(text)
    if not parts:
        return wav
    wav = Path(wav)
    pieces = [p for p in parts if p]
    cuts = split_by_silence(wav, [len(p) for p in pieces], [0.4] * (len(pieces) - 1) + [0.0],
                            min_gap=0.5, min_sil=0.12, window_min=1.0, win_frac=0.15)
    if len(cuts) != len(pieces):
        return wav
    pauses = (HOOK_PAUSE_MID, HOOK_PAUSE_END)
    quiet = silences(wav, 0.12)
    segs, start = [], 0.0
    for k, (_, mid) in enumerate(cuts[:-1]):
        # cut only inside a REAL silence (never in the middle of a word) and make the whole pause about 1 second
        real = [(a_, b_) for a_, b_ in quiet if a_ - 0.05 <= mid <= b_ + 0.05]
        if real:
            a_, b_ = real[0]
            segs.append((start, min(a_ + 0.1, mid), pauses[k]))
            start = max(b_ - 0.1, mid)
    if not segs:
        return wav
    segs.append((start, cuts[-1][1], 0.0))
    out = wav.with_name(wav.stem + "_hk.wav")
    fc, labels = [], ""
    for k, (a_, b_, pause) in enumerate(segs):
        fc.append(f"[0:a]atrim=start={a_:.3f}:end={b_:.3f},asetpts=PTS-STARTPTS,aresample=24000,aformat=channel_layouts=mono[v{k}]")
        labels += f"[v{k}]"
        if pause:
            fc.append(f"anullsrc=r=24000:cl=mono:d={pause:.2f}[s{k}]")
            labels += f"[s{k}]"
    fc.append(f"{labels}concat=n={labels.count('[')}:v=0:a=1[out]")
    sh(["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav), "-filter_complex", ";".join(fc), "-map", "[out]", str(out)])
    return out if out.exists() and probe_duration(out) > 1.0 else wav


def analysis_shape(title):
    return ANALYSIS_SHAPES[sum(ord(c) for c in str(title)) % len(ANALYSIS_SHAPES)]


def add_analysis(script, book, src):
    """YouTube value: after the story comes ONE analysis part (author background, what the book means, what it teaches), written from the
    Wikipedia text only (themes, reception, author), plus a curiosity question as the very first words of the video (never a hint of the plot).
    ONE Gemini call. Any failure leaves the script as it is (the video is just a little shorter)."""
    if script.get("analysis_done"):
        return script
    spine = script.get("spine") or {}
    hook_kind, order_ = analysis_shape(book["title_en"])
    quotes_ = [q for q in (src.get("quotes") or []) if q]
    angle_ = str(src.get("angle") or "").strip()
    extra_ = ""
    if quotes_:
        extra_ += ("\nBOOK QUOTES (exact words from the book's own public-domain text; you may use AT MOST TWO of them, each translated "
                   "freely into Persian and introduced with «در کتاب می‌خوانیم»; no other quote at all):\n- " + "\n- ".join(quotes_))
    if angle_:
        extra_ += ("\nSPECIAL ANGLE of this book (build the analysis around it, in your own words; it is what makes this video different "
                   "from every other summary): " + angle_)
    prompt = f"""You are a gifted Iranian storyteller making a long YouTube video about the novel "{book['title_en']}" by {book['author_en']}.
The channel is about "{CHANNEL_THEME}".
The story itself is already told. Write the ANALYSIS part that follows it, in natural flowing Persian, only with facts of the SOURCE TEXT
(never add a fact, name, date, quote or number that is not there; when the source does not say something, leave it out).
Cover these points in THIS order: {order_}:
- who the author was and what in his or her life or time shaped this book (only if the source says it),
- what the book is really about (its themes and meaning), what it meant when it appeared and why people still read it,
- what a viewer can take from it for his or her own life today (one honest lesson, not a lecture).
At most {ANALYSIS_WORDS} Persian words in 4 to 5 short sentences (this part must stay very short), plain concrete words, simple past or present, numbers as Persian words, no English letters, no digits, no filler,
no repetition of the story events. Also write "hook": a Persian curiosity question about the idea of the book made of 2 or 3 short sentences (20 to 40 words in all;
the first sets up the dilemma, the last one ends with «؟») that makes people want to watch, WITHOUT telling any event, name of a hero or the ending. The hook is {hook_kind}.
Also write "title_q": one very short Persian curiosity question for the YouTube title (4 to 8 words, ends with «؟», no plot event,
no name, no digits, no English letters).
Return JSON: {{"analysis": ["sentence", ...], "hook": "...", "title_q": "..."}}

AUTHOR NOTES: {spine.get('author_en') or ''}{extra_}
SOURCE TEXT:
{str(src.get('text') or '')[:12000]}"""
    try:
        d = gemini_json(prompt, minutes=8, models=WRITE_MODELS)
    except GeminiQuotaExhausted:
        raise
    except Exception as e:  # noqa: BLE001
        print(f"Analysis part skipped: {str(e)[:100]}", flush=True)
        return script
    sents = [" ".join(str(x).split()) for x in (d.get("analysis") or []) if str(x).strip()] if isinstance(d, dict) else []
    sents = [fix_numbers(x) for x in sents if not re.search(r"[A-Za-z0-9]", x)]
    if len(sents) < 3:
        print(f"Analysis part skipped: only {len(sents)} usable sentences.", flush=True)
        return script
    scenes = script["scenes"]
    at = next((i for i, x in enumerate(scenes) if x.get("part") == "wrap"), len(scenes))
    new = []
    for k in range(0, len(sents), 4):
        t = " ".join(sents[k:k + 4])
        new.append({"part": "analysis", "narration_fa": t, "spoken_fa": t, "source_en": "", "characters_present": []})
    scenes[at:at] = new
    hook = " ".join(str((d or {}).get("hook") or "").split())
    op = next((x for x in scenes if x.get("part") == "open"), None)
    if op is not None and hook and hook.endswith(("؟", "?")) and not re.search(r"[A-Za-z0-9]", hook):
        op["narration_fa"] = make_open(hook, op["narration_fa"])      # question first (the voice adds the pauses), then title and author
        op["spoken_fa"] = op["narration_fa"]
    script["analysis_done"] = True
    title_q = " ".join(str((d or {}).get("title_q") or "").split())
    if title_q.endswith(("؟", "?")) and not re.search(r"[A-Za-z0-9۰-۹]", title_q):
        script["title_q"] = title_q
    if hook and hook.endswith(("؟", "?")) and not re.search(r"[A-Za-z0-9]", hook):
        script["hook"] = hook
    script["visual_version"] = 0              # the new paragraphs get their pictures planned
    print(f"Analysis part added: {len(sents)} sentences in {len(new)} paragraphs; hook: {hook[:60]}", flush=True)
    return script


def cap_wrap(data, max_words=60):
    """The closing wrap-up is SHORT: whole sentences are kept until 60 words are reached (the first one, with
    «در جمع‌بندی», always stays), the rest is dropped."""
    left, first = max_words, True
    scenes = []
    for sc in data["scenes"]:
        if sc["part"] != "wrap":
            scenes.append(sc)
            continue
        kept = []
        for sent in split_sentences(sc["narration_fa"]):
            w = len(sent.split())
            if kept and left - w < 0:
                break
            if not kept and not first and left <= 0:
                break
            kept.append(sent)
            left -= w
        first = False
        if kept:
            sc["narration_fa"] = " ".join(kept)
            scenes.append(sc)
    if has_wrapup(scenes):
        data["scenes"] = scenes
    return data


def letters_only(s):
    """Only the letters/digits of a text, without diacritics, half-spaces, spaces and punctuation."""
    s = DIAC.sub("", s).replace("\u200c", "").replace("ي", "ی").replace("ك", "ک")
    return re.sub(r"[\W_]+", "", s, flags=re.UNICODE).lower()


def valid_spoken(txt, plain):
    """The voice-only text must contain exactly the same words as the narration (only diacritics and
    punctuation may differ), no stray English words and no digits."""
    if not txt or bad_latin(txt) or DIGITS.search(txt):
        return False
    return letters_only(txt) == letters_only(plain)


def sentence_table(scenes):
    """Every sentence of the narration with an id «scene.sentence» (for example 3.1)."""
    rows = []
    for i, s in enumerate(scenes):
        for k, t in enumerate(split_sentences(s["narration_fa"])):
            rows.append({"id": f"{i}.{k}", "i": i, "k": k, "fa": t})
    return rows


_LINK_START = re.compile(
    r"^[«\"“\s]*(?:و\s|چون|زیرا|اما|ولی|پس\b|سپس|بعد\b|بعدها|آنگاه|ناگهان|همان|همین|این\b|آن\b|او\b|وی\b|آنها|آن‌ها|"
    r"در همین|در این|در آن|با این|با آن|برای همین|به همین|به این|به آن|به او|برای او|برای آن|از آن|از این|در نتیجه|تا اینکه|تا این‌که|"
    r"اکنون|حالا|همچنین|هنوز|سرانجام|در پایان|وقتی|هنگامی|پس از|بعد از|قبل از|پیش از|کمی بعد|اندکی بعد|هرچند|اگرچه|"
    r"یک روز|روزی|شبی|فردا|دیگر|بدین|بدان|اینجا|آنجا|هیچ|همه|هر دو|هر کدام|نتیجه|به‌زودی|به زودی|در عوض|در حالی|با وجود|"
    r"به‌جای|به جای|از همان|از همین|تنها|فقط|حتی|هم\b)")


def unlinked_sentences(scenes, max_total=8):
    """The rosary-thread rule, checked in CODE (no Gemini call): in a story paragraph of 3 or more sentences, a sentence that does
    not begin with a connector (because, but, then, after that...), a pronoun that points back, or the name that the sentence
    before it was about, does not follow from the one before it. A paragraph where fewer than 40 percent of the sentences are
    linked gets its unlinked sentences (at most 3 per paragraph) reported as [(id, text)]."""
    out = []
    for i, sc in enumerate(scenes):
        if sc.get("part") != "story":
            continue
        sents = split_sentences(sc["narration_fa"])
        if len(sents) < 3:
            continue
        linked = [True]                                              # the first sentence of a paragraph opens it
        for k in range(1, len(sents)):
            t = sents[k]
            first = t.split()[0] if t.split() else ""
            prev_names = set(re.findall(r"[A-Za-z][A-Za-z'’-]{2,}", sents[k - 1]))
            ok = bool(_LINK_START.match(t)) or (bool(re.match(r"[A-Za-z]", first)) and re.sub(r"[^A-Za-z'’-]", "", first) in prev_names)
            linked.append(ok)
        if sum(linked[1:]) / max(1, len(linked) - 1) < 0.8:
            out += [(f"{i}.{k}", sents[k]) for k in range(1, len(sents)) if not linked[k]][:3]
    return out[:max_total]


_PERS = "\u0600-\u06FF"


def _pw(stems, suffix=True):
    """A Persian WORD (not a piece of a longer word: «مشغول» is not «غول», «قفسه» is not «قفس»)."""
    return rf"(?<![{_PERS}])(?:{stems})" + (r"(?:ها|های|ی|ای|ان|هایی)?" if suffix else "") + rf"(?![{_PERS}])"


_ROLE_FA = re.compile(_pw(r"پسر|دختر|مرد|زن|پیر|پیرمرد|پیرزن|جوان|نوجوان|کودک|معلم|پزشک|دکتر|سرباز|ناخدا|ملوان|ماهیگیر|کشاورز|تاجر|نویسنده|"
                          r"شاهزاده|پادشاه|ملکه|خدمتکار|همسر|شوهر|برادر|خواهر|پدر|مادر|دوست|همسایه|قاضی|وکیل|کشیش|استاد|شاگرد|دانشجو|کارگر|"
                          r"افسر|مأمور|پلیس|بازرس|دزد|قاتل|ساله|دایی|عمو|عمه|خاله|نوه|فرزند|بانو|کارآگاه|شاعر|نقاش|هنرمند|منشی|پرستار|"
                          r"راهب|گدا|برده|ارباب|رئیس|مدیر|ثروتمند|فقیر|کاپیتان|فرمانده|سرهنگ|ژنرال|خانم|آقا|عاشق|دانشمند|محقق|جاسوس|مسافر|"
                          r"جادوگر|ساحره|افسونگر|فرمانروا|حاکم|امپراتور|سلطان|امیر|وزیر|شیر|ببر|مترسک|هیولا|اژدها|پری|غول|دیو|روح|شبح|خدا|الهه|"
                          r"نگهبان|فرستاده|راهنما|جنگجو|شوالیه|پیشخدمت|مهمان|غریبه|موجود|حیوان|سگ|اسب|گربه"))


def unintroduced_characters(data, max_n=4):
    """Free check in code: the FIRST sentence in which a character's name appears must tell who he or she is (a word for age, job or
    relation, in that sentence or the one before). Returns [(sentence id, name)]."""
    rows = sentence_table(data["scenes"])
    out = []
    for c in (data.get("characters") or [])[:8]:
        if not isinstance(c, dict) or not c.get("name"):
            continue
        first = (re.findall(r"[A-Za-z][A-Za-z'’\-]{2,}", c["name"]) or [""])[0]
        if not first:
            continue
        rx = re.compile(rf"(?<![A-Za-z]){re.escape(first)}(?![A-Za-z])")
        for k, r in enumerate(rows):
            if data["scenes"][r["i"]].get("part") == "author":
                continue
            if rx.search(r["fa"]):
                prev = rows[k - 1]["fa"] if k and rows[k - 1]["i"] == r["i"] else ""
                t = DIAC.sub("", r["fa"] + " " + prev).replace("\u200c", " ")
                if not _ROLE_FA.search(t):
                    out.append((r["id"], c["name"]))
                break
    return out[:max_n]


def uncovered_events(data):
    """Free check in code: a key event of the spine that no paragraph of the narration is written for (ids)."""
    evs = [e["id"] for e in ((data.get("spine") or {}).get("events") or []) if isinstance(e, dict) and "id" in e and not e.get("flashback")]
    covered = {x for sc in data["scenes"] for x in (sc.get("ev_ids") or [])}
    return [e for e in evs if e not in covered][:3]


GATE_MODELS = {"m": None}      # set for the SECOND viewer test: another model first, so it does not repeat the blind spots of the first


def second_opinion(script, book, src):
    """A second, independent viewer test (user's plan, Dec 18, 2026) with the other strong model first, BEFORE any picture is drawn:
    what it finds confusing is repaired in the text while it costs nothing but a few Gemini calls. The analysis part is added after it."""
    if script.get("second_opinion"):
        return script
    order = list(WRITE_MODELS)
    GATE_MODELS["m"] = order[1:2] + order[:1] + order[2:]
    before = " ".join(x.get("narration_fa", "") for x in script["scenes"])
    try:
        script = recheck_story(script, book, src)
    except GeminiQuotaExhausted:
        raise
    except Exception as e:  # noqa: BLE001
        print(f"Second viewer test skipped: {str(e)[:100]}", flush=True)
        return script
    finally:
        GATE_MODELS["m"] = None
    script["second_opinion"] = True
    if " ".join(x.get("narration_fa", "") for x in script["scenes"]) != before:
        script["visual_version"] = 0                # the pictures are planned (once) after the analysis part is added
        print("Second viewer test: the text was repaired.", flush=True)
    return script


def ensure_wrap_marker(scenes):
    """The wrap-up keeps the words «در جمع‌بندی». When an earlier rewrite dropped them, every later repair and review was refused
    by the safety check, so the words are put back before those steps (Dec 24, 2026)."""
    if scenes and not has_wrapup(scenes):
        wrap = next((x for x in scenes[-3:] if x.get("part") == "wrap" and x.get("narration_fa", "").strip()), None)
        if wrap:
            wrap["narration_fa"] = "در جمع‌بندی، " + wrap["narration_fa"].lstrip()
            if wrap.get("spoken_fa"):
                wrap["spoken_fa"] = "در جمع‌بندی، " + wrap["spoken_fa"].lstrip()
    return scenes


def story_gate(data, book, src, round_=1):
    """Step C (1 to 4 Gemini calls): a viewer who NEVER read the book hears ONLY the narration, retells the story and says
    after which sentence he got lost, which sentences do not belong to the story and which key event he did not hear.
    The repair works on single sentences (replace / delete / insert after), so everything that was fine stays exactly as
    it is. Any trouble keeps the narration as it is."""
    scenes = ensure_wrap_marker(data["scenes"])
    rows = sentence_table(scenes)
    spine = data.get("spine") or {}
    ev_list = [{"id": e["id"], "event": e["what_en"]} for e in (spine.get("events") or [])]
    shown = [{"id": r["id"], "fa": r["fa"]} for r in rows]
    prompt = f"""You are a viewer who has NEVER read the novel "{book['title_en']}". You only heard this narration of a video
(numbered sentences, in order). Answer ONLY from the narration, never from your own knowledge of the book.

Narration: {json.dumps(shown, ensure_ascii=False)}

Return JSON with exactly these keys, in this order:
- "retelling": 6 to 14 short English sentences: the whole story as YOU understood it from the narration alone (who the hero
  is, what he or she wants, what happens one after the other and why, how it ends). Write it first, from the narration only.
  Where you could not follow, write "UNCLEAR: ..." instead of guessing.
- "confusing": the sentences after which you were lost: [{{"id": "3.1", "problem": "short English"}}]. Typical problems: a person
  who is used without being introduced (who is this?), a pronoun that could mean two people, an unexplained term, title or
  custom, a new place or time that was not announced, a sentence that does not follow from the one before it, a result
  without its cause. Empty list if none.
- "illogical": the sentences that make no sense or sound silly when taken literally in the world of this story (a thing that
  does what only a person can do, such as a ship that «commits suicide»; a metaphor, a personification or an idiom translated
  word for word), each {{"id": "3.1", "meaning_en": "what the author most likely meant, in plain words"}}. Empty list if none.
- "wrap_retells": the ids of sentences of the closing wrap-up (the part after «در جمع‌بندی») that RETELL events of the story
  again instead of saying what the book means, its message and why it matters; each {{"id": "9.0"}}. Empty list if none.
- "irrelevant": ids of sentences that tell nothing the story needs (the removal test: without them the chain of cause and
  effect stays complete): praise, trivia, background, the author's life, a detail that no later event needs, a repeated
  point, a description of a place or a mood, the name of a side person, a second example of something already shown, and EVERY sentence that says again (in the same or other words) what an earlier sentence already said.
  Be strict: when in doubt, list it. Empty list if none.
- "order_problems": ids of sentences that tell something BEFORE the thing that causes it, or whose time order contradicts the
  rest (a later event or the ending told too early, a jump ahead and then back again, an earlier event told after a later
  one). Empty list if the story runs in one straight line.
- "spoilers": ids of sentences of the OPENING and HEROES parts (the first scenes) that tell or hint at something that happens LATER in the story (the ending, a death, a result, who wins or loses, how it ends); each {{"id": "0.1"}}. Empty list if none. The opening may only describe the situation at the START.
- "relations_unclear": pairs of important characters (hero, partner, rival, family, helper) whose RELATION the narration never says (who is whose
  wife, son, enemy, servant, teacher...), so the viewer cannot follow why they act as they do; each {{"id": "3.1" (the first sentence where they
  act together), "pair": "A and B"}}. Empty list if every relation is clear.
- "unexplained": every character, being or group (also one that is only TALKED about, for example a wizard or a ruler the hero wants to meet)
  for which the narration never tells WHO or WHAT it is, why it is part of the story or how it is related to the hero; each
  {{"id": "3.1" (the id of the FIRST sentence that mentions it), "name": "its name"}}. Empty list if every one is clear.
- "missing_events": ids (numbers) of those key events of this list that you did NOT clearly hear in the narration:
  {json.dumps(ev_list, ensure_ascii=False)}. Empty list if you heard all of them."""
    try:
        t = gemini_json(prompt, minutes=6, models=GATE_MODELS["m"] or WRITE_MODELS)
        rt_ = t.get("retelling") or []
        retell = [str(x) for x in ([rt_] if isinstance(rt_, str) else rt_)][:14]
        valid = {r["id"]: r for r in rows}
        protect = set()
        for r in rows:
            part = scenes[r["i"]].get("part")
            if part in ("author",) or "جمعبندی" in _norm_wrap(r["fa"]):
                protect.add(r["id"])
        confusing = [{"id": str(g.get("id")), "problem": str(g.get("problem") or "")} for g in (t.get("confusing") or [])
                     if isinstance(g, dict) and str(g.get("id")) in valid][:8]
        for g in (t.get("wrap_retells") or []):
            gid = str(g.get("id") if isinstance(g, dict) else g)
            if gid in valid and gid not in [c["id"] for c in confusing]:
                confusing.append({"id": gid, "problem": "the wrap-up retells the story again: replace it with what the book "
                                                        "means, its message or why it matters (no events); the first wrap-up "
                                                        "sentence keeps the words «در جمع‌بندی» at its start"})
        for g in (t.get("unexplained") or []):
            if isinstance(g, dict) and str(g.get("id")) in valid and str(g.get("id")) not in [c["id"] for c in confusing]:
                confusing.append({"id": str(g.get("id")),
                                  "problem": f"{str(g.get('name') or 'a character')[:40]} is not explained: add ONE short sentence (or a clause) that says who or what it is, "
                                             "what it can do or why it matters, why it is in the story and how it is related to the hero"})
        for g in (t.get("relations_unclear") or []):
            if isinstance(g, dict) and str(g.get("id")) in valid and str(g.get("id")) not in [c["id"] for c in confusing]:
                confusing.append({"id": str(g.get("id")),
                                  "problem": f"the relation of {str(g.get('pair') or 'two characters')[:60]} is never said: add ONE short clause that says how they are related "
                                             "(only from the facts), so the viewer knows why they act toward each other as they do"})
        for g in (t.get("illogical") or []):
            if isinstance(g, dict) and str(g.get("id")) in valid and str(g.get("id")) not in [c["id"] for c in confusing]:
                confusing.append({"id": str(g.get("id")),
                                  "problem": "illogical when read literally; the author probably meant: "
                                             + str(g.get("meaning_en") or "")[:160] + ". Say what REALLY happened"})
        irrelevant = []
        for g in (t.get("irrelevant") or []):
            gid = str(g.get("id") if isinstance(g, dict) else g)
            if gid in valid and gid not in protect and gid not in irrelevant:
                irrelevant.append(gid)
        irrelevant = irrelevant[:8]
        for g in (t.get("order_problems") or []):
            gid = str(g.get("id") if isinstance(g, dict) else g)
            if gid in valid and gid not in protect and gid not in [c["id"] for c in confusing]:
                confusing.append({"id": gid, "problem": "told in the wrong order: fix the order or the bridge"})
        for g in (t.get("spoilers") or []):
            gid = str(g.get("id") if isinstance(g, dict) else g)
            if gid in valid and gid not in protect and gid not in [c["id"] for c in confusing]:
                confusing.append({"id": gid, "problem": "it reveals something that happens later (the ending or a result): replace it with a sentence about the START situation only, with no outcome"})
        for gid, _txt in unlinked_sentences(scenes):          # the rosary-thread rule, found by code
            if gid in valid and gid not in protect and gid not in [c["id"] for c in confusing] and gid not in irrelevant:
                confusing.append({"id": gid, "problem": "it does not follow from the sentence before it: join it with a natural "
                                                        "connector (چون، برای همین، اما، سپس، در نتیجه) or the pronoun that points back"})
        for gid, nm_ in unintroduced_characters(data):          # who is this person? found by code
            if gid in valid and gid not in protect and gid not in [c["id"] for c in confusing] and gid not in irrelevant:
                confusing.append({"id": gid, "problem": f"first mention of {nm_}: add a few words that tell who this person is (age or job and the relation to the hero)"})
        confusing = confusing[:14]
        ev_ids = {e["id"] for e in (spine.get("events") or [])}
        missing = [int(x) for x in (t.get("missing_events") or []) if str(x).lstrip("-").isdigit() and int(x) in ev_ids][:4]
        for e_ in uncovered_events(data):                      # an event without any paragraph: found by code
            if e_ not in missing and len(missing) < 4:
                missing.append(e_)
        print(f"Story gate (round {round_}): confusing={len(confusing)} irrelevant={len(irrelevant)} "
              f"missing_events={missing}", flush=True)
        data["gate_notes"] = {"round": round_, "retelling": retell, "confusing": confusing, "irrelevant": irrelevant, "missing": missing}
        for line in retell[:14]:
            print("  viewer understood:", line[:150], flush=True)
        if not (confusing or irrelevant or missing):
            return data
        miss_txt = [{"id": e["id"], "event": e["what_en"], "because": e["because_en"], "where": e["where_en"]}
                    for e in (spine.get("events") or []) if e["id"] in missing]
        fix = f"""Fix the Persian narration of a video about the novel "{book['title_en']}" by {book['author_en']}.
A viewer who never read the book heard only the narration and found these problems (ids refer to the numbered sentences
below):
- sentences after which he was lost: {json.dumps(confusing, ensure_ascii=False)}
- sentences that do not belong to the main story: {json.dumps(irrelevant)}
- key events that he did not clearly hear: {json.dumps(miss_txt, ensure_ascii=False)}
- parts he could not follow in his retelling: {json.dumps([x for x in retell if x.upper().startswith('UNCLEAR')], ensure_ascii=False)}

SOURCE TEXT (the only truth; use nothing else):
{src['text']}

Narration (numbered sentences): {json.dumps(shown, ensure_ascii=False)}

Return JSON {{"ops": [{{"op": "replace", "id": "3.1", "fa": "..."}}]}} where "op" is one of:
- "replace": rewrite that ONE sentence so that the problem disappears: give the person a few words of role at the first
  mention, name the ONE person a pronoun means, explain the term in a few words, announce the new place or time, add the
  cause («چون»، «برای همین»، «در نتیجه»).
- "delete": remove a sentence that does not belong to the main story (only those listed above; never the only sentence that
  tells a key event). "fa" is "".
- "insert_after": add ONE new sentence after the sentence with this id: the missing link or the missing key event, only
  facts of the SOURCE TEXT, joined to the sentence before it by a connector and leading into the sentence after it.
Rules: at most 10 operations; change as little as possible; every other sentence stays untouched. Every new "fa" is ONE
Persian sentence of 8 to 24 words that continues the story smoothly.
{MEANING_RULE}
{TONE_RULES}
{NAMES_RULE}"""
        out = gemini_json(fix, minutes=8, models=WRITE_MODELS)
        ops = [o for o in (out.get("ops") or []) if isinstance(o, dict)][:10]
        sents = {i: [{"id": r["id"], "fa": r["fa"]} for r in rows if r["i"] == i] for i in range(len(scenes))}
        inserts, replaced, deleted = {}, 0, 0
        for o in ops:
            op, oid = str(o.get("op") or ""), str(o.get("id") or "")
            fa = " ".join(str(o.get("fa") or "").replace("ي", "ی").replace("ك", "ک").split())
            if oid not in valid:
                continue
            i = valid[oid]["i"]
            slot = next((x for x in sents[i] if x["id"] == oid), None)
            if slot is None:
                continue
            if op == "replace" and fa and (oid not in protect or (scenes[i].get("part") == "wrap" and "جمعبندی" in _norm_wrap(fa))):
                slot["fa"] = fa
                replaced += 1
            elif op == "delete" and oid in irrelevant:
                live = [x for x in sents[i] if x.get("fa")]
                if len(live) > 1 and scenes[i].get("part") == "story":
                    slot["fa"] = ""
                    deleted += 1
            elif op == "insert_after" and fa and scenes[i].get("part") != "author" and oid not in inserts:
                inserts[oid] = fa
        new_scenes, added = [], 0
        for i, s in enumerate(scenes):
            parts = []
            for x in sents[i]:
                if x["fa"]:
                    parts.append(x["fa"])
                if x["id"] in inserts:
                    parts.append(inserts[x["id"]])
                    added += 1
            s = dict(s)
            s["narration_fa"] = " ".join(parts)
            new_scenes.append(s)
        words = sum(len(s["narration_fa"].split()) for s in new_scenes)
        before = sum(len(s["narration_fa"].split()) for s in scenes)
        if (all(s["narration_fa"].strip() for s in new_scenes) and has_wrapup(new_scenes)
                and words <= max(MAX_WORDS, before) * 1.15
                and all(len(s["narration_fa"].split()) <= 120 for s in new_scenes)):
            data["scenes"] = new_scenes
            print(f"Story gate repaired the narration: {replaced} replaced, {added} added, {deleted} deleted "
                  f"({before} -> {words} words).", flush=True)
            if round_ < 2 and (replaced or added or deleted):         # a second look: did the repair fix everything?
                return story_gate(data, book, src, round_ + 1)
        else:
            print("Story gate: the repair was not safe (length or wrap-up): kept the original narration.", flush=True)
    except (GeminiBlocked, GeminiQuotaExhausted):
        raise
    except Exception as e:  # noqa: BLE001
        print("Story gate skipped:", e, flush=True)
        if (data.get("gate_notes") or {}).get("round"):          # the viewer test ran; only the repair failed
            data["gate_notes"]["repair_failed"] = str(e)[:120]
        else:
            data["gate_notes"] = {"skipped": str(e)[:200]}
    return data


def story_report(script, book):
    """A short report to check the story in one minute: every key event of the plan with the sentences that tell it, whether the
    order runs straight, the viewer test and every sentence that does not connect to the one before. Written into
    azim_voice_report.txt (the workflow already uploads it)."""
    lines = ["", "=== STORY REPORT / گزارش داستان ===", f"Book: {book['title_en']}"]
    try:
        scenes = script.get("scenes") or []
        events = {e["id"]: e for e in ((script.get("spine") or {}).get("events") or [])}
        seen, back = [], []
        for i, sc in enumerate(scenes):
            if sc.get("part") != "story":
                continue
            for ev in (sc.get("ev_ids") or []):
                if seen and ev < max(seen):
                    back.append(f"scene {i}: event {ev} comes after event {max(seen)}")
                seen.append(ev)
        lines.append(f"CHECK RUNS WAITED: {script.get('story_defers', 0)} of {MAX_DEFERS}")
        lines.append("ORDER: " + ("every event is told in the order of the plan." if not back else "BACKWARDS STEP(S): " + "; ".join(back[:6])))
        for i, sc in enumerate(scenes):
            evs = ", ".join(f"#{e}: {str((events.get(e) or {}).get('what_en') or '')[:90]}" for e in (sc.get("ev_ids") or []))
            lines.append(f"[{i}] ({sc.get('part')}) {evs}")
            lines.append("    " + str(sc.get("narration_fa") or ""))
        un = unlinked_sentences(scenes, 20)
        lines.append(f"NOT CONNECTED to the sentence before ({len(un)}): " + " | ".join(f"{g}: {t[:60]}" for g, t in un) if un else
                     "CONNECTIONS: every story paragraph flows (no sentence without a link found).")
        g = script.get("gate_notes") or {}
        if g.get("skipped"):
            lines.append("VIEWER TEST: SKIPPED (" + g["skipped"] + ") - this narration was NOT checked by the viewer test.")
        elif g:
            lines.append(f"VIEWER TEST (last round {g.get('round')}): confusing={len(g.get('confusing') or [])}, "
                         f"irrelevant={len(g.get('irrelevant') or [])}, missing events={g.get('missing')}")
            for x in (g.get("retelling") or [])[:14]:
                lines.append("  viewer understood: " + str(x)[:160])
            for c in (g.get("confusing") or [])[:14]:
                lines.append(f"  confusing {c.get('id')}: {str(c.get('problem'))[:110]}")
        else:
            lines.append("VIEWER TEST: not run for this script.")
    except Exception as e:  # noqa: BLE001
        lines.append(f"(report could not be completed: {e})")
    return "\n".join(lines) + "\n"


def review_script(data, book, src):
    """Step C (ONE Gemini call): fact check + wording/tone polish + the voice-only text with FULL diacritics.
    "narration_fa" is the subtitle; "spoken_fa" is only read by the voice. If the call fails or a text does not
    pass the strict word-for-word check, the original narration is used for that paragraph."""
    scenes = ensure_wrap_marker(data["scenes"])
    items = [{"i": i, "narration_fa": s["narration_fa"]} for i, s in enumerate(scenes)]
    prompt = f"""You are, at the same time, a strict fact checker, a senior Persian (Iranian) editor and a pronunciation
editor for a text-to-speech voice.

SOURCE TEXT (the only truth):
{src['text']}

Below are Persian narration paragraphs, in order, of a video about the novel "{book['title_en']}". A voice reads them
aloud. For EACH paragraph return two texts.

A) "narration_fa" (also shown as the subtitle)
1. FACTS: keep only what the SOURCE TEXT supports. Remove or fix every fact, name, date, number, quote or interpretation
   that is not in the source, every wrong fact, and every sentence that is filler without information. If nothing
   supported remains, return "" for both texts of that paragraph.
   MEANING: a sentence that is illogical when read literally, or a word-for-word translation that says something different
   from what the author meant, is rewritten with the REAL meaning in natural Persian (this is the one case where you may
   change the wording of a sentence). Follow this rule:
{MEANING_RULE}
   Do not remove a sentence that tells a main event, a turning point, the introduction of a hero, the author sentence, the
   ending or the wrap-up. A sentence about a minor detail or a side person that no main event needs may be removed (never
   leave a hole in the chain of cause and effect).
1b. NO REPEATS: a sentence that says again what an earlier sentence (in this paragraph or in the two paragraphs before it) already
   said, with the same facts in other words, is deleted (the only case where you delete a sentence for style). ACCURACY: the order of
   events, who does what to whom, who is whose relative, every cause and every result must be exactly as in the SOURCE TEXT; a
   sentence that swaps people, causes or the order, or says something the source does not say, is corrected.
2. WORDING: keep exactly the same sentences in the same order (do not merge, split or add a sentence and delete none except the repeats of 1b); only fix
   grammar, word choice, spelling and half-spaces, a literal translation (MEANING above), and make the connectors between the sentences natural. Do NOT add new
   facts. Keep the order and the number of paragraphs. Keep names in English (Latin) letters exactly as they are.
   {TONE_RULES}
   Keep the length and the number of sentences of every paragraph; at most TWO consecutive ezafe links in a noun phrase; numbers as words, no
   digits (a number is written as separate words: «هفتاد و هفت», never «هفتادوهفت»), no emojis, no brackets, no abbreviations, no English word except names; simple everyday words. A paragraph that
   contains «جمع‌بندی» must keep that word and stay a clear, useful conclusion.

B) "spoken_fa" (read by the voice only, never shown): the SAME final text as "narration_fa", written with FULL
diacritics so the voice cannot misread it:
1. Exactly the same words in the same order. You may only ADD vowel marks and voice punctuation (commas for breath, «…»
   for suspense, «!» or «؟» where the meaning asks). Do not add, remove, reorder or reword any word.
2. Put the correct vowel marks (فتحه، کسره، ضمه، تشدید، تنوین) on EVERY Persian word, as it is pronounced in standard
   Iranian Persian: «وَ» for "and", «اِز/اَز» as pronounced, ezafe with kasra («کِتابِ»), «کِه», «بِه», «اِین», «اَست»,
   «می‌خواهَد», «شُد», «گُفت», «نَه» and so on. Use the common Iranian pronunciation when a word has two readings.
   Keep half-spaces.
3. Keep every English (Latin) name exactly as in narration_fa, without any mark.

The novel is "{book['title_en']}" by {book['author_en']}.
Also return "names": an object that maps EACH English name used in your texts to its Persian phonetic spelling with vowel
marks (used only if the English voice is not available), for example {{"Holden Caulfield": "هُلدِن کالفیلد"}}. ONE name has ONE
spelling in the whole video (the same first name is spelled the same way inside every longer name). A German name that ends in
«-ich» ends with the sound «ش» (Friedrich = «فِریدْریش»), never «خ», «چ» or «ک».
Return JSON {{"results": [{{"i": 0, "narration_fa": "...", "spoken_fa": "..."}}, ...], "names": {{...}}}}, one item per
paragraph, in order.
Paragraphs: {json.dumps(items, ensure_ascii=False)}"""
    for s in scenes:
        s["spoken_fa"] = s["narration_fa"]
    try:
        out = gemini_json(prompt, minutes=10, models=WRITE_MODELS)
        res = out["results"]
        by_i = {int(r["i"]): r for r in res}
        originals = [dict(s) for s in scenes]
        keep = []
        edited = dropped = spoken_ok = 0
        for i, s in enumerate(scenes):
            r = by_i.get(i)
            if not r or not isinstance(r.get("narration_fa"), str):
                keep.append(s)
                continue
            txt = " ".join(r["narration_fa"].replace("ي", "ی").replace("ك", "ک").split())
            if not txt:
                dropped += 1
                continue
            if txt != s["narration_fa"]:
                edited += 1
            s["narration_fa"] = txt
            sp = " ".join(str(r.get("spoken_fa", "")).replace("ي", "ی").replace("ك", "ک").split())
            if valid_spoken(sp, txt):
                s["spoken_fa"] = sp
                spoken_ok += 1
            else:
                s["spoken_fa"] = txt
            keep.append(s)
        if len(keep) >= 5 and has_wrapup(keep):
            data["scenes"] = keep
            names = out.get("names") or {}
            data["names"] = {str(k): str(v) for k, v in names.items()
                             if isinstance(names, dict) and str(k).strip() and str(v).strip()}
            print(f"Review: {edited} paragraph(s) edited, {dropped} dropped, diacritized voice text ready for "
                  f"{spoken_ok}/{len(keep)}, {len(data['names'])} name(s).", flush=True)
        else:
            data["scenes"] = originals
            print("Review would remove too much or the wrap-up: kept the original narration.", flush=True)
    except (GeminiBlocked, GeminiQuotaExhausted):
        raise
    except Exception as e:  # noqa: BLE001
        print("Review skipped:", e, flush=True)
    return data


LATIN = re.compile(r"[A-Za-z]")
DIGITS = re.compile(r"[0-9\u06f0-\u06f9]")

# English names inside the Persian text (people, places, the novel and the author): capitalized words, with small
# connecting words (of, the, in, de, van...) allowed between them: "The Catcher in the Rye", "J. D. Salinger".
_NAME_WORD = r"[A-Z][A-Za-z'’\-]*\.?"
_NAME_JOIN = (r"(?:\s+(?:of|the|in|on|and|de|del|della|di|da|du|la|le|van|von|der|den|el|al|bin|ibn|ben|y))*\s+")
NAME_RUN = re.compile(rf"{_NAME_WORD}(?:{_NAME_JOIN}{_NAME_WORD})*")


# Animals and things are NEVER names: a capitalized «Shark» used to pass as a name, was written in English and was read in English.
KIN_FA = ((r"grandfather|grandpa|grampa|granpa|gramps", "پدربزرگ"), (r"grandmother|grandma|granma|granny|gran", "مادربزرگ"),
          (r"mama|mommy|mom|ma", "مادر"), (r"papa|daddy|dad|pa", "پدر"))
COMMON_EN_FA = ((r"sharks", "کوسه‌ها"), (r"shark", "کوسه"), (r"marlins", "ماهی‌های مارلین"), (r"marlin", "ماهی مارلین"),
                (r"dolphins", "دلفین‌ها"), (r"dolphin", "دلفین"), (r"harpoons", "نیزه‌ها"), (r"harpoon", "نیزه"),
                (r"skiffs", "قایق‌ها"), (r"skiff", "قایق"), (r"fishermen", "ماهیگیران"), (r"fisherman", "ماهیگیر"))


def fix_common_english(text, book=None):
    """Free fix in code: the common English words above become Persian. The title of the novel and the name of its author are kept."""
    t = str(text or "")
    keep = [str((book or {}).get(k_) or "") for k_ in ("title_en", "author_en")]
    masks = {}
    for n_, k_ in enumerate(keep):
        if k_ and k_ in t:
            tok = f"\u0001{n_}\u0001"
            masks[tok] = k_
            t = t.replace(k_, tok)
    for en_, fa_ in COMMON_EN_FA + KIN_FA:
        t = re.sub(rf"(?<![A-Za-z])(?:{en_})(?![A-Za-z])", fa_, t, flags=re.I)
    t = re.sub(r"(?<![\u0600-\u06FF])گرن[\u200c ]?(?:د[\u200c ]?)?پا(?![\u0600-\u06FF])", "پدربزرگ", t)     # «گرن‌پا» -> پدربزرگ
    t = re.sub(r"(?<![\u0600-\u06FF])گرن[\u200c ]?(?:د[\u200c ]?)?ما(?![\u0600-\u06FF])", "مادربزرگ", t)    # «گرن‌ما» -> مادربزرگ
    for tok, k_ in masks.items():
        t = t.replace(tok, k_)
    return t


def bad_latin(text):
    """True if the text has English letters outside names (names are allowed)."""
    return bool(LATIN.search(NAME_RUN.sub(" ", text)))


def strip_bad_latin(text):
    out, pos = [], 0
    for m in NAME_RUN.finditer(text):
        out.append(re.sub(r"[A-Za-z][A-Za-z'’\-]*", "", text[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(re.sub(r"[A-Za-z][A-Za-z'’\-]*", "", text[pos:]))
    return " ".join("".join(out).split())


def split_names(text):
    """[(is_english_name, piece), ...] in order."""
    out, pos = [], 0
    for m in NAME_RUN.finditer(text):
        if m.start() > pos:
            out.append((False, text[pos:m.start()]))
        out.append((True, m.group(0)))
        pos = m.end()
    if pos < len(text):
        out.append((False, text[pos:]))
    return out


def _sanitize_core(data, book):
    """English letters are allowed ONLY for names; digits are never allowed (the voice reads them badly)."""
    scenes = data["scenes"]
    for sc in scenes:
        sc["narration_fa"] = sc["narration_fa"].replace("ي", "ی").replace("ك", "ک")

    def bad(i):
        t = scenes[i]["narration_fa"]
        return bool(bad_latin(t) or DIGITS.search(t))

    for attempt in range(2):
        idx = [i for i in range(len(scenes)) if bad(i)]
        if not idx:
            return data
        print(f"Narration check: {len(idx)} scene(s) contain English words or digits, fixing (try {attempt + 1}).",
              flush=True)
        items = [{"i": i, "narration_fa": scenes[i]["narration_fa"]} for i in idx]
        prompt = f"""Fix these Persian narration paragraphs of a video about the novel "{book['title_en']}".
A voice will read them aloud. English (Latin) letters are allowed ONLY for names of people, places, the novel and its
author. Replace every other English word with Persian, and write every digit as Persian words. Keep the same meaning,
order and length. Keep the word «جمع‌بندی» if it is in a paragraph. Use everyday words every listener understands.
Return JSON: {{"fixed": [{{"i": 0, "narration_fa": "..."}}, ...]}}
Paragraphs: {json.dumps(items, ensure_ascii=False)}"""
        try:
            fixed = gemini_json(prompt, minutes=5, models=CHEAP_MODELS)["fixed"]
            for f in fixed:
                i = int(f["i"])
                txt = f.get("narration_fa", "").strip()
                if i in idx and txt:
                    scenes[i]["narration_fa"] = txt.replace("ي", "ی").replace("ك", "ک")
        except (GeminiBlocked, GeminiQuotaExhausted):
            raise
        except Exception as e:  # noqa: BLE001
            print("Narration fix skipped:", e, flush=True)
    # last resort: drop what is still an English word outside a name, so the voice never reads English by mistake
    for i in range(len(scenes)):
        if bad_latin(scenes[i]["narration_fa"]):
            scenes[i]["narration_fa"] = strip_bad_latin(scenes[i]["narration_fa"])
            print(f"Scene {i}: removed leftover English words.", flush=True)
    return data



_NAME_TITLES = set(_TITLE_WORDS) | {"baron", "duke", "duchess", "emperor", "empress", "padishah", "reverend", "general", "colonel", "major",
                                    "lieutenant", "sergeant", "professor", "sister", "brother", "don", "herr", "frau", "archduke", "tsar", "czar",
                                    "sheikh", "pastor", "doctor", "judge", "inspector", "constable", "officer", "chief", "madam", "mistress"}
_NAME_JOINERS = {"of", "the", "in", "on", "and", "de", "del", "della", "di", "da", "du", "la", "le", "van", "von", "der", "den", "el", "al", "bin", "ibn", "ben", "y"}


def _name_tokens(text):
    return re.findall(r"[A-Za-z][A-Za-z'’\-]*", str(text or ""))


def _core_tokens(text):
    return [t for t in _name_tokens(text) if t.lower() not in _NAME_TITLES and t.lower() not in _NAME_JOINERS]


def short_name_map(chars):
    """{full name: short name} for every person whose name has several parts: the FIRST name (titles and family names dropped); when two people
    would get the same short name, the last name of the later one is used instead."""
    full = []
    for c in chars or []:
        if not isinstance(c, dict) or c.get("nonhuman"):
            continue
        nm = " ".join(str(c.get("name") or "").split())
        if re.search(r"[A-Za-z]", nm) and len(_name_tokens(nm)) >= 2 and nm not in full:
            full.append(nm)
    out, used = {}, set()
    firsts = [(_core_tokens(n) or _name_tokens(n))[0] for n in full]
    for nm, first in zip(full, firsts):
        core = _core_tokens(nm) or _name_tokens(nm)
        short = first
        if short.lower() in used or firsts.count(first) > 1 and short.lower() in used:
            short = core[-1]
        used.add(short.lower())
        if short != nm:
            out[nm] = short
    return out


def shorten_names(data, book):
    """Free fix in code: a person with a name of several parts (title, first, middle, family name) is called by ONE short name in every sentence
    (the narration AND the voice text), so the listener never meets a long confusing name. The title and the author of the book stay complete."""
    chars = data.get("characters") or []
    smap = short_name_map(chars)
    if not smap:
        return data
    protect = [str(book.get(k_) or "") for k_ in ("title_en", "author_en") if book.get(k_)]
    tok_owner = {}
    for nm in smap:
        for t in set(x.lower() for x in _core_tokens(nm)):
            tok_owner.setdefault(t, set()).add(nm)

    def fix(text):
        text = str(text or "")
        masks = {}
        for n_, k_ in enumerate(protect):
            if k_ and k_ in text:
                tok = f"\u0001{n_}\u0001"
                masks[tok] = k_
                text = text.replace(k_, tok)

        def one(m):
            run = m.group(0)
            toks = _name_tokens(run)
            core = [t for t in toks if t.lower() not in _NAME_TITLES and t.lower() not in _NAME_JOINERS]
            if not core:
                return run
            owners = None
            for t in core:
                o = tok_owner.get(t.lower())
                if not o:
                    return run
                owners = set(o) if owners is None else owners & o
                if not owners:
                    return run
            if len(owners) != 1:
                return run
            nm = next(iter(owners))
            if len(core) == 1 and len(toks) == 1 and core[0].lower() != _core_tokens(nm)[0].lower():
                return smap[nm]       # a family name alone that belongs to ONE person: his short name
            if len(core) == 1 and len(toks) == 1:
                return run            # the first name alone is already short
            return smap[nm]

        text = NAME_RUN.sub(one, text)
        for tok, k_ in masks.items():
            text = text.replace(tok, k_)
        return text

    n_changed = 0
    for sc in data.get("scenes") or []:
        for k_ in ("narration_fa", "spoken_fa"):
            if sc.get(k_):
                new = fix(sc[k_])
                if new != sc[k_]:
                    sc[k_] = new
                    n_changed += 1
    if n_changed:
        print(f"Short names: {n_changed} text(s) changed ({', '.join(f'{a} -> {b}' for a, b in list(smap.items())[:6])}).", flush=True)
    return data


_SCAR_RX = re.compile(r"(?:\b(?:with|and|has|having|bearing)\s+)?(?:\b(?:an?|his|her)\s+)?(?:[a-z-]+\s+){0,2}\bscar(?:s|red)?\b"
                      r"(?:\s+(?:across|on|over|along|above|below|near|under|down|through)\s+(?:his\s+|her\s+|the\s+|one\s+)?(?:[a-z-]+\s+){0,2}"
                      r"(?:cheek|brow|eyebrow|eye|face|forehead|chin|lip|nose|jaw|temple|neck|hand|arm))?", re.I)


def unique_scars(chars):
    """Free fix in code: a face scar belongs to ONE person (the first of the cast that has one): every other sheet loses it, so no two people
    share the same mark on the face."""
    seen = False
    for c in chars or []:
        if not isinstance(c, dict):
            continue
        has = any(re.search(r"\bscar", str(c.get(k_) or ""), re.I) for k_ in ("look_en", "key_en", "tag_en"))
        if not has:
            continue
        if not seen:
            seen = True
            continue
        for k_ in ("look_en", "key_en", "tag_en"):
            if c.get(k_):
                c[k_] = re.sub(r"\s{2,}", " ", re.sub(r",\s*,", ",", _SCAR_RX.sub("", str(c[k_])))).strip(" ,")
    return chars


def sanitize_narration(data, book):
    for s_ in data["scenes"]:
        s_["narration_fa"] = fix_common_english(s_["narration_fa"], book)       # «Shark» -> «کوسه» before anything else
    data = shorten_names(data, book)                                          # one short name per person, in the text and the voice text
    before = [s["narration_fa"].replace("ي", "ی").replace("ك", "ک") for s in data["scenes"]]
    data = _sanitize_core(data, book)
    for s in data["scenes"]:
        s["narration_fa"] = fix_numbers(s["narration_fa"])
    for s, b in zip(data["scenes"], before):
        if s["narration_fa"] != b or not s.get("spoken_fa"):
            s["spoken_fa"] = s["narration_fa"]       # the narration changed: the old voice text no longer fits
    return data


CAST_SCENE = False   # OFF: the image model cannot guarantee that a face stays the same, so no portrait scene is shown


def add_cast_scene(data):
    """Right after the first paragraph: every important character is introduced by name and his or her face is shown
    (one portrait per sentence)."""
    chars = {c.get("name"): c for c in data.get("characters", []) if isinstance(c, dict) and c.get("name")}
    cast = []
    for c in data.get("cast") or []:
        if isinstance(c, dict) and c.get("name") in chars and str(c.get("sentence_fa", "")).strip():
            cast.append((c["name"], " ".join(str(c["sentence_fa"]).split())))
    cast = cast[:5]
    if len(cast) < 2 or len(data["scenes"]) < 3:
        return data
    data["scenes"].insert(1, {
        "narration_fa": " ".join(t for _, t in cast), "spoken_fa": " ".join(t for _, t in cast),
        "source_en": "", "characters_present": [n for n, _ in cast],
        "setting_en": "portraits of the main characters", "action_en": "portraits of the main characters",
        "mood_en": "calm curiosity", "cast_names": [n for n, _ in cast]})
    return data


def cast_visual(chars, name):
    look = next((c["look_en"] for c in chars if isinstance(c, dict) and c.get("name") == name), "")
    return {"visual_en": "Close-up face portrait of this character, head and shoulders, looking at the viewer with a "
                         "calm expression, simple plain background.",
            "characters_present": [name]}


_THING_LEXICON = [
    (_pw(r"دایناسور|تی\W?رکس|تیرانوزور|ولوسیراپتور|راپتور|براکیوسور|تری\W?سراتوپس|استگوسور"),
     "a huge dinosaur, much taller than the people, scaly green-brown skin, a big head with a wide mouth and strong legs, its whole body visible", ("dinosaur", "raptor", "rex")),
    (_pw("اژدها|اژدر"), "a huge dragon with wings, scales and a long neck, its whole body visible", ("dragon",)),
    (_pw("گرگ"), "a large gray wolf, alert and powerful, its whole body visible", ("wolf",)),
    (_pw("ببر|پلنگ"), "a big striped tiger, powerful and alert, its whole body visible", ("tiger", "leopard")),
    (_pw("خرس"), "a huge brown bear on its hind legs, its whole body visible", ("bear",)),
    (_pw("کوسه"), "a big gray shark with a pointed snout, tall dorsal fin and crescent tail, swimming in the water, whole body visible", ("shark",)),
    (_pw(r"اختاپوس|هشت\W?پا"), "a giant octopus with a big round soft head, two large eyes and eight long curling tentacles with suckers, no fins, no teeth, clearly an octopus and never a shark, whole body visible", ("octopus", "tentacle")),
    (_pw(r"سگ|توله\W?سگ|سگ\W?ها"), "a real dog on four legs with fur, a dog's snout, ears and a tail, a dog's head (not a monster), whole body visible", ("dog", "hound", "puppy")),
    (_pw("مارلین|ماهی بزرگ|ماهی غول\\W?پیکر|ماهی عظیم|ماهی غول"), "a giant marlin with a long sharp bill, tall dorsal fin and slim silver body, leaping from the water beside the boat", ("marlin",)),
    (_pw("نهنگ"), "a gigantic whale, its whole body visible", ("whale",)),
    (_pw("هیولا|غول"), "a gigantic monster, much taller than the people, its whole body visible", ("monster", "giant")),
    (_pw("قفس"), "a strong metal cage with thick bars, big and clearly visible", ("cage",)),
    (_pw("حصار|نرده|فنس"), "a tall fence with strong posts and wire, clearly visible", ("fence",)),
    (_pw("جیپ"), "an open off-road jeep, clearly visible", ("jeep",)),
    (_pw("سفینه|فضاپیما"), "a large spaceship with metal walls and lights, clearly visible", ("spaceship", "ship")),
    (_pw("ربات"), "a metal robot with clear arms and legs, clearly visible", ("robot",)),
    (_pw("عقاب|شاهین"), "a big eagle with wide wings, clearly visible", ("eagle", "hawk")),
    (_pw("اسب"), "real horses with four legs, hooves, long faces and flowing manes, whole animal bodies (animals, never people), calm and wise", ("horse",)),
    (_pw("کالسکه|درشکه|گاری|ارابه|عرابه|فایتون"), "a horse-drawn carriage with two strong harnessed horses in front of it, both whole horses clearly visible with four legs each, the wheels turning on the road", ("horse",)),
    (rf"(?<![{_PERS}])(?:مار|افعی)(?:ها)?(?![{_PERS}])", "a long snake, clearly visible", ("snake",)),
    (_pw("کشتی بزرگ|ناو", False), "a large ship on the water, clearly visible", ("ship",)),
    (_pw("کشتی(?!\\s*(?:گرفت|گیر|بگیر))"), "a big wooden sailing ship with a high hull, tall masts and sails, whole ship visible (a ship, not a small boat)", ("ship",)),
]


_EVENT_LEXICON = [
    (_pw("حمله"), ("attack", "charg", "lung", "pounc"), "the huge creature lunges toward the running people with its mouth wide open"),
    (_pw("تعقیب|دنبال کرد|شکار"), ("chase", "chasing", "hunt", "pursu"), "a creature chases the fleeing people through the place"),
    (_pw("فرار|گریخت"), ("flee", "fleeing", "run", "escap"), "the people run away in fear"),
    (_pw("قفس|گیر افتاد|گرفتار|به دام"), ("trap", "cage", "bars", "caught"), "a person is trapped behind strong bars and cannot get out"),
    (_pw(r"حلق\s*آویز|به\s*دار\s*آویخت|دار\s*زد|خود\s*را\s*آویخت"), ("rope", "noose", "toppled chair"),
     "a thick rope hangs empty from a ceiling beam above a toppled wooden chair in a dim quiet room; nobody hangs from it and "
     "no body is shown anywhere"),
    (_pw(r"کشته|جان\s*باخت|درگذشت|فوت\s*کرد|به\s*قتل\s*رسید|خودکشی"), ("grief", "mourn", "candle", "bowed", "kill", "murder", "stab", "sinking", "falling", "victim"),
     "the people who loved the lost person stand with bowed heads and tears of grief beside a small table with a lit candle "
     "and a single white flower; nobody lies on the ground and no body is shown anywhere"),
    (_pw("سقوط|پرت شد"), ("fall", "fell"), "a person falls through the air"),
    (_pw("انفجار"), ("explo", "blast"), "a big explosion with smoke and fire"),
    (_pw("طوفان|باران شدید"), ("storm", "heavy rain"), "a heavy storm with rain and wind"),
]


_SEA_STRONG = re.compile(_pw("دریا|اقیانوس|قایق|پارو|کوسه|مارلین|بادبان|موج|خلیج|گلف\\W?استریم"))
_SEA_WEAK = re.compile(_pw("ماهی|ماهیگیر|قلاب|طعمه|نیزه|ریسمان|طناب|صید"))
_SHORE_FA = re.compile(_pw("ساحل|بندر|کلبه|روستا|شهر|کافه|ماسه|شن|خانه|اسکله|کنار آب|پناهگاه|سرپناه|پناه\\W?گاه|آلونک|کپر|غار"))
SEA_STORY = {"on": False}        # set in main(): the whole narration is about the sea (a boat, fishing)


_SEA_EXTRA = re.compile(_pw("امواج|دریایی|دریائی|دریانورد|کشتی(?!\\s*(?:گرفت|گیر|بگیر))|عرشه|ناخدا|ملوان|لنگر"))
_VOYAGE = re.compile(r"(?:سوار\s+(?:یک\s+|آن\s+|این\s+)?(?:کشتی|قایق)|با\s+(?:یک\s+|آن\s+|این\s+)?(?:کشتی|قایق)|(?:راهی|عازم)\s+(?:سفر\s+)?(?:دریا|اقیانوس)|به\s+(?:دریا|اقیانوس)\s+(?:رفت|زد|راه|سفر)|سفر\s+دریایی|سفر\s+دریائی|دریانوردی)")
_SHIP_FA = re.compile(_pw("کشتی(?!\\s*(?:گرفت|گیر|بگیر))|ناخدا|ملوان|عرشه|دریانورد"))


def sea_story_of(scenes):
    """True when the narration speaks of the sea (boat, oars, sharks...) at least 4 times: a sea story."""
    t = DIAC.sub("", " ".join(str(x.get("narration_fa") or "") for x in scenes)).replace("\u200c", " ")
    return len(_SEA_STRONG.findall(t)) >= 4


def vessel_of(scenes):
    """'ship' when the whole narration speaks more of ships (کشتی، ناخدا، ملوان، عرشه) than of boats (قایق، پارو), otherwise 'boat'."""
    t = DIAC.sub("", " ".join(str(x.get("narration_fa") or "") for x in scenes)).replace("\u200c", " ")
    return "ship" if len(_SHIPWORD_FA.findall(t)) > len(_BOAT_FA.findall(t)) else "boat"


_RIVER_FA = re.compile(r"(?<![\u0600-\u06FF])(?:رودخانه|جویبار|نهر|دریاچه|برکه|چشمه|(?<![\u200c])(?<!می )(?<!نمی )رود)(?![\u0600-\u06FF])")
_SEAWORD_FA = re.compile(_pw("دریا|اقیانوس|کوسه|مارلین|کشتی|ناخدا|ملوان|عرشه|دریانورد|بادبان|خلیج|امواج|نهنگ"))


def is_river(t):
    """The sentence is about a river or a lake (not the sea)."""
    return bool(_RIVER_FA.search(t)) and not _SEAWORD_FA.search(t)


def at_sea(t):
    """This picture is a picture AT SEA: its sentence names the sea / a boat / a sea creature (a fish word counts only in a sea story),
    and it does not say that the people are on the shore or in a village."""
    if is_river(t):
        return False            # a river is not the sea: no shark, no sea creature, no open sea
    if _SHORE_FA.search(t) and not re.search(_pw("قایق|پارو|بادبان|کوسه|مارلین"), t) and not _VOYAGE.search(t):
        return False
    return bool(_SEA_STRONG.search(t) or _SEA_EXTRA.search(t) or _VOYAGE.search(t)
                or (SEA_STORY["on"] and _SEA_WEAK.search(t)))


_SEA_EVENTS = [
    (_pw("حمله|هجوم|بلعید|گاز گرفت|دندان"), ("shark", "lunge", "snap"),
     "a gray shark rises from the water beside the skiff and lunges at the fish tied to the boat while the fisherman strikes at it with a harpoon"),
    (_pw("جنگ|نبرد|مبارزه|کوبید|ضربه"), ("harpoon", "club", "fight", "strike", "hit"),
     "the fisherman in the skiff fights the shark in the water beside the boat with a harpoon and a club"),
    (_pw("نیزه|کشت|کشتن"), ("harpoon", "thrust", "spear"),
     "the fisherman in the skiff thrusts a long harpoon down into the giant fish beside the boat, no blood"),
    (_pw("قلاب|طعمه|صید|شکار|گیر کرد|ریسمان"), ("line", "hook", "pull", "leap"),
     "the fisherman in the skiff pulls a tight fishing line while a giant fish leaps from the water beside the boat"),
    (_pw("پارو"), ("row", "oar"), "the fisherman rows his small skiff with two oars on the open sea"),
]

SEA_PLACE = "Open sea, water and sky only, no shore; people sit INSIDE a small wooden skiff, whole boat visible, never on the water."
SEA_CREATURE = ("Sharks and fish swim IN the water outside the hull (never inside the boat or on the deck, never in the sky); "
                "a shark never has a man's face.")
SEA_STYLE = "Thin pencil wave lines, bare white sky, a pencil sketch not a photo."
_SHORE_EN = re.compile(r"\b(?:(?:the|a|an|his|her|their)\s+)?(?:shore|beach|harbou?r|dock|pier|quay|village|hut|shack|town|sand(?:y)?|cliffs?|cafe|caf[eé]|terrace|lighthouse)\b", re.I)
_SEA_CREATURE_EN = re.compile(r"\b(?:shark|sharks|marlin|fish|dolphin|whale|swordfish)\b", re.I)


SEA_PLACE_BOAT = "Open sea, water and sky only, no shore; people sit INSIDE a wooden boat, whole boat visible, never on the water."
SEA_PLACE_SHIP = ("Open sea, water and sky only, no shore; people stand ON the deck of a big wooden sailing ship with a high hull, "
                  "tall masts, rigging and full sails, whole ship visible, never on the water.")
_BOAT_EN = re.compile(r"\b(?:(?:small|little|tiny|wooden|old|rowing|fishing|row)\s+)*(?:boats?|skiffs?|dinghy|dinghies|rowboats?|canoes?)\b", re.I)
_BOAT_FA = re.compile(_pw("قایق|پارو|زورق"))
_SHARK_IN_VESSEL = re.compile(r"(\bsharks?\s+(?:swims?|swimming|lies|lying|is|are|thrashes|thrashing|flops?|lunges?|snaps?))\s+(?:inside|in|on|into)\s+(?:the\s+|a\s+|his\s+)?"
                              r"(?:sailing ship|boat|skiff|ship|deck|hull)\b", re.I)
_SHIPWORD_FA = re.compile(_pw("کشتی(?!\\s*(?:گرفت|گیر|بگیر))|ناخدا|ملوان|عرشه|دریانورد|کاپیتان"))
SEA_VOYAGE = " The vessel is far out at sea; no shore, harbor or dock in the picture."
_SHIP_EN = re.compile(r"\b(?:ship|ships|deck|captain|sailor|sailors|crew|mast|masts|galleon|schooner|frigate|brig|steamer|liner|sails?)\b", re.I)
_ON_WATER_EN = re.compile(r"\b(?:walks?|walking|stands?|standing|runs?|running|strides?|striding|steps?|stepping|treads?|treading|dances?|dancing|floats?|floating)\s+"
                          r"(?:right\s+|calmly\s+|alone\s+|boldly\s+)?(?:on|upon|across|over|atop)\s+(?:the\s+|a\s+)?"
                          r"(?:(?:crashing|huge|rolling|towering|stormy|raging|dark|giant|great|rough|churning)\s+)*(?:waves?|water|sea|ocean|surface|swells?)\b", re.I)


_ON_SHORE_EN = re.compile(r"\s+(?:on|at|by|near|along|beside|beyond)\s+(?:the\s+|a\s+|his\s+|her\s+)?(?:shore|beach|harbou?r(?:\s+dock)?|dock|pier|quay|quayside|sand)\b", re.I)
_SHORE_HOUSES_EN = re.compile(r"\b(?:houses?|cottages?|buildings?|rooftops?|villages?|towns?|lighthouse|harbou?r|dock|pier|quay|beach|shore)\b", re.I)


def _content_idx(parts):
    """Index of the first sentence that is more than a shot name («Medium-wide shot.»): the MAIN sentence of the picture text."""
    for i_, p_ in enumerate(parts):
        if len(p_.split()) > 5:
            return i_
    return 0


def _aboard(text, phrase):
    """«stands on the beach at the dock» -> «stands on the deck of the ship»: the first shore place becomes the vessel, the others are removed,
    and later sentences about the shore or houses are dropped."""
    text = re.sub(r",?\s*(?:with\s+|and\s+)?(?:(?:the|a|an|some|rows? of|village|town|harbou?r|small|white|stone|wooden|distant)\s+)*"
                  r"(?:houses?|cottages?|buildings?|rooftops?)\b[^.;]*", "", str(text or ""), flags=re.I)
    out, n = _ON_SHORE_EN.subn(" " + phrase, str(text or ""), count=1)
    if n:
        out = _ON_SHORE_EN.sub("", out)
    parts = re.split(r"(?<=[.;])\s+", out)
    c_ = _content_idx(parts)
    return " ".join(p for i, p in enumerate(parts) if i <= c_ or not _SHORE_HOUSES_EN.search(p)).replace("..", ".").replace("..", ".")


_LAND_PLACE_EN = re.compile(r"\b(?:room|yard|garden|castle|palace|house|hall|kitchen|library|court(?:room|yard)?|stable|inn|forest|jungle|mountains?|valley|farm|field|orchard|church|prison|cell)\b", re.I)


def sea_fix(sc, beat_text):
    """Free check in code: a picture whose sentence is AT SEA is drawn at sea (not on the shore), the people are INSIDE a boat or ON the
    deck of a ship (never standing or walking on the water or the waves), a person who goes to sea by ship is aboard it (not on the
    shore), sea creatures stay IN the water (never in the sky), and a shark never merges with a man's face."""
    t = DIAC.sub("", str(beat_text or "")).replace("\u200c", " ")
    if not at_sea(t):
        return sc
    txt0 = " ".join(str(sc.get(k_) or "") for k_ in ("visual_en", "event_en"))
    where = txt0 + " " + str(sc.get("location") or "")
    if _LAND_PLACE_EN.search(where) and not _WATER14_EN.search(where) and not _SHORE_EN.search(where):
        return sc            # «she was sent back to the ship» told over a picture of a yard: the yard stays
    ship = bool(_SHIP_FA.search(t) or _SHIP_EN.search(txt0))
    if not ship and SEA_STORY.get("vessel") == "ship" and not _BOAT_FA.search(t):
        ship = True          # a story told with a SHIP: a beat that only says «sea» is drawn with the ship, never with a boat
    boat_phrase = "stands braced on the deck of the ship" if ship else "sits braced inside the boat"
    voyage = bool(_VOYAGE.search(t))
    for k_ in ("visual_en", "event_en", "setting_en", "action_en", "gentle_en"):
        v_ = str(sc.get(k_) or "")
        if voyage:           # a person who sails away is aboard the vessel: «on the beach / at the dock» becomes «on the deck», other shore sentences go
            v_ = _aboard(v_, "on the deck of the ship" if ship else "inside the boat")
        v_ = _SHORE_EN.sub("open water", v_)
        if ship:             # «ship» in the text of the story is never drawn as a boat
            v_ = _BOAT_EN.sub("sailing ship", v_)
            v_ = re.sub(r"\b(sits?|sitting|stands?|standing|crouch\w*|kneel\w*)\s+(?:inside|in)\s+(?:the\s+|a\s+)?sailing ship", r"\1 on the deck of the sailing ship", v_, flags=re.I)
        v_ = _SHARK_IN_VESSEL.sub(r"\1 in the water beside the hull", v_)       # a shark is never inside the boat
        sc[k_] = " ".join(_ON_WATER_EN.sub(boat_phrase, v_).split())
    sc["must_show"] = [(_BOAT_EN.sub("sailing ship", str(x)) if ship else str(x)) for x in
                       [_ON_WATER_EN.sub(boat_phrase, str(x)) for x in (sc.get("must_show") or []) if not _SHORE_EN.search(str(x))]]
    if ship:
        sc["creatures_en"] = [_BOAT_EN.sub("sailing ship", str(x)) for x in (sc.get("creatures_en") or [])]
    people = bool(sc.get("characters_present") or sc.get("others")) or bool(re.search(r"\b(?:man|fisherman|boy|person|people|he|she)\b", str(sc.get("visual_en") or ""), re.I))
    txt = " ".join(str(sc.get(k_) or "") for k_ in ("visual_en", "event_en")) + " " + " ".join(map(str, sc.get("creatures_en") or []))
    if ship:
        place = SEA_PLACE_SHIP
    elif SEA_STORY["on"] or _SEA_WEAK.search(t):
        place = SEA_PLACE
    else:
        place = SEA_PLACE_BOAT
    if voyage:
        place += SEA_VOYAGE
    pre = [place if people else "Open sea, water and sky only, no shore."]
    if _SEA_CREATURE_EN.search(txt):
        pre.append(SEA_CREATURE)
    pre.append(SEA_STYLE)
    sc["sea_en"] = " ".join(pre)                 # build_prompt puts it BEFORE the picture text, where the length limit never cuts it
    if str(sc.get("gentle_en") or "").strip():
        sc["gentle_en"] = (pre[0] + " " + sc["gentle_en"]).strip()
    return sc


_CANE_SCENE_RX = re.compile(r"(?:,\s*|\s+)?(?:and\s+|with\s+|holding\s+|leaning on\s+|carrying\s+|using\s+|gripping\s+|supported by\s+)?"
                            r"(?:an?\s+|his\s+|her\s+|their\s+|two\s+|the\s+)?(?:[\w-]+\s+){0,2}?(?:walking canes?|walking sticks?|canes?)\b", re.I)
_SHELTER_FA = re.compile(_pw("پناهگاه|سرپناه|پناه\\W?گاه|آلونک|کپر"))
_VESSEL_EN = re.compile(r"\b(?:(?:broken|wrecked|old|small|wooden|half-sunk|capsized)\s+)*(?:boats?|ships?|skiffs?|wrecks?|shipwrecks?|hulls?|rafts?)\b", re.I)
_ANIMALS_FA = ((r"اسب", "horses"), (r"الاغ|خر", "donkeys"), (r"سگ", "dogs"), (r"گربه", "cats"), (r"گاو", "cows"), (r"خوک", "pigs"),
               (r"گوسفند", "sheep"), (r"میمون", "monkeys"), (r"روباه", "foxes"), (r"خرگوش", "rabbits"), (r"شتر", "camels"))
ANIMAL_EN_RX = re.compile(r"\b(?:horses?|stallions?|mares?|donkeys?|dogs?|cats?|cows?|oxen|pigs?|sheep|monkeys?|apes?|foxes|fox|rabbits?|camels?|"
                          r"sharks?|fish|marlin|whales?|dolphins?|wolf|wolves|bears?|tigers?|lions?|snakes?|eagles?|birds?|owls?|deer|elephants?)\b", re.I)
_ONE_LEG_RX = re.compile(r"one[- ]legged|one leg\b|peg[- ]leg|wooden leg|missing (?:a |his |one )?leg|lost (?:a |his |one )?leg|amputee", re.I)
_OLD_FA = re.compile(_pw("پیر|پیری|پیرمرد|پیرزن|پیران|سالخورده|سالخوردگان|کهنسال|سالمند|سالمندان|فرتوت", False))


def cane_in_source():
    return bool(re.search(r"\b(?:cane|canes|walking stick|crutch|crutches)\b", SRC_LOWER.get("t", "")))


_CANE_CLAUSE_RX = re.compile(r"\s*(?:and\s+)?(?:(?:an?|the|two|his|her|their)\s+)?(?:[\w-]+\s+){0,2}?(?:walking canes?|walking sticks?|canes?)\b", re.I)


def strip_canes_text(v):
    """A clause that starts with the cane («two canes lean on the wall») goes away completely; a cane inside another clause is cut out."""
    parts = re.split(r"(?<=[.;])\s+", str(v or ""))
    out = []
    for part in parts:
        if _CANE_CLAUSE_RX.match(part):
            continue
        out.append(_CANE_SCENE_RX.sub("", part))
    return " ".join(" ".join(out).split()).strip(" ,;")


# ----- Dec 6, 2026: more free guards in code for mistakes that were seen again (every one has a self-test below)
_OCTO_FA = re.compile(_pw(r"اختاپوس|هشت\W?پا"))
_SHARK_EN = re.compile(r"\b(?:sharks?|great white sharks?)\b", re.I)
_MONSTERISH_EN = re.compile(r"\b(?:(?:huge|giant|gigantic|dark|terrifying|fearsome|horrible|monstrous|dangerous)\s+)*(?:monsters?|beasts?|creatures?|fiends?)\b", re.I)
_ANIMAL_WORD_FA = re.compile(_pw(r"حیوان|جانور|درنده|وحشی|حیوانات|جانوران"))
_REAL_ANIMAL_RX = re.compile(r"dog|hound|wolf|horse|bear|lion|tiger|cat\b|fox|rat\b|snake|bull|boar|pig|eagle|hawk|crow|monkey|ape\b|elephant|deer|donkey|sheep|goat|cow|camel|rabbit|mouse|owl", re.I)
_KID_FA2 = re.compile(_pw(r"بچه|کودک|پسربچه|دخترک|دختربچه|نوزاد|طفل|خردسال|نونهال|پسرک|بچه\W?ها|کودکان"))
_WHEEL_FA = re.compile(_pw(r"سکان|سکان\W?دار|دفه|چرخ\W?کشتی|چرخ\W?سکان"))
_SIT_FA = re.compile(_pw(r"مبل|صندلی|نیمکت|کاناپه|تاب|نشست|نشسته|می\W?نشست"))
_CARRY_FA = re.compile(r"(?:در\s*آغوش|آغوش|بغل\s*(?:گرفت|کرد)|بر\s*دوش|روی\s*دست|حمل\s*کرد|کول\s*(?:گرفت|کرد)|به\s*دوش)")
_DIVE_FA = re.compile(_pw(r"غواص|غواصی|کلاه\W?غواصی|زیر\s*آب|زیردریایی|اعماق|شیرجه|غوطه"))
_DIVE_EN = re.compile(r"(?:,\s*|\s+and\s+|\s+with\s+|\s+wearing\s+)?(?:an?\s+|the\s+)?(?:[\w-]+\s+){0,2}?(?:diving\s+(?:helmets?|suits?|masks?|gear)|diver'?s?\s+(?:helmets?|suits?|masks?)|scuba\s+\w+|brass\s+helmets?)\b", re.I)
_SIGN_EN = re.compile(r"(?:,\s*|\s+)?(?:and\s+|with\s+|on\s+)?(?:an?\s+|the\s+)?(?:[\w-]+\s+){0,3}?(?:signs?|signboards?|plaques?|planks?|boards?|pieces? of wood|wooden (?:piece|tag|stick)|name ?tags?|labels?|banners?|posters?|tombstones?|gravestones?|headstones?)\b"
                      r"(?:\s+(?:with|bearing|reading|saying|showing|inscribed(?: with)?|carved(?: with)?|written)\b[^.;,]*)?", re.I)
_WRITING_EN = re.compile(r"\b(?:name|names|written|writing|inscription|inscribed|engraved|carved name|letters|text|words|label)\b", re.I)
_EMPTY_EN = re.compile(r"\b(?:empty|deserted|vacant|bare|abandoned|unoccupied)\s+(?:room|landscape|street|hall|field|table|chair|house|place|scene|yard|road|bedroom|kitchen)\b|"
                       r"\b(?:a|an|the)\s+(?:lone|single|solitary)\s+(?:table|chair|desk|lamp|bed|tree)\b|\bno\s+(?:people|person)\b", re.I)


def _map_scene_text(sc, fn):
    """Applies a text function to every English text of a picture plan."""
    for k_ in ("visual_en", "event_en", "gentle_en", "setting_en", "action_en", "visual_full_en", "people_en"):
        if sc.get(k_):
            sc[k_] = " ".join(fn(str(sc[k_])).split())
    for k_ in ("must_show", "creatures_en", "others"):
        if sc.get(k_):
            sc[k_] = [x for x in (" ".join(fn(str(x)).split()) for x in sc[k_]) if x]
    if isinstance(sc.get("roles"), dict):
        sc["roles"] = {k: " ".join(fn(str(v)).split()) for k, v in sc["roles"].items()}


def new_guards(sc, beat_text, chars):
    """Free checks in code (no Gemini call, no extra picture) for mistakes of the picture model that came back again and again:
    1 an octopus drawn as a shark; 2 a real animal of the story (a dog) drawn as a monster; 3 children drawn as adults;
    4 a person bigger than the ship; 5 a body inside the ship's wheel; 6 a seated person with one leg; 7 a carried body with extra legs on the
    ground; 8 a diving helmet on a person in uniform; 9 a picture that is only a name on a piece of wood; 10 an empty room, a bare
    landscape or a table instead of the event. The notes are short, positive and kept in front of the prompt (at most 3)."""
    t = DIAC.sub("", str(beat_text or "")).replace("\u200c", " ")
    notes = []
    kind = str(sc.get("kind") or "event")
    txt = " ".join(str(sc.get(k_) or "") for k_ in ("visual_en", "event_en")) + " " + " ".join(map(str, sc.get("creatures_en") or []))
    # 1. octopus
    if _OCTO_FA.search(t) and not re.search(_pw("کوسه"), t):
        _map_scene_text(sc, lambda v: _SHARK_EN.sub("giant octopus", v))
        notes.append("The sea creature is a giant OCTOPUS: round head, eight tentacles, not a shark.")
    # 2. a real animal of the story is never a monster
    if _ANIMAL_WORD_FA.search(t) and not re.search(_pw("هیولا|غول|دیو|اژدها"), t):
        pool = [c for c in (chars or []) if isinstance(c, dict) and c.get("nonhuman")
                and _REAL_ANIMAL_RX.search(" ".join(str(c.get(k_) or "") for k_ in ("species_en", "look_en", "key_en")))]
        sp = None
        if pool:
            m_ = _REAL_ANIMAL_RX.search(" ".join(str(pool[0].get(k_) or "") for k_ in ("species_en", "look_en", "key_en")))
            sp = m_.group(0).lower().strip() if m_ else None
        if sp is None and re.search(r"\b(?:dog|dogs)\b", SRC_LOWER.get("t", "")) and not re.search(r"\b(?:monster|monsters)\b", SRC_LOWER.get("t", "")):
            sp = "dog"
        if sp and _MONSTERISH_EN.search(txt + " " + " ".join(map(str, sc.get("must_show") or []))):
            _map_scene_text(sc, lambda v: _MONSTERISH_EN.sub(f"real {sp}", v))
            notes.append(f"The dangerous animal is a real {sp} on four legs, never a monster.")
    # 3. children are drawn as small children
    kid_char = False
    byname = {c.get("name"): c for c in (chars or []) if isinstance(c, dict)}
    for n_ in (sc.get("characters_present") or []):
        c_ = byname.get(n_) or {}
        try:
            a_ = int(re.findall(r"\d+", str(c_.get("age") or ""))[0])
        except (IndexError, ValueError):
            a_ = 99
        if 0 < a_ < 13 and not c_.get("nonhuman"):
            kid_char = True
    if (_KID_FA2.search(t) or kid_char) and kind in ("event", ""):
        notes.append("Children are small kids, waist-high to adults, with round childlike faces.")
    # 4. scale of a ship
    if (_SHIP_FA.search(t) or re.search(r"\b(?:ship|galleon|schooner|frigate)\b", txt, re.I)) and (sc.get("characters_present") or sc.get("others")):
        notes.append("The ship is far bigger than the people: small figures, one fifth of its height.")
    # 5. the ship's wheel
    if _WHEEL_FA.search(t) or re.search(r"\b(?:ship'?s wheel|helm)\b", txt, re.I):
        notes.append("The helmsman stands behind the ship's wheel, hands on its spokes, never inside it.")
    # 6. a seated person
    if _SIT_FA.search(t) or re.search(r"\b(?:sofa|couch|armchair|bench|sits? on a chair)\b", txt, re.I):
        notes.append("A seated person has two legs and both feet visible.")
    # 7. a body carried in the arms
    if _CARRY_FA.search(t) or re.search(r"\b(?:carr(?:ies|ying) (?:him|her|(?:a|the) (?:[\w-]+ )?(?:child|body|boy|girl|woman|man|baby))|holds? (?:[\w ]+ )?in (?:his|her) arms|cradl\w+)\b", txt, re.I):
        notes.append("The carried person lies across the arms; no other legs on the ground.")
    # 8. a diving helmet only in a diving sentence
    if not _DIVE_FA.search(t):
        _map_scene_text(sc, lambda v: _DIVE_EN.sub("", v))
    # 9. a name or a text on a sign, a plank or a piece of wood is never a picture
    for k_ in ("visual_en", "event_en", "gentle_en"):
        v_ = str(sc.get(k_) or "")
        if v_ and _SIGN_EN.search(v_) and _WRITING_EN.search(v_):
            sc[k_] = " ".join(_SIGN_EN.sub("", v_).split())
    sc["must_show"] = [x for x in (sc.get("must_show") or []) if not (_SIGN_EN.search(str(x)) and _WRITING_EN.search(str(x)))]
    # 10. an event is never an empty room, a bare landscape or a lone table
    if kind in ("event", "") and _EMPTY_EN.search(txt) and (sc.get("characters_present") or sc.get("others") or re.search(_pw(r"او|آنها|مرد|زن|پسر|دختر|کودک|بچه|سرباز|مردم"), t)):
        notes.append("Show the people doing the action, never an empty room or lone table.")
    if notes:
        sc["guard_en"] = " ".join(notes[:3])
    return sc


_WATER14_FA = re.compile(_pw("دریا|اقیانوس|رودخانه|رود|دریاچه|تالاب|موج|امواج|مرداب|باتلاق|برکه|غرق|شنا|قایق|پارو", False))
_WATER14_EN = re.compile(r"\b(?:sea|ocean|river|lake|lagoon|waves?|swamp|pond|stream|drown\w*|swim\w*|boat|raft|ship)\b", re.I)
_WALK_WATER_EN = re.compile(r"\b(?:walks?|walking|stands?|standing|runs?|running|strides?|striding|steps?|stepping|dances?|dancing|strolls?|strolling)\s+on\s+(?:top of\s+)?"
                            r"(?:the\s+)?(?:(?:crashing|rolling|stormy|big|huge|rough|calm|dark|blue|rippling)\s+)*(?:waves?|water|sea|ocean|lake|river|lagoon|surface of the (?:sea|water|lake|river))\b", re.I)
_CREATURE14_EN = re.compile(r"\b(?:crocodiles?|alligators?|dragons?|snakes?|serpents?|sharks?|whales?|dinosaurs?|lions?|tigers?|bears?|wolf|wolves|monsters?|beasts?|spiders?|octopus|"
                            r"hippos?|hippopotamus|crabs?|eels?|dolphins?|horses?|dogs?)\b", re.I)
_CREATURE14_FA = re.compile(_pw("تمساح|مار|اژدها|کوسه|نهنگ|دایناسور|شیر|ببر|خرس|گرگ|هیولا|عنکبوت|اختاپوس|اسب|سگ|دلفین|خرچنگ"))


def dec14_guards(sc, beat_text, chars=None):
    """Free checks in code (Dec 14, 2026): 1 nobody stands or walks on water or waves (in ANY water picture, not only at sea); 2 a creature is drawn ONCE
    and whole: one head, one body, one tail (a crocodile had two bodies and one head); 3 the same character is never listed twice in one picture.
    The notes are short and positive; the guard text keeps at most 4 notes in all."""
    if sc.get("kind") in ("author", "book", "theme"):
        return sc
    t = DIAC.sub("", str(beat_text or "")).replace("\u200c", " ")
    txt = " ".join(str(sc.get(k_) or "") for k_ in ("visual_en", "event_en")) + " " + " ".join(map(str, sc.get("creatures_en") or [])) + " " + " ".join(map(str, sc.get("must_show") or []))
    notes = []
    sc["characters_present"] = list(dict.fromkeys(sc.get("characters_present") or []))
    if (sc.get("characters_present") or sc.get("others")) and (_WATER14_FA.search(t) or _WATER14_EN.search(txt)) and not re.search(r"روی\s+آب\s+راه", t):
        _map_scene_text(sc, lambda v: _WALK_WATER_EN.sub("rides in a boat on the water", v))
        notes.append("Nobody stands or walks on water: people are in a boat, on a deck, on the shore or swimming.")
    if _CREATURE14_EN.search(txt) or _CREATURE14_FA.search(t) or sc.get("creatures_en"):
        notes.append("Each creature is drawn ONCE and whole: one head, one body, one tail.")
    if notes:
        old_ = str(sc.get("guard_en") or "").strip()
        merged = (old_ + " " + " ".join(notes)).strip()
        sents_ = re.split(r"(?<=[.])\s+", merged)
        sc["guard_en"] = " ".join(sents_[:4])
    return sc


_CLOTH_W = r"(?:clothes|clothing|shirts?|coats?|jackets?|trousers|pants|dress(?:es)?|robes?|hats?|caps?|shoes|boots|uniforms?|armou?r|cloaks?|vests?|tunics?|suits?|scarf|scarves)"
_CLOTH_ITEM = r"(?:an?\s+|the\s+|some\s+)?(?:[\w-]+\s+){0,3}?" + _CLOTH_W + r"\b"
_CREATURE_CLOTHES_RX = re.compile(r"(?:,\s*|\s+)(?:and\s+)?(?:wearing|dressed in|clad in|in|with)\s+" + _CLOTH_ITEM + r"(?:\s*(?:,\s*and|,|and)\s*" + _CLOTH_ITEM + r")*", re.I)


def _strip_creature_clothes(v):
    return " ".join(_CREATURE_CLOTHES_RX.sub("", str(v or "")).split())


_VESSEL_ANY_EN = re.compile(r"\b(?:(?:small|little|tiny|wooden|old|rowing|fishing|row|sailing|big|large|broken)\s+)*(?:boats?|skiffs?|dinghy|dinghies|rowboats?|canoes?|rafts?|ships?|vessels?|ferry|ferries|barges?|gondolas?|sailboats?)\b", re.I)
_BOAT_FA2 = re.compile(_pw("قایق|پارو|زورق|کشتی(?!\\s*(?:گرفت|گیر|بگیر))|بلم|کرجی|لنج|ناخدا|ملوان|عرشه|بادبان|قایقران|کشتیبان|سفینه|ناو|اسکله|بندر", False))
_FURN_EN = re.compile(r"\b(?:table|desk|chair|bench|stool|bed|sofa|couch|shelf|cabinet|wardrobe|bookcase)\b", re.I)
_HUNTER_FA = re.compile(_pw("شکارچی|شکارچیان|بومی|بومیان|سرخ\\W?پوست|سرخپوست|کماندار|تیرانداز|نیزه\\W?دار"))
_YOUNG_FA = re.compile(_pw("جوان|جوانی|جوانان|دختر جوان|مرد جوان|زن جوان", False))
_THREE_FA = re.compile(r"(?:هر\s*سه|سه\s*(?:نفر|مرد|زن|دوست|برادر|خواهر|همراه|همسفر|جوان|پسر|دختر|سرباز|ملوان|شخص|تن)|سه\s*تن)")
_MONSTER_CREATURE_EN = re.compile(r"monster|dragon|beast|dinosaur|demon|creature|giant|ogre|troll|alien|werewolf|vampire|serpent|kraken|raptor", re.I)


_ON_VESSEL_PHRASE = re.compile(r"\s*\b(?:on|aboard|in|inside)\s+(?:board\s+)?(?:(?:a|an|the)\s+)?(?:[\w-]+\s+){0,2}?(?:ship'?s?\s+deck|deck of (?:a|the) ship|ship|boat|galley|vessel|deck)\b", re.I)


def dec6_guards(sc, beat_text, chars, scene_text=""):
    """Free checks in code (no Gemini call, no extra picture) for the errors of Dec 6, 2026 that the plan prompt alone did not stop:
    1 a boat or ship in a picture although neither the sentence nor its paragraph says one; 2 a table, chair or bed without legs;
    3 a monster dressed like a human; 4 a native hunter drawn as a child; 5 a young adult drawn as a child; 6 three people named in the
    sentence but only two drawn (the cap is 3 only when the sentence itself says «three»). The notes are short and positive; the
    guard text keeps at most 4 notes in all."""
    t = DIAC.sub("", str(beat_text or "")).replace("\u200c", " ")
    full = DIAC.sub("", str(scene_text or "")).replace("\u200c", " ")
    notes = []
    byname = {c.get("name"): c for c in (chars or []) if isinstance(c, dict)}
    # 1. a boat that nobody mentions
    if not _BOAT_FA2.search(t) and not _BOAT_FA2.search(full) and not (SEA_STORY["on"] and at_sea(t)):
        jt = " ".join(str(sc.get(k_) or "") for k_ in ("visual_en", "event_en", "gentle_en", "setting_en")) + " " + " ".join(map(str, sc.get("must_show") or [])) \
            + " " + " ".join(map(str, sc.get("creatures_en") or []))
        if _VESSEL_ANY_EN.search(jt):
            alt = "the people go on along the river bank" if is_river(t) else "the people go on their way on foot"
            for k_ in ("visual_en", "event_en", "gentle_en", "setting_en", "action_en"):
                v_ = str(sc.get(k_) or "")
                if v_ and _VESSEL_ANY_EN.search(v_):
                    v2 = _strip_sentences(v_, _VESSEL_ANY_EN)
                    if k_ == "visual_en":        # a plan written as one long sentence loses only the boat clause, not the whole picture
                        v2 = ", ".join(c.strip() for c in v_.split(",") if not _VESSEL_ANY_EN.search(c))
                    if not v2 and k_ in ("event_en", "action_en"):      # «two men talk on a ship» keeps the talk
                        kept = " ".join(_ON_VESSEL_PHRASE.sub("", v_).split())
                        v2 = kept if not _VESSEL_ANY_EN.search(kept) else ""
                    if k_ == "visual_en" and len(v2.split()) < 10:
                        v2 = (v2 + " The people walk on along the " + ("grassy river bank." if is_river(t) else "path.")).strip()
                    elif not v2 and k_ in ("event_en", "action_en"):
                        v2 = alt
                    sc[k_] = " ".join(v2.split())
            sc["must_show"] = [x for x in (sc.get("must_show") or []) if not _VESSEL_ANY_EN.search(str(x))]
            sc["creatures_en"] = [x for x in (sc.get("creatures_en") or []) if not _VESSEL_ANY_EN.search(str(x))]
            if isinstance(sc.get("roles"), dict):
                sc["roles"] = {k: (_VESSEL_ANY_EN.sub("", str(v)).strip() or "walking along") for k, v in sc["roles"].items()}
            sc["river_en"] = str(sc.get("river_en") or "").replace(" (and their small wooden boat when the sentence has one, whole boat sitting on the water)", "")
            notes.append("No boat or ship anywhere: the people are on land or on the river bank.")
            print("Boat guard: a boat that the text never mentions was removed from the picture.", flush=True)
    txt = " ".join(str(sc.get(k_) or "") for k_ in ("visual_en", "event_en")) + " " + " ".join(map(str, sc.get("must_show") or []))
    # 2. furniture always stands on legs or a base
    if _FURN_EN.search(txt):
        notes.append("Every table, chair and bed stands on its own visible legs or base, floor contact drawn.")
    # 3. a monster wears no human clothes
    cre = [str(x) for x in (sc.get("creatures_en") or [])]
    mon_chars = [n for n in (sc.get("characters_present") or []) if (byname.get(n) or {}).get("nonhuman")
                 and _MONSTER_CREATURE_EN.search(" ".join(str(byname[n].get(k_) or "") for k_ in ("species_en", "look_en")))]
    if any(_MONSTER_CREATURE_EN.search(x) for x in cre) or mon_chars:
        sc["creatures_en"] = [(_strip_creature_clothes(x) if _MONSTER_CREATURE_EN.search(x) else x) for x in (sc.get("creatures_en") or [])]
        notes.append("The creature is bare: its own skin, fur or scales, no human clothes, shoes or hat.")
    # 4. a native hunter is a strong grown man with his weapon
    if _HUNTER_FA.search(t) and not _CHILD_FA.search(t):
        sc["others"] = [(_CHILD_EN.sub(_adult_word, str(o))) for o in (sc.get("others") or [])]
        sc["must_show"] = ([x for x in (sc.get("must_show") or []) if not re.search(r"\b(?:boy|child|kid)\b", str(x), re.I)]
                           + ["a strong grown hunter with a bow or spear"])[:5]
        notes.append("The hunter is a strong grown man of about thirty with a bow or spear, never a child.")
    # 5. a young adult is not a child
    young_chars = []
    for n_ in (sc.get("characters_present") or []):
        c_ = byname.get(n_) or {}
        try:
            a_ = int(re.findall(r"\d+", str(c_.get("age") or ""))[0])
        except (IndexError, ValueError):
            a_ = 0
        if 18 <= a_ <= 32 and not c_.get("nonhuman") and re.search(r"\byoung\b", str(c_.get("look_en") or c_.get("tag_en") or ""), re.I):
            young_chars.append(n_)
    if (_YOUNG_FA.search(t) or young_chars) and not _CHILD_FA.search(t):
        notes.append("Young people are grown adults, full adult height, adult faces and bodies, never children.")
    # 6. three people: the sentence says «three» -> three faces; otherwise two
    hum = [n for n in (sc.get("characters_present") or []) if not (byname.get(n) or {}).get("nonhuman")]
    if len(hum) > MAX_PEOPLE:
        _low = str(beat_text or "").lower()
        _named = [n_ for n_ in hum if any(tok.lower() in _low for tok in re.findall(r"[A-Za-z][A-Za-z'’\-]{2,}", n_))]
        if _THREE_FA.search(t) or len(_named) >= 3:
            sc["people_cap"] = MAX_PEOPLE + 1
            notes.append("Three people side by side, each with a different face, hair and clothes; all three whole and clearly visible.")
        else:
            keep = hum[:MAX_PEOPLE]
            sc["characters_present"] = [n for n in (sc.get("characters_present") or []) if n in keep or (byname.get(n) or {}).get("nonhuman")]
    if notes:
        old_ = str(sc.get("guard_en") or "").strip()
        merged = (old_ + " " + " ".join(notes)).strip()
        sents_ = re.split(r"(?<=[.])\s+", merged)
        sc["guard_en"] = " ".join(sents_[:4])
    return sc


def literal_fix(sc, beat_text):
    """Free checks in code, one per mistake of the picture model that was seen in real videos:
    1. a walking cane that the source never mentions is removed from the picture text (many people held one, some two);
    2. a shelter (پناهگاه) is a wooden BUILDING on land, never a broken boat;
    3. an animal of the narration (horses) is a real animal, never a person;
    4. a one-legged man has ONE leg; 5. an old person is drawn old (white hair, wrinkles), never young."""
    t = DIAC.sub("", str(beat_text or "")).replace("\u200c", " ")
    keys = ("visual_en", "event_en", "setting_en", "action_en", "gentle_en", "people_en")
    if not cane_in_source():
        for k_ in keys:
            if sc.get(k_):
                sc[k_] = strip_canes_text(sc[k_])
        for k_ in ("must_show", "creatures_en", "others"):
            if sc.get(k_):
                sc[k_] = [x for x in (strip_canes_text(x) for x in sc[k_]) if x]
        if isinstance(sc.get("roles"), dict):
            sc["roles"] = {k: strip_canes_text(v) for k, v in sc["roles"].items()}
    if _SHELTER_FA.search(t) and not re.search(_pw("قایق|کشتی|زورق|پارو"), t):
        for k_ in keys:
            if sc.get(k_):
                sc[k_] = " ".join(_VESSEL_EN.sub("hut", str(sc[k_])).split())
        sc["must_show"] = [_VESSEL_EN.sub("hut", str(x)) for x in (sc.get("must_show") or [])]
        sc["shelter_en"] = "The shelter is a small old wooden hut with plank walls and a roof, a real building standing on dry land, clearly a building, not a boat or a wreck."
    animals = [en for pat, en in _ANIMALS_FA if re.search(_pw(pat), t)]
    if animals:
        sc["animal_en"] = (f"The {animals[0]} are REAL animals with animal bodies on four legs, animal heads, hooves or paws; "
                           f"never a human body, human face, human hands or human clothes.")
    allt = " ".join([str(sc.get(k_) or "") for k_ in keys] + [str(x) for x in (sc.get("must_show") or [])] + [str(x) for x in (sc.get("others") or [])])
    if _ONE_LEG_RX.search(allt):
        peg = re.search(r"peg|wooden leg", allt, re.I)
        sc["leg_en"] = ("The one-legged man has one real leg and a thin wooden peg leg in place of the other, so only two leg shapes in total, "
                        "no third leg." if peg else
                        "The one-legged man has exactly ONE leg: the other trouser leg is empty and pinned up, and he leans on a wooden crutch.")
    if _OLD_FA.search(t):
        sc["old_en"] = "The old person is clearly elderly: white or gray hair, deep wrinkles, a thin aged body, never young."
    return sc


def inject_event(sc, beat_text):
    """The event that the narration names (an attack, a chase, a trap, a death...) is always in the picture plan: when neither
    the event line nor the picture text has it, a short gentle line is put in front of the event."""
    t = DIAC.sub("", str(beat_text or "")).replace("\u200c", " ")
    have = (str(sc.get("event_en") or "") + " " + str(sc.get("visual_en") or "")).lower()
    if at_sea(t):
        # AT SEA the generic events are wrong (running people, a hunt, mourners at a death: the fisherman «kills» a FISH): sea events only
        fisher_story = bool(re.search(r"fisherman|fishermen|harpoon|marlin|fishing", SRC_LOWER.get("t", "")))
        shark_ok = bool(re.search(_pw("کوسه"), t))
        # these events were written for ONE book («The Old Man and the Sea»): they are used ONLY in a fishing story, and the shark ONLY
        # when the sentence itself names a shark (before: every sea or river sentence got a shark that attacks the boat)
        hints = [en for pat, keys, en in _SEA_EVENTS
                 if fisher_story and re.search(pat, t) and not any(k in have for k in keys)
                 and (shark_ok or "shark" not in en.lower())][:1]
        if re.search(_pw("کوسه"), t):
            hints = [h.replace("down into the giant fish beside the boat, no blood", "at the gray shark beside the boat, no blood") for h in hints]
        hints += [en for pat, keys, en in _EVENT_LEXICON if en.startswith("a heavy storm") and re.search(pat, t) and not any(k in have for k in keys)][:1]
        if hints:
            sc["event_en"] = ". ".join(hints + ([str(sc["event_en"])] if sc.get("event_en") else []))
        return sc
    if str(sc.get("event_en") or "").strip():      # the plan has its own event: a generic line must not push it aside (a mourning scene instead of a flight)
        return sc
    hints = [en for pat, keys, en in _EVENT_LEXICON if re.search(pat, t) and not any(k in have for k in keys)][:2]
    if not (sc.get("creatures_en") or any(w in SRC_LOWER["t"] for g in _CREATURE_GATE[:8] for w in g)):    # no creature in this story:
        hints = [h.replace("the huge creature lunges toward the running people with its mouth wide open",
                           "the people shrink back in alarm from a sudden danger")
                  .replace("a creature chases the fleeing people through the place",
                           "the people hurry away through the place, glancing back in fear") for h in hints]
    if hints:
        sc["event_en"] = ". ".join(hints + ([str(sc["event_en"])] if sc.get("event_en") else []))
    return sc


SRC_LOWER = {"t": ""}      # the source text and the spine of this book in lower case (set in main)
_CREATURE_GATE = (("dinosaur", "raptor", "rex"), ("dragon",), ("wolf", "wolves"), ("tiger", "leopard"), ("bear",), ("shark",), ("whale",),
                  ("monster", "ogre", "beast", "demon", "goblin", "troll", "fiend", "creature"), ("snake", "serpent", "viper"),
                  ("eagle", "hawk"))


def creature_allowed(keys):
    """A creature of the word list (dinosaur, monster, wolf, bear...) is drawn ONLY when the source of THIS book has it: a
    figurative «monster» or «wolf» of the narration (a bank, a hunger) is not a creature (a monster appeared in a picture of a
    story that has none). Things that are not creatures are always allowed."""
    for grp in _CREATURE_GATE:
        if any(k in grp for k in keys):
            return (not SRC_LOWER["t"]) or any(w in SRC_LOWER["t"] for w in grp)
    return True


def inject_subjects(sc, beat_text, subjects):
    """Free check in code (no Gemini call): a creature or thing that the narration of THIS picture names (a dinosaur, a cage, a
    ship...) is always drawn, even when the picture plan forgot it."""
    t = DIAC.sub("", str(beat_text or "")).replace("\u200c", " ")
    fig_block = bool(figurative_words(beat_text))        # «a monstrous storm»: the word only describes the storm
    for sub in subjects or []:
        if not any(w and w in t for w in sub.get("fa", [])):
            continue
        if fig_block and re.search(r"monster|giant|dragon|demon|creature|beast", str(sub.get("en") or ""), re.I):
            continue
        words = [w for w in re.findall(r"[a-z]{4,}", str(sub.get("en") or "").lower())
                 if w not in ("with", "that", "huge", "large", "small", "from", "very", "tall", "big")][:3]
        text = " ".join(str(sc.get("visual_en") or "").lower().split() + [str(x).lower() for x in sc.get("creatures_en") or []])
        if words and any(w in text for w in words):
            continue
        sc["creatures_en"] = ([sub["en"]] + list(sc.get("creatures_en") or []))[:2]
        sc["must_show"] = ([sub["en"][:90]] + list(sc.get("must_show") or []))[:5]
    for pat, en, keys in reversed(_THING_LEXICON):             # the same check from a fixed word list (no Gemini needed)
        if not re.search(pat, t):
            continue
        text = " ".join(str(sc.get("visual_en") or "").lower().split() + [str(x).lower() for x in sc.get("creatures_en") or []]
                        + [str(x).lower() for x in sc.get("must_show") or []])
        if any(k in text for k in keys) or not creature_allowed(keys):
            continue
        if fig_block and any(k in ("monster", "giant", "dragon") for k in keys):
            continue
        sc["creatures_en"] = ([en] + list(sc.get("creatures_en") or []))[:2]
        sc["must_show"] = ([en[:90]] + list(sc.get("must_show") or []))[:5]
    return sc


# ----- a creature word that only DESCRIBES size or force («a monstrous storm», «giant waves») is never drawn as a creature
_FIG_ADJ_FA = re.compile(r"(?<![\u0600-\u06FF])(?:هیولا(?:یی|وار|گونه|صفت|آسا)|غول\s?(?:پیکر|آسا|وار|گونه|صفت)|اژدها(?:یی|وار|گونه|آسا)|دیو(?:آسا|وار|گونه|صفت)|عظیم\s?الجثه)(?![\u0600-\u06FF])")
_MONSTER_FA = re.compile(_pw("هیولا|غول|اژدها|دیو"))
_FORCE_FA = re.compile(_pw("طوفان|توفان|تندباد|گردباد|موج|امواج|سیل|رعد|ابر|باد|تاریکی|مه"))
_REAL_CREATURE_FA = re.compile(_pw("موجود|جانور|حیوان|ماهی|نهنگ|کوسه|عنکبوت|مار|گرگ|خرس|ببر|عقاب|پرنده|حشره|ملخ|هشت\\W?پا|ماهی\\W?مرکب"))
_REAL_MONSTER_SRC = re.compile(r"\b(?:monsters?|ogres?|demons?|goblins?|trolls?|fiends?|kraken|leviathan|dragons?|giants?)\b")
_MONSTER_NOUN_EN = re.compile(r"\b(?:monsters?|sea[- ]monsters?|creatures?|beasts?|dragons?|demons?|serpents?|fiends?|ogres?|trolls?|kraken|leviathan|tentacles?|devils?|"
                              r"giants?(?!\s+(?:ferns?|trees?|leaves|rocks?|cliffs?|doors?|columns?|wheels?|waves?|swells?|clouds?|storm|rollers?|breakers?|sails?)))\b", re.I)
STORM_EN = "Subject: the storm itself, towering dark waves, black clouds, lightning, spray."
FIG_NOTE_EN = "The fearsome word only tells size or fury; no monster, giant or creature appears."


def figurative_words(beat_text):
    """The Persian creature words of this part that only DESCRIBE size or force (هیولایی, غول‌آسا, «هیولای» طوفان...), not a creature of the
    story: an adjective form is always figurative; a noun next to a storm, a wave or a wind only when the source of the book has no monster."""
    t = DIAC.sub("", str(beat_text or "")).replace("\u200c", " ")
    if _REAL_CREATURE_FA.search(t):
        return []
    words = [m.group(0).strip() for m in _FIG_ADJ_FA.finditer(t)]
    if not words and _MONSTER_FA.search(t) and _FORCE_FA.search(t) and not _REAL_MONSTER_SRC.search(SRC_LOWER["t"]):
        words = [m.group(0).strip() for m in _MONSTER_FA.finditer(t)]
    return list(dict.fromkeys(words))[:3]


def figurative_fix(sc, beat_text):
    """Free check in code: when the narration only uses a creature word as a figure of speech («a monstrous storm at sea»), the picture
    shows the real thing (the storm, the waves) and never a monster: every monster, giant or creature is removed from the plan."""
    words = figurative_words(beat_text)
    if not words:
        return sc
    t = DIAC.sub("", str(beat_text or "")).replace("\u200c", " ")
    storm = bool(re.search(_pw("طوفان|توفان|تندباد|گردباد|موج|امواج|باد|باران|ابر|رعد|دریا"), t))

    def cut(p):
        """«A sailor grips the rail as a sea monster rises.» -> «A sailor grips the rail.» (nothing is left of a sentence that is only the monster)."""
        m = _MONSTER_NOUN_EN.search(p)
        if not m:
            return p
        head = p[:m.start()]
        cuts = [x.start() for x in re.finditer(r",|;|\b(?:as|while|and|with|beside|before|when|where|that|which|against|toward|towards|from|by)\b", head)]
        keep = head[:(cuts[-1] if cuts else 0)].rstrip(" ,;")
        return (keep + ".") if len(keep.split()) >= 4 else ""

    def clean(text):
        parts = re.split(r"(?<=[.;])\s+", str(text or ""))
        out = " ".join(x for x in (cut(p) for p in parts) if x)
        out = re.sub(r"\bmonstrous(?:ly)?\b|\bmonster-(?:like|sized|shaped)\b", "violent", out, flags=re.I)
        return " ".join(out.split())

    for k_ in ("visual_en", "event_en", "gentle_en"):
        if sc.get(k_):
            sc[k_] = clean(sc[k_])
    if len(str(sc.get("visual_en") or "").split()) < 15:      # the monster was the whole picture: the real thing is drawn instead
        sc["visual_en"] = ("Medium-wide shot. " + (STORM_EN if storm else FIG_NOTE_EN) + " " + str(sc.get("visual_en") or "")).strip()
    if not str(sc.get("event_en") or "").strip():
        sc["event_en"] = "a violent storm tosses everything on towering dark waves" if storm else "the people face the fierce danger of this moment"
    sc["creatures_en"] = [x for x in (sc.get("creatures_en") or []) if not _MONSTER_NOUN_EN.search(str(x))]
    sc["must_show"] = [x for x in (sc.get("must_show") or []) if not _MONSTER_NOUN_EN.search(str(x))]
    sc["fig_en"] = STORM_EN if storm else FIG_NOTE_EN
    print(f"Figurative creature word {words}: no monster is drawn for it.", flush=True)
    return sc




def _strip_sentences(text, rx):
    """The sentences of a picture text that do NOT match rx (a text that would become empty is returned empty)."""
    parts = re.split(r"(?<=[.;])\s+", str(text or ""))
    return " ".join(x for x in parts if not rx.search(x)).strip()


_SEA_ANIMAL_EN = re.compile(r"\b(?:sharks?|whales?|marlins?|dolphins?|swordfish|sea[- ]monsters?|stingrays?|rays|seagulls?)\b", re.I)
_FISH_EN = re.compile(r"\b(?:fish|fishes|trout|salmon)\b", re.I)
RIVER_NOTE_EN = ("A calm river with two grassy banks, ripples on the water and a bare pale sky; only water, banks, reeds and the people "
                 "(and their small wooden boat when the sentence has one, whole boat sitting on the water).")


def river_fix(sc, beat_text):
    """Free check in code: a sentence about a river or a lake is drawn on a river: the sea animals (shark, whale, marlin) and the open
    sea are removed from the plan, fish only when the sentence itself speaks of fish, the boat sits on the river."""
    t = DIAC.sub("", str(beat_text or "")).replace("\u200c", " ")
    if not is_river(t):
        return sc
    fish_said = bool(re.search(_pw("ماهی|ماهیگیر|قلاب|صید"), t))
    boat = bool(re.search(_pw("قایق|پارو|زورق|کشتی"), t))
    rx = _SEA_ANIMAL_EN if fish_said else re.compile(_SEA_ANIMAL_EN.pattern + "|" + _FISH_EN.pattern, re.I)
    for k_ in ("visual_en", "event_en", "setting_en", "action_en", "gentle_en"):
        v_ = str(sc.get(k_) or "")
        if v_:
            v2 = _strip_sentences(v_, rx)
            if len(v2.split()) < 10 and k_ == "visual_en":
                v2 = (v2 + " The people on the grassy river bank or in their small boat on the river, busy with the action of the sentence.").strip()
            elif not v2 and k_ == "event_en":
                v2 = "the people go along the river"
            v_ = v2
            v_ = re.sub(r"\b(?:open sea|the sea|the ocean|ocean|sea)\b", "river", v_, flags=re.I)
            v_ = re.sub(r"\b(?:crashing |huge |towering )?waves\b", "gentle ripples", v_, flags=re.I)
            sc[k_] = " ".join(v_.split())
    sc["creatures_en"] = [x for x in (sc.get("creatures_en") or []) if not rx.search(str(x))]
    sc["must_show"] = [x for x in (sc.get("must_show") or []) if not rx.search(str(x))]
    sc.pop("sea_en", None)
    sc["river_en"] = RIVER_NOTE_EN if boat else RIVER_NOTE_EN.replace(" (and their small wooden boat when the sentence has one, whole boat sitting on the water)", "")
    print("River sentence: drawn on a river, no sea animals.", flush=True)
    return sc


_ANY_CREATURE_FA = re.compile(_pw("موجود|جانور|حیوان|ماهی|نهنگ|کوسه|عنکبوت|مار|گرگ|خرس|ببر|عقاب|پرنده|حشره|ملخ|کرم|اژدها|دایناسور|هیولا|غول|دیو|شیر|اسب|سگ|گربه|گاو|خوک|میمون|شتر|فیل|پلنگ|روباه|خرگوش|مورچه|سوسک|عقرب|روح|ارواح|شبح|ارواح|مارلین|پیکره"))
_FORCE_FA2 = re.compile(_pw("نیروی امنیتی|نیروهای امنیتی|نیروها|نیروی|نیرو|سرکوب|تعقیب|سایه|گارد|نگهبان|مامور|ماموران|سرباز|پلیس|دشمن|ارتش|امپریال|امپراتوری|شکارچی|مهاجم|مهاجمان|تعقیب\\W?کننده"))
_MONSTER_ANY_EN = re.compile(r"\b(?:(?:huge|giant|gigantic|dark|shadowy|terrifying|fearsome|horrible|hideous|ghostly|sea|shadow|monstrous)[ -]+){0,2}"
                             r"(?:monsters?|beasts?|demons?|fiends?|ogres?|trolls?|kraken|leviathan|devils?|creatures?|serpents?|dragons?|ghosts?|spectres?|specters?|phantoms?|wraiths?|"
                             r"giants?(?!\s+(?:ferns?|trees?|leaves|rocks?|cliffs?|doors?|columns?|wheels?|waves?|swells?|clouds?|storm|rollers?|breakers?|sails?)))\b", re.I)
_MONSTER_SUB = re.compile(r"(?:\b(?:an?|the|some)\s+)?" + _MONSTER_ANY_EN.pattern, re.I)
FORCE_NOTE_EN = ("Pursuers, guards, soldiers and security forces are ordinary human men in plain uniforms with two arms and two legs; a shadow is a flat "
                 "dark shadow of a man on the ground or the wall.")


def monster_gate(sc, beat_text, chars=None):
    """Free check in code: a monster, ghost or creature is drawn ONLY when the sentence (or a creature of the cast in the picture) speaks of one.
    «The imperial security forces» or «the shadow of the pursuers» are men and shadows, never a monster."""
    t = DIAC.sub("", str(beat_text or "")).replace("\u200c", " ")
    present = set(sc.get("characters_present") or [])
    if any(isinstance(c, dict) and c.get("nonhuman") and c.get("name") in present for c in (chars or [])):
        return sc
    if _ANY_CREATURE_FA.search(t):
        return sc
    force = bool(_FORCE_FA2.search(t))
    changed = False
    for k_ in ("visual_en", "event_en", "gentle_en"):
        v_ = str(sc.get(k_) or "")
        if v_ and _MONSTER_ANY_EN.search(v_):
            sc[k_] = " ".join(_MONSTER_SUB.sub("armed men in plain uniforms" if force else "ordinary people", v_).split())
            changed = True
    for k_ in ("creatures_en", "must_show"):
        old = list(sc.get(k_) or [])
        new = [x for x in old if not _MONSTER_ANY_EN.search(str(x))]
        if len(new) != len(old):
            sc[k_] = new
            changed = True
    if force or changed:
        sc["force_en"] = FORCE_NOTE_EN
    if changed:
        print("Monster word in the plan but not in the sentence: removed.", flush=True)
    return sc


_PROP_EN = re.compile(r"\b(?:needles?|syringes?|injections?|hypodermic|scalpels?|surgical (?:knife|knives|tools?)|scissors)\b", re.I)
_PROP_FA = re.compile(_pw("سوزن|سرنگ|تزریق|آمپول|جراحی|نشتر|قیچی|دوخت|خیاط|بخیه|پزشک|پزشکی|دکتر|بیمارستان|درمان|مریض|بیمار|طب|پرستار"))


def prop_fix(sc, beat_text):
    """Free check in code: a needle, syringe or scalpel is drawn ONLY when the sentence speaks of one (an «experiment» or «pain» is not a needle)."""
    t = DIAC.sub("", str(beat_text or "")).replace("\u200c", " ")
    if _PROP_FA.search(t):
        return sc
    changed = False
    for k_ in ("visual_en", "event_en", "gentle_en"):
        v_ = str(sc.get(k_) or "")
        if v_ and _PROP_EN.search(v_):
            nv = _strip_sentences(v_, _PROP_EN)
            sc[k_] = nv if len(nv.split()) >= 8 else " ".join(re.sub(r"\b(?:an?|the)\s+(?=object)", "", _PROP_EN.sub("object", v_)).split())
            changed = True
    for k_ in ("creatures_en", "must_show"):
        old = list(sc.get(k_) or [])
        new = [x for x in old if not _PROP_EN.search(str(x))]
        if len(new) != len(old):
            sc[k_] = new
            changed = True
    if changed:
        sc["prop_en"] = "Hands are empty or hold only what the sentence names."
        print("Needle / medical tool in the plan but not in the sentence: removed.", flush=True)
    return sc


# ----- «فرار از شکست عشقی»: an inner escape from a feeling is never drawn as a person running away
_FLEE_FA = re.compile(_pw(r"فرار|گریز|می\W?گریخت|گریخت|می\W?گریزد|گریزان|فرار\W?کرد|فرار\W?می\W?کرد|فرار\W?می\W?کند|بگریزد|بگریزند", False))
_ABSTRACT_FA = re.compile(_pw(r"شکست|عشق|غم|اندوه|ناکامی|حسرت|گذشته|خاطره|خاطرات|واقعیت|تنهایی|درد|رنج|مسئولیت|سرنوشت|زندگی|مشکلات|مشکل|"
                              r"شرم|شرمندگی|رسوایی|بدنامی|پشیمانی|افکار|فکر|یاد|خود|فقر|بیکاری|عذاب|وجدان|گناه|حقیقت|خیانت|فراق|جدایی|"
                              r"سوگ|داغ|ناامیدی|ترس|افسردگی|بی\W?عدالتی|آشوب|هیاهو|روزمرگی|ناراحتی|دلتنگی", False))
_CHASER_FA = re.compile(_pw(r"پلیس|سرباز|سربازان|دشمن|مأمور|ماموران|مامور|زندان|زندانبان|گرگ|خرس|حیوان|هیولا|آتش|سیل|طوفان|حمله|تعقیب|"
                            r"دنبالش|دنبال\W?او|شلیک|گلوله|قاتل|دزد|شکارچی|ببر|شیر|مار|اژدها|دایناسور|بمب|جنگ", False))
_RUN_EN = re.compile(r"\b(?:running|runs|ran|run|fleeing|flees|fled|flee|sprinting|sprints|sprinted|dashing|dashes|dashed|racing|races|raced|"
                     r"bolting|bolts|bolted|escaping|escapes|escaped|escape|rushing|rushes|rushed|hurrying|hurries|hurried|fleeing)\b"
                     r"(?:\s+(?:away|off|out|desperately|frantically|wildly|blindly|headlong))*", re.I)
_RUN_MAP = {"running": "walking slowly", "runs": "walks slowly", "ran": "walked slowly", "run": "walk slowly",
            "fleeing": "walking slowly away", "flees": "walks slowly away", "fled": "walked slowly away", "flee": "walk slowly away",
            "sprinting": "walking slowly", "sprints": "walks slowly", "sprinted": "walked slowly", "dashing": "walking slowly",
            "dashes": "walks slowly", "dashed": "walked slowly", "racing": "walking slowly", "races": "walks slowly", "raced": "walked slowly",
            "bolting": "walking slowly", "bolts": "walks slowly", "bolted": "walked slowly", "escaping": "walking slowly away",
            "escapes": "walks slowly away", "escaped": "walked slowly away", "escape": "walk slowly away", "rushing": "walking slowly",
            "rushes": "walks slowly", "rushed": "walked slowly", "hurrying": "walking slowly", "hurries": "walks slowly", "hurried": "walked slowly"}
FLEE_NOTE_EN = ("An inner escape from a feeling or a memory, not a chase: the person walks slowly or sits alone or travels, with a tired sad "
                "face and lowered head; nobody runs, nobody is chased.")


def flee_fix(sc, beat_text):
    """Free check in code: «فرار از شکست عشقی» (a figure of speech: escape from a failed love, grief, the past, shame...) was drawn as a
    person running away. When the Persian part has an escape word followed by an abstract thing and no physical chaser, every
    running / fleeing word of the picture text becomes a slow, sad walk."""
    t = DIAC.sub("", str(beat_text or "")).replace("\u200c", " ")
    m = _FLEE_FA.search(t)
    if not m or _CHASER_FA.search(t):
        return sc
    tail = t[m.end():m.end() + 40]
    if not re.match(r"\s*(?:از|ز)\s+", tail) or not _ABSTRACT_FA.search(tail):
        return sc

    def sub(mm):
        word = re.match(r"[A-Za-z]+", mm.group(0)).group(0).lower()
        return _RUN_MAP.get(word, "walking slowly")

    for k_ in ("visual_en", "event_en", "gentle_en", "visual_full_en"):
        if sc.get(k_):
            sc[k_] = _RUN_EN.sub(sub, str(sc[k_]))
    for k_ in ("must_show", "creatures_en", "others"):
        if sc.get(k_):
            sc[k_] = [_RUN_EN.sub(sub, str(x)) for x in sc[k_]]
    if isinstance(sc.get("roles"), dict):
        sc["roles"] = {k: _RUN_EN.sub(sub, str(v)) for k, v in sc["roles"].items()}
    sc["flee_en"] = FLEE_NOTE_EN
    print("Inner escape (a figure of speech): the person is not drawn running.", flush=True)
    return sc


# ----- a child appears only when the sentence names a child or a childhood
_CHILD_FA = re.compile(_pw(r"کودک|کودکی|بچه|بچگی|طفل|نوزاد|خردسال|خردسالی|نونهال|نوجوان|نوجوانی|پسرک|دخترک|پسربچه|دختربچه|پسر\W?بچه|دختر\W?بچه|"
                           r"شیرخوار|بچه\W?ها|فرزندان|فرزندانش|بچگی|طفولیت|کودکانه", False))
_CHILD_EN = re.compile(r"(?:\b(?:little|small|young|tiny)\s+)?\b(?:boy|boys|girl|girls|child|children|kid|kids|toddler|baby|babies|infant|schoolboy|schoolgirl|lad)\b", re.I)


def _adult_word(m):
    w = m.group(0).lower()
    plural = w.rstrip().endswith("s") and not w.rstrip().endswith("ss")
    if re.search(r"girl|schoolgirl", w):
        return "young women" if plural else "young woman"
    if re.search(r"boy|lad|schoolboy", w):
        return "young men" if plural else "young man"
    return "adults" if plural or "children" in w else "adult"


def child_guard(sc, beat_text, chars):
    """Free check in code: a character whose sheet is an adult suddenly became a child in one picture. A child word of the picture
    text («a little girl», «children») is kept ONLY when the Persian part itself names a child or a childhood, or when the
    character sheet of a person in the picture is a child; otherwise it becomes a grown person."""
    t = DIAC.sub("", str(beat_text or "")).replace("\u200c", " ")
    if _CHILD_FA.search(t):
        return sc
    byname = {c.get("name"): c for c in (chars or []) if isinstance(c, dict)}
    for n in (sc.get("characters_present") or []):
        c = byname.get(n) or {}
        try:
            a = int(re.findall(r"\d+", str(c.get("age") or ""))[0])
        except (IndexError, ValueError):
            a = 99
        if 0 < a < 16 and not c.get("nonhuman"):
            return sc                            # the character really is a child in the story
    changed = False
    for k_ in ("visual_en", "event_en", "gentle_en", "visual_full_en", "people_en"):
        v = str(sc.get(k_) or "")
        if v and _CHILD_EN.search(v):
            sc[k_] = _CHILD_EN.sub(_adult_word, v)
            changed = True
    for k_ in ("must_show", "creatures_en", "others"):
        if sc.get(k_):
            new = [_CHILD_EN.sub(_adult_word, str(x)) for x in sc[k_]]
            if new != [str(x) for x in sc[k_]]:
                changed = True
            sc[k_] = new
    if isinstance(sc.get("roles"), dict):
        sc["roles"] = {k: _CHILD_EN.sub(_adult_word, str(v)) for k, v in sc["roles"].items()}
    if changed:
        sc["age_en"] = "Every person in this picture is a grown adult, exactly the age of the character sheet; no child anywhere."
        print("Age guard: a child that the sentence does not mention became an adult.", flush=True)
    return sc


# ----- people that the sentence never mentions are not drawn
_PERSON_FA = re.compile(_pw(r"مردم|جمعیت|مرد|مردان|زن|زنان|پسر|دختر|کودک|بچه|سرباز|سربازان|پلیس|پزشک|دکتر|معلم|همسایه|همسایگان|دوست|دوستان|"
                            r"همراه|همراهان|خدمتکار|نگهبان|کشیش|قاضی|وکیل|دزد|مامور|ماموران|کارگر|کارگران|کشاورز|کشاورزان|ملوان|ملوانان|ماهیگیر|"
                            r"ماهیگیران|پیرمرد|پیرزن|آدم|آدمها|نفر|افراد|گروه|خانواده|برادر|برادران|خواهر|پدر|مادر|عمو|دایی|خاله|عمه|شوهر|همسر|"
                            r"نوه|فرزند|فرزندان|ارباب|مهمان|مهمانان|بازرس|شاهزاده|پادشاه|ملکه|بانو|آقا|خانم|دشمن|دشمنان|یاران|رفقا|شاگرد|استاد|"
                            r"دانشجو|رئیس|مدیر|کارمند|راننده|پیشخدمت|گدا|تاجر|فروشنده|راهب|راهبه|ناخدا|فرمانده|اهالی|روستاییان|همسفر|همسفران|"
                            r"دو\W?نفر|سه\W?نفر|بیگانه|غریبه|مسافر|مسافران|"
                            r"مأموران|پیشوا|امام|مرشد|عاشق|معشوق|بیمار|مجرم|متهم|قربانی|شاهد|شاهدان|پرستار|"
                            r"سربازها|پسرها|دخترها|مردها|زنها|بچه\W?ها|اشراف|اعیان|ثروتمندان|فقرا|بردگان|برده", False))


def others_guard(sc, beat_text, chars):
    """Free check in code: several standing people that have nothing to do with the sentence. «others» (unnamed people) are kept only
    when the Persian part names or implies a person or a group (a word for a person, a group, a pronoun) or names a character; a part
    about a place, an object or a feeling gets no unnamed people. The count text is made again from the people really drawn."""
    if not sc.get("others"):
        return sc
    t = DIAC.sub("", str(beat_text or "")).replace("\u200c", " ")
    if _PERSON_FA.search(t):
        return sc
    if re.search(r"[A-Za-z]{3,}", str(beat_text or "")):        # a name in English letters: a person is meant
        return sc
    sc["others"] = []
    sc["people_en"] = ""
    print("People guard: unnamed people that the sentence does not mention were left out of the picture.", flush=True)
    return sc


# ----- a deserted island where the hero is alone: nobody else, no street, no houses
ISLAND = {"on": False}
_ISLAND_FA = re.compile(_pw("جزیره", False))
_ISLAND_EMPTY_FA = re.compile(r"جزیره(?:\s?ای|\s?ی)?\s+(?:متروک|خالی|دورافتاده|دور\s?افتاده|بی\s?نام|ناشناخته|کوچک|ویران|بی\s?سکنه|بی\s?ساکن|بی\s?آدم|بیابان|خلوت)")
_ALONE_FA = re.compile(r"تک\s?و\s?تنها|تنهایی|(?<![\u0600-\u06FF])تنها(?!\s*(?:یک|چیز|چیزی|دو|سه|کسی|راه|امید|دلیل|هدف|برای|جزیره|کشتی|قایق|مرد|زن|فرزند|پسر|دختر|بازمانده|اینکه|این|همین|آن))(?![\u0600-\u06FF])")
_OTHERS_FA = re.compile(_pw("مردم|دیگران|افراد|همراهان|گروه|ملوانان|بومیان|قبیله|جمعیت|اهالی|ساکنان|یاران|دوستان|همسفران|نفر|کودکان|زنان|مردان|سربازان|ناجی|نجات", False))
_ISLAND_LEAVE_FA = re.compile(_pw("خانه|شهر|روستا|دهکده|کوچه|خیابان|بازار|اتاق|کلبه|قصر|بندر|ساحل|کشتی|قایق|وطن|ترک|بازگشت|برگشت", False))
_CROWD_EN = re.compile(r"\b(?:crowd|group|villagers|townspeople|people|persons|figures|men|women|children|kids|onlookers|passers-by|passersby|strangers|silhouettes|"
                       r"sailors|natives|soldiers|bystanders|travell?ers|neighbou?rs|fishermen|workers|locals|folk)\b", re.I)
_CROWD_CLAUSE_EN = re.compile(r"\s*[,;]?\s*(?:with|while|and|as|behind|beside|among|surrounded by|watched by|followed by|joined by)\s+"
                              r"(?:(?:a|an|the|some|several|many|two|three|four|five|six|small|distant|tiny|other|more|few)\s+)*"
                              r"(?:(?:group|crowd) of\s+)?(?:crowd|group|villagers|townspeople|people|persons|figures|men|women|children|kids|onlookers|passers-by|passersby|"
                              r"strangers|silhouettes|sailors|natives|soldiers|bystanders|travell?ers|neighbou?rs|fishermen|workers|locals)\b[^.;]*", re.I)
_TOWN_EN = ((r"\b(?:cobbled |narrow |busy |village |town |city |dirt |paved )?(?:streets?|alleys?|alleyways?|lanes?|roads?|squares?|market ?places?)\b", "sandy path"),
            (r"\b(?:houses?|cottages?|buildings?|shops?|stalls?|taverns?|inns?|caf[eé]s?|villages?|towns?|cit(?:y|ies)|rooftops?|chimneys?|balcon(?:y|ies)|lamp-?posts?|streetlamps?)\b", "rocks"))
_TOWN_RX = re.compile("|".join(p for p, _ in _TOWN_EN), re.I)
_TOWN_BUILD_RX = re.compile(_TOWN_EN[1][0], re.I)
ISLAND_NOTE = "Deserted island: sand, rocks, palms, driftwood, sea all around; the character is completely alone, no other human, no street, no houses."


def island_alone_hint(narr):
    """Stateless check of ONE part: it speaks of a deserted / empty / far-away island or of being alone on an island, with nobody else."""
    t = DIAC.sub("", str(narr or "")).replace("\u200c", " ")
    return bool(_ISLAND_FA.search(t) and (_ISLAND_EMPTY_FA.search(t) or _ALONE_FA.search(t)) and not _OTHERS_FA.search(t))


def island_state(t, present_n):
    """True while the story is on a deserted island where the hero is alone (it stays so for the next parts until somebody comes or he leaves)."""
    others = bool(_OTHERS_FA.search(t)) or present_n >= 2
    has_island = bool(_ISLAND_FA.search(t))
    if has_island and (_ISLAND_EMPTY_FA.search(t) or _ALONE_FA.search(t)) and not others:
        ISLAND["on"] = True
    elif ISLAND["on"] and (others or (_ISLAND_LEAVE_FA.search(t) and not has_island)):
        ISLAND["on"] = False
    return ISLAND["on"]


def _island_clean(text):
    out = _CROWD_CLAUSE_EN.sub("", str(text or ""))
    parts = re.split(r"(?<=[.;])\s+", out)
    c_ = _content_idx(parts)
    keep = [p for i, p in enumerate(parts)
            if i <= c_ or ((not _CROWD_EN.search(p) or re.search(r"\b(?:no|nobody|without|never)\b", p, re.I))
                           and (not _TOWN_BUILD_RX.search(p) or re.search(r"\b(?:no|nobody|without|never)\b", p, re.I)))]
    out = " ".join(keep) if keep else out
    for pat, new_ in _TOWN_EN:
        out = re.sub(pat, new_, out, flags=re.I)
    return " ".join(out.split())


def island_fix(sc, beat_text):
    """Free check in code: on a deserted island where the hero is alone the picture has only the island (sand, rocks, palms, sea) and the
    hero: no crowd or figures behind him, and never a street, an alley or houses."""
    t = DIAC.sub("", str(beat_text or "")).replace("\u200c", " ")
    present = list(sc.get("characters_present") or [])
    if not island_state(t, len(present)):
        return sc
    sc["others"] = []
    for k_ in ("visual_en", "event_en", "setting_en", "action_en", "gentle_en"):
        if sc.get(k_):
            sc[k_] = _island_clean(sc[k_])
    sc["must_show"] = [x for x in (sc.get("must_show") or []) if not (_CROWD_EN.search(str(x)) or _TOWN_RX.search(str(x)))]
    if len(present) == 1:
        sc["people_en"] = "exactly 1 person, completely alone on the island, nobody else"
    sc["alone_en"] = ISLAND_NOTE
    return sc


BEAT_HEART = int(os.environ.get("AZIM_BEAT_HEART") or 30)    # the heart of the story (climax, turning points, weight 5): a picture about every 30 words
BEAT_LIGHT = int(os.environ.get("AZIM_BEAT_LIGHT") or 60)    # light events (weight 3 or less): a picture about every 60 words


def beat_words_of(scene, spine):
    """Words per picture for ONE paragraph: the heart of the story is shown more closely, the light parts less (the total number
    of pictures, and so the free Cloudflare use, stays about the same)."""
    evs = {e["id"]: e for e in ((spine or {}).get("events") or []) if isinstance(e, dict) and "id" in e}
    ids = [i for i in (scene.get("ev_ids") or []) if i in evs]
    if scene.get("part") != "story" or not ids:
        return BEAT_WORDS
    if set(ids) & protected_events(spine):
        return BEAT_HEART
    if max(int(evs[i].get("weight") or 3) for i in ids) <= 3:
        return BEAT_LIGHT
    return BEAT_WORDS


def key_events_of(scene, spine):
    """The story events of a paragraph that are the BACKBONE of the story (weight 4 or 5, turning point, crisis, climax,
    resolution, the ending): the picture plan must show each of them itself."""
    evs = {e["id"]: e for e in ((spine or {}).get("events") or []) if isinstance(e, dict) and "id" in e}
    prot = protected_events(spine)
    out = []
    for i in (scene.get("ev_ids") or []):
        e = evs.get(i)
        if e and (i in prot or int(e.get("weight") or 3) >= 4):
            out.append(" ".join(str(e.get("what_en") or "").split())[:200])
    return out[:2]


def make_beats(text, words=None):
    """Cut a paragraph into beats of about `words` (default BEAT_WORDS) words (whole sentences): one picture per beat.
    The IMPORTANCE of the event decides how many sentences one picture may carry (user rule, Dec 6, 2026): the heart of the story
    (BEAT_HEART words) at most 2 sentences per picture, a normal event at most 3, a light event at most 4; a picture never carries a
    long run of sentences while another picture carries one sentence."""
    words = words or BEAT_WORDS
    max_s = 2 if words <= BEAT_HEART else (4 if words >= BEAT_LIGHT else 3)
    sents = split_sentences(DIAC.sub("", text))
    beats, cur = [], []
    for x in sents:
        cur.append(x)
        if sum(len(y.split()) for y in cur) >= words or len(cur) >= max_s:
            beats.append(" ".join(cur))
            cur = []
    if cur:
        if beats and sum(len(y.split()) for y in cur) < words // 2:
            beats[-1] += " " + " ".join(cur)
        else:
            beats.append(" ".join(cur))
    return beats or [text]


SHOTS = ("medium-wide shot from head to knees", "medium shot from the head to the hips with the people large in the frame and the place behind them",
         "medium shot from the waist up with the place clearly visible behind", "over-the-shoulder medium-wide shot",
         "low-angle medium-wide shot", "high-angle medium-wide shot", "eye-level shot through a doorway or window",
         "side-view medium-wide shot", "wide establishing shot with a detailed place (only when no named person is in it)")
FRAMING = ("FRAMING (very important): a medium-wide shot, NOT far away and NOT a close-up. The named people are LARGE: "
           "each one fills about half of the picture height, so the face is big enough to show clear eyes, nose and mouth. "
           "The whole head and body of every person is inside the picture (nothing cut by the border). The rest of the "
           "picture is a rich, detailed place. The lower fifth of the picture is only floor or ground (subtitles cover it).")
POSE = ("POSE (very important): the people are INSIDE the scene and busy with the action of the sentence. They look at each "
        "other, at the object of the action or away; they are seen from the side, from three quarters or from behind, but "
        "most of the time the face stays visible. Nobody stands still facing the viewer and nobody looks into the camera.")


def _vwords(t):
    return {w for w in re.findall(r"[a-z]+", str(t).lower()) if len(w) > 3}


def _too_similar(a, b):
    """True if two neighbouring pictures would look almost the same (same shot, or mostly the same words)."""
    if not a or not b:
        return False
    if a.get("shot") and a.get("shot") == b.get("shot"):
        return True
    wa, wb = _vwords(a["visual_en"]), _vwords(b["visual_en"])
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) > 0.6


def diversify_visuals(vis, items, book):
    """ONE extra Gemini call: neighbouring pictures that repeat the same shot or the same scene are written again
    with another camera, another background and other details (the story content stays the same)."""
    bad = [k for k in range(1, len(vis)) if _too_similar(vis[k - 1], vis[k])]
    if not bad:
        return vis
    jobs = [{"i": k, "narration_fa": items[k]["narration_fa"], "current": vis[k]["visual_en"],
             "previous_picture": vis[k - 1]["visual_en"], "previous_shot": vis[k - 1].get("shot", ""),
             "next_picture": vis[k + 1]["visual_en"] if k + 1 < len(vis) else ""} for k in bad]
    prompt = f"""Some neighbouring pictures of a video about "{book['title_en']}" look too similar. Rewrite ONLY the pictures
below. Each one must still show exactly what its narration says, but with a DIFFERENT shot (choose from
{json.dumps(SHOTS)}), a different part of the place or a different background detail, different light or time of day
where the story allows, and different foreground objects than "previous_picture" and "next_picture".
Keep the same characters, the SAME PLACE (its concrete details stay, only the viewpoint and the part of the place change) and the SAME EVENT (what happens in the narration must stay the main thing), no names, no text, 105 to 130 English words, start with the shot type, no person that is not already in the picture. Medium-wide pictures with large people: nobody cropped by the border, no extreme close-ups.
Return JSON {{"visuals": [{{"i": 0, "shot": "...", "visual_en": "..."}}]}}
Pictures: {json.dumps(jobs, ensure_ascii=False)}"""
    try:
        out = gemini_json(prompt, minutes=5, models=CHEAP_MODELS)["visuals"]
        n = 0
        for v in out:
            k = int(v["i"])
            if k in bad and isinstance(v.get("visual_en"), str) and v["visual_en"].strip():
                vis[k]["visual_en"] = v["visual_en"].strip()
                vis[k]["shot"] = str(v.get("shot") or "")
                n += 1
        print(f"Visuals diversified: {n} of {len(bad)} similar neighbours rewritten.", flush=True)
    except (GeminiBlocked, GeminiQuotaExhausted):
        raise
    except Exception as e:  # noqa: BLE001
        print("Diversify skipped:", e, flush=True)
    return vis


def force_named_characters(present, narration, chars):
    """The narration writes the names in English letters. A character whose name (or whole first/last name) stands in the
    sentence is ALWAYS in its picture, even when Gemini forgot to list him or her. Order: the listed ones first."""
    names = [c["name"] for c in chars if isinstance(c, dict) and c.get("name")]
    out = [n for n in (present or []) if n in names]
    low = str(narration).lower()
    for n in names:
        if n in out:
            continue
        parts = [w for w in re.findall(r"[A-Za-z][A-Za-z'’\-]+", n) if len(w) >= 3 and w.lower() not in ("the", "and", "von", "van")]
        if n.lower() in low or any(re.search(rf"(?<![A-Za-z]){re.escape(w.lower())}(?![A-Za-z])", low) for w in parts):
            out.append(n)
    return out[:MAX_PEOPLE + 1]      # a third person is kept here; dec6_guards cuts it to MAX_PEOPLE unless the sentence says «three»


def drop_substitutes(present, narration, chars):
    """The sentence names a person who has no look sheet: a main character who is NOT named in it is never drawn in his place."""
    cast_words = {w.lower() for c in chars if isinstance(c, dict) for w in re.findall(r"[A-Za-z][A-Za-z'’\-]+", str(c.get("name") or ""))}
    body = re.sub(r"(?:شهر|ساحل|جزیره|کشور|قلعه|قلعهٔ|دهکده|روستا|کتاب)\s+[A-Za-z][A-Za-z'’\-]*(?: [A-Z][A-Za-z'’\-]*)*", " ", str(narration))   # places and titles are not people
    latin = re.findall(r"(?<![A-Za-z])[A-Z][a-z'’\-]{2,}", body)
    named = [n for n in force_named_characters([], narration, chars)]
    if not named or all(w.lower() in cast_words for w in latin):
        return present
    return [n for n in present if n in named]


def _person_text(o):
    """An unnamed person as words. A plan may give it as a dict (or an older saved plan as the text of a dict)."""
    if isinstance(o, str) and o.lstrip().startswith("{"):
        d = dict(re.findall(r"'(gender|age|hair|build|clothes)':\s*'([^']*)", o))
        o = d or o
    if not isinstance(o, dict):
        return " ".join(str(o).split())
    g = {"male": "man", "female": "woman"}.get(str(o.get("gender") or "").strip().lower(), str(o.get("gender") or "person"))
    age = str(o.get("age") or "").strip()
    bits = [g + (f" aged {age}" if age.isdigit() else "")]
    if o.get("hair"):
        bits.append(str(o["hair"]).replace(" hair", "") + " hair")
    if o.get("build"):
        bits.append(str(o["build"]))
    if o.get("clothes"):
        bits.append("wearing " + str(o["clothes"]))
    return " ".join(", ".join(bits).split())


def _str_list(x, n):
    return [_person_text(i) for i in (x if isinstance(x, list) else []) if str(i).strip()][:n]


def strip_colors(text):
    """The text without color words (\"a gray-haired man in a brown coat\" -> \"a man in a coat\")."""
    keys = sorted({k for k, _ in _COLOR_FAMILIES}, key=len, reverse=True)
    t = re.sub(r"\b(?:" + "|".join(keys) + r")(?:[- ]?(?:haired|colou?red|skinned))?\b,?\s*", "", str(text), flags=re.I)
    return " ".join(t.split())


_OTHER_BUILDS = ("slim build", "stocky build", "tall lanky build", "short sturdy build", "heavy-set build")
_OTHER_FACES = ("round face", "long narrow face", "square jaw", "oval face with high cheekbones", "heart-shaped face",
                "angular face with a hooked nose", "soft wide face", "thin face with sharp cheekbones")


def fix_others_in_code(vis, chars):
    """FREE check in code: every unnamed person of a picture (rescuer, doctor, neighbour...) gets a hair color, a shirt
    color and a trousers color that NO named person of that picture and no other unnamed person has. The model only
    reads colors well when they are written plainly, so the colors are decided here and not left to chance."""
    byname = {c["name"]: c for c in chars if isinstance(c, dict) and c.get("name")}
    changed = 0
    for v in vis:
        others = v.get("others") or []
        if not others:
            continue
        used = {"hair": set(), "top": set(), "bottom": set()}
        used_face, used_fh, used_build = set(), set(), set()
        for n in v.get("characters_present") or []:
            c = byname.get(n) or {}
            used_face.add(str(c.get("face_en") or "")[:12])
            if c.get("facial_en"):
                used_fh.add(c["facial_en"])
            for f, k in (("hair_color", "hair"), ("top_color", "top"), ("bottom_color", "bottom")):
                fam = color_family(c.get(f))
                if fam:
                    used[k].add(fam)
        new = []
        keys = sorted({k for k, _ in _COLOR_FAMILIES}, key=len, reverse=True)
        color_re = re.compile(r"\b(" + "|".join(keys) + r")\b((?:[- ]?(?:haired|colou?red|skinned))?)", re.I)
        for o in others:
            o = " ".join(str(o).split()[:12])
            old = bool(re.search(r"\b(old|elderly|aged|grandmother|grandfather|white-haired|gray-haired|grey-haired)\b", o, re.I))
            hair_pool = (("gray", "white") + HAIR_PALETTE) if old else HAIR_PALETTE
            hair = next((x for x in hair_pool if color_family(x) not in used["hair"]), "")
            tops = [x for x in OUTFIT_PALETTE if color_family(x) not in used["top"]]
            bots = [x for x in OUTFIT_PALETTE if color_family(x) not in used["bottom"]]
            top = tops[0] if tops else ""
            bottom = next((x for x in bots if color_family(x) != color_family(top)), "")
            seq = [x for x in (top, bottom) if x]          # colors of the clothes, in the order they appear in the text
            state = {"n": 0}

            def recolor(m):
                tail_w = m.group(2) or ""
                after = o[m.end():m.end() + 14].lower()
                if tail_w.lower().strip(" -") == "haired" or re.match(r"\W*(?:\w+\W+){0,1}hair", after):
                    return (hair or m.group(1)) + tail_w
                if "skin" in tail_w.lower():
                    return m.group(0)
                col = seq[state["n"] % len(seq)] if seq else m.group(1)
                state["n"] += 1
                return col + tail_w

            text, n_sub = color_re.subn(recolor, o)
            if not n_sub:             # the model wrote no colors at all: they are added plainly
                text = text.rstrip(" .,") + ", " + ", ".join(
                    x for x in ((f"{hair} hair" if hair else ""),
                                (f"clothes in {top} and {bottom}" if (top and bottom) else "")) if x)
            for k, val in (("hair", hair), ("top", top), ("bottom", bottom)):
                if val:
                    used[k].add(color_family(val))
            # a different build, face shape and (for men) facial hair for EVERY unnamed person of the picture
            build = next((b_ for b_ in _OTHER_BUILDS if b_ not in used_build), _OTHER_BUILDS[len(used_build) % len(_OTHER_BUILDS)])
            face = next((f_ for f_ in _OTHER_FACES if f_ not in used_face), _OTHER_FACES[len(used_face) % len(_OTHER_FACES)])
            used_build.add(build)
            used_face.add(face)
            extra = [build, face]
            if not _FEMALE_TXT.search(o) and not re.search(r"\b(child|boy|girl|kid|baby)\b", o, re.I):
                fh_ = next((f_ for f_ in _FACIAL if f_ not in used_fh), "clean-shaven")
                used_fh.add(fh_)
                extra.append(FACIAL_TEXT.get(fh_, fh_))
            text = text.rstrip(" .,") + ", " + ", ".join(extra)
            new.append(text)
        if new != others:
            changed += 1
        v["others"] = new
    print(f"Unnamed people: colors fixed in {changed} pictures.", flush=True)
    return vis


def review_visual_plan(vis, items, book, chars, src=None):
    """ONE text-only Gemini call (no picture is sent) BEFORE anything is drawn: every picture plan is read next to its
    Persian sentence, and a plan with a mistake is rewritten on the spot (number of people, place and event, must-show
    things, who does what to whom, at most 2 large faces). Closing parts (author / book / theme) are not drawn, so
    they are not reviewed."""
    idx = [k for k, v in enumerate(vis) if str(v.get("kind") or "event") == "event"]
    if not idx:
        return vis
    names = {c["name"]: c.get("key_en") or char_tag(c) for c in chars if isinstance(c, dict) and c.get("name")}
    rows = []
    for k in idx:
        v = vis[k]
        rows.append({"i": k, "narration_fa": items[k]["narration_fa"],
                     "hints": {h_: items[k][h_] for h_ in ("figurative_not_creature", "alone_on_island", "goes_to_sea_by_ship_or_boat") if items[k].get(h_)},
                     "previous_fa": items[k - 1]["narration_fa"] if k else "",
                     "plan": {"event_en": v.get("event_en", ""), "location": v.get("location", ""),
                              "characters_present": v.get("characters_present", []), "people_en": v.get("people_en", ""),
                              "must_show": v.get("must_show", []), "creatures_en": v.get("creatures_en", []),
                              "others": v.get("others", []),
                              "roles": v.get("roles", {}), "visual_en": v.get("visual_en", "")}})
    source_block = f"\nSOURCE TEXT (the truth about who is where and when):\n{src['text']}\n" if src else ""
    prompt = f"""You are a strict script supervisor. Below are picture PLANS (text only) for a video about the novel
"{book['title_en']}" by {book['author_en']}. Each plan will be drawn by an image model while its Persian narration part is
read aloud. Find the plans that have a mistake and rewrite them. Nothing is drawn yet, so every mistake you fix now saves
a wasted picture.
{source_block}
Main characters (name: how they look): {json.dumps(names, ensure_ascii=False)}

Check EVERY plan:
0. NO SUBSTITUTES: a person of the narration who is not among the main characters is written in "others" with a short look
   (age, gender, clothes, role); NEVER put a main character in his or her place.
1. PEOPLE COUNT: "people_en", "characters_present" and "others" together name exactly the people that the narration (and
   the source) says, no more, no fewer. "a mother and her child" is ONE adult and ONE child; when the source says she has
   one child, a second child never appears; no crowd, helper or family member that the part does not mention. \"visual_en\" must not contain ANY person that is
   not counted in \"people_en\" (no passers-by, servants, onlookers, figures far away, faces at windows).
2. PLACE AND EVENT: "event_en" and "visual_en" show exactly what HAPPENS in the narration, in the place where it happens
   (inside/outside, kind of place, time, weather); never a calm unrelated scene when something happens.
3. MUST_SHOW: every item of "must_show" is written in "visual_en".
4. WHO TO WHOM: "roles" are right (caregiver/patient, rescuer/rescued, killer/victim, speaker/listener never swapped); the
   rescuer, helper or attacker is a DIFFERENT kind of person (age, gender, build) from the person he or she acts on.
5. TWO FACES AT MOST: at most 2 people have a large clear face; every other person is a small figure far away or seen
   from behind, and "visual_en" says it.
6. Nothing modern in an old story; no names, no text, no logos in "visual_en".
7. PLACE DETAILS: "visual_en" names at least 8 concrete details of the place (objects, furniture, machines, architecture,
   materials, weather, season, light, atmosphere) that belong to THIS event and its mood, taken from the sentence, the source
   and the place; a vague or generic place is rewritten with them.
11. MOMENT MATCH: "visual_en" shows the one most important moment of the narration with the visible RESULT of the action, and
   every concrete thing that the narration names (people and their number, objects, place, weather, time of day); a calm or
   symbolic picture of a part in which something happens is rewritten.
12. FIGURATIVE SENTENCES: when the narration uses a figure of speech (a metaphor, a personification, an idiom, a euphemism), the
   picture shows the REAL event behind it, never the literal impossible image. An adjective such as هیولایی, غول پیکر or غول آسا only
   tells the size or fury of the storm, the wave or the wind: the plan has no monster, giant or dragon for it.
16. EVENT AND CREATURE SEEN: when the narration tells an attack, a chase, a capture, a trap, a death or names a REAL creature of the story
   (a dinosaur, a wolf; NOT a figurative word such as a «monstrous storm», see 12 and 21), the plan shows that EVENT with the creature drawn big and clearly in "creatures_en" and
   "visual_en" (never only the people calmly standing, never only a shadow or a far away dot); a death is shown by its result
   without gore. Fix a plan that shows only characters.
17. PLACE MATCH: the place drawn is the one the narration names or implies (the jungle, the paddock fence in the storm, the
   control room, the laboratory), never a generic room; fix a plan whose place does not fit the sentence.
15. HANDS: at most two hands are clearly visible in the whole picture; people are posed with hidden hands (pockets, sleeves,
   behind the back, under a table or cloak) instead of crossed arms, hand holding, handshakes or hugs; fix a pose that shows
   many hands; nobody has a missing arm or hand (a hidden hand is in a pocket or on an object).
14. AGE FIT: nobody who looks like a child is a bride, a groom, a lover or in a wedding scene; people who marry, are engaged
   or have children are drawn as grown people (at least 18), a child looks like a child, a parent looks older than his or
   her child; fix a mismatch.
13. CLOTHES FIT THE SITUATION: nobody wears pajamas, a nightgown or a bathrobe unless the narration says that he or she goes to
   bed, sleeps, has just woken up or lies ill in bed; everybody wears the day or work clothes of the era and job.
9. CLOTHES FIT THE JOB: the clothes of every person in "visual_en" and "others" match his or her job and class (a uniform
   only on a soldier or guard); fix a mismatch.
10. KILLING AND GHOSTS: a death by a knife shows the knife and a small red stain at the wound (not gory), never a person who
   just sleeps; a ghost or spirit is a translucent glowing figure shaped like the person, not a halo or a light.
8. BODIES: every person has one head, two arms, two hands; nothing is planned that could show a missing head or an extra hand.
18. ACTION: every person in \"visual_en\" does a concrete body action of the narration (a body verb: running, pulling, reaching,
   kneeling, turning...), never only stands, sits or poses; rewrite a plan where people just stand.
19. VEHICLE ANIMALS: a carriage, coach, cart, wagon, chariot or sleigh in the plan always has its horses (or other animals)
   harnessed in front of it, written in \"visual_en\", \"must_show\" and \"creatures_en\"; add them when they are missing.
20. ONE FACE, NATURAL BODY: no second face or face-like shape on any head, hat, clothes or wall; natural proportions (long legs,
   small head, normal hands).
21. FIGURATIVE CREATURE WORD: when "hints" has "figurative_not_creature" (or the narration only says «monstrous», «giant-like» or
   «dragon-like» about a storm, a wave, a wind, a night...), the plan shows that real thing (a violent storm, towering waves, dark
   clouds) and has NO monster, giant, dragon or creature anywhere (not in "creatures_en", "must_show", "event_en", "visual_en"): remove it.
22. SEA: a person at sea is INSIDE the boat or ON THE DECK of the ship, never walking or standing on the water or on the waves; when
   "hints" has "goes_to_sea_by_ship_or_boat", the vessel is out on the open water with the person aboard, never the person on the
   shore, a beach or a dock.
23. DESERTED ISLAND: when "hints" has "alone_on_island", the plan has only the island (sand, rocks, scrub, palm trees, sea) and the
   person alone: no other person or figure anywhere, no street, houses, village or town; "others" is empty.
24. FEET AND HANDS: feet are hidden or both flat side by side, each in exactly one shoe (never doubled shoes, never crossed or overlapping
   legs), hands simple; rewrite a plan that asks for a walking stride, crossed legs or many hands.
25. KEY EVENT: when an item has "heart_event": true, its "event_en" and "visual_en" show that event itself with everyone who takes part in it
   and its visible result; a plan where the main character only stands beside another person who has no part in the event is rewritten.
26. GROUP OF ONE KIND: three or more people of one kind (wizards, witches, soldiers, guards, brothers...) are listed one by one in "others",
   each with its own age, face, hair, beard, hat and clothes colors; never one phrase such as "three wizards".
27. PERSON WITH AN ANIMAL: the person and the animal are two separate figures with a gap between them; the animal has its own animal head; the person is
   shown from the waist up and does not ride unless the sentence says so; never a person's face mixed with the animal's face.
28. FIGHT: two large fighters in side view with a gap between them, each with ONE whole straight weapon in ONE hand; the weapons never cross or touch.
For a plan WITHOUT a mistake return {{"i": n, "ok": true}}. For a plan WITH a mistake return {{"i": n, "ok": false,
"problem": "short", "fix": {{...}}}} where "fix" holds ONLY the fields that change, among: "event_en", "visual_en"
(English, 105 to 130 words, starts with the shot type, written again completely whenever the people or the event change),
"people_en", "must_show", "characters_present" (names exactly as in the characters), "others" (one short English
description per unnamed person), "roles", "creatures_en".
Return JSON {{"checks": [...]}} with one item per plan, in the same order.
Plans: {json.dumps(rows, ensure_ascii=False)}"""
    try:
        out = gemini_json(prompt, minutes=8, models=WRITE_MODELS)
    except GeminiQuotaExhausted:
        raise
    except GeminiBlocked as e:
        print("Plan review skipped (blocked):", e, flush=True)
        return vis
    except Exception as e:  # noqa: BLE001
        print("Plan review skipped:", e, flush=True)
        return vis
    fixed = 0
    for c in out.get("checks") or []:
        try:
            k = int(c.get("i"))
        except (TypeError, ValueError):
            continue
        fx = c.get("fix")
        if k not in idx or c.get("ok") is not False or not isinstance(fx, dict):
            continue
        v = vis[k]
        if isinstance(fx.get("visual_en"), str) and len(fx["visual_en"].split()) >= 25:
            v["visual_en"] = " ".join(fx["visual_en"].split())
        for key in ("event_en", "people_en"):
            if isinstance(fx.get(key), str) and fx[key].strip():
                v[key] = " ".join(fx[key].split())
        if isinstance(fx.get("must_show"), list):
            v["must_show"] = _str_list(fx["must_show"], 5) or v.get("must_show", [])
        if isinstance(fx.get("others"), list):
            v["others"] = _str_list(fx["others"], 3)
        if isinstance(fx.get("creatures_en"), list):
            v["creatures_en"] = _str_list(fx["creatures_en"], 3)
        if isinstance(fx.get("roles"), dict):
            v["roles"] = fx["roles"]
        if isinstance(fx.get("characters_present"), list):
            ok = [n for n in fx["characters_present"] if n in names]
            v["characters_present"] = ok[:MAX_PEOPLE + 1]
        fixed += 1
        print(f"Plan review: picture plan {k} rewritten - {str(c.get('problem') or '')[:120]}", flush=True)
    print(f"Plan review: {len(idx)} plans read, {fixed} rewritten before drawing.", flush=True)
    return vis


PLAN_CHUNK = int(os.environ.get("AZIM_PLAN_CHUNK") or 14)


def _plain_plan(it, scenes):
    """A part whose plan could not be made: a plain picture from the script of its own paragraph (no Gemini call)."""
    sc_ = scenes[it["scene"]] if it["scene"] < len(scenes) else {}
    act = " ".join(str(sc_.get("action_en") or "").split())
    return {"visual_en": f"Medium-wide shot. {act} Place: {' '.join(str(sc_.get('setting_en') or '').split())}",
            "event_en": act, "characters_present": sc_.get("characters_present") or [], "kind": "event"}


def plan_in_parts(prompt, items, scenes):
    """The picture plan of a LONG video in one answer is cut off or has the wrong number of items, and then every picture falls
    back to a generic one. Up to PLAN_CHUNK parts it is ONE call (as before); more parts go in consecutive pieces. A piece that
    fails is asked once more; a piece that still fails gets plain pictures from the script of its own paragraph (no extra call)."""
    head, sep, _ = prompt.rpartition("Parts: ")
    n_all = len(items)

    def valid(out, n):
        return (isinstance(out, list) and len(out) == n and all(isinstance(v, dict) and isinstance(v.get("visual_en"), str)
                                                                  and v["visual_en"].strip() for v in out))

    def ask(sub):
        """The answer is matched by the number "i" of every item: a cut-off or short answer keeps what is good, and only the
        MISSING parts are asked again (one more call at most), so one bad answer no longer turns every picture of the video
        into the same plain picture of the characters."""
        got, pending = {}, list(sub)
        for attempt in range(2):
            p = head.replace(f"with exactly {n_all} items", f"with exactly {len(pending)} items") + sep + json.dumps(pending, ensure_ascii=False)
            try:
                out = gemini_json(p, minutes=10, models=CHEAP_MODELS)["visuals"]
            except (GeminiBlocked, GeminiQuotaExhausted):
                raise
            except Exception as e:  # noqa: BLE001
                print(f"Picture plan piece failed ({str(e)[:80]}).", flush=True)
                out = None
            if isinstance(out, list):
                if valid(out, len(pending)):
                    for it, v in zip(pending, out):
                        got[it["i"]] = v
                else:
                    ids = {it["i"] for it in pending}
                    for v in out:
                        try:
                            k_ = int(v.get("i"))
                        except (AttributeError, TypeError, ValueError):
                            continue
                        if k_ in ids and isinstance(v.get("visual_en"), str) and v["visual_en"].strip():
                            got[k_] = v
                    print(f"Picture plan piece had {len(out)} items for {len(pending)} parts: {sum(1 for it in pending if it['i'] in got)} usable.",
                          flush=True)
            pending = [it for it in sub if it["i"] not in got]
            if not pending:
                return [got[it["i"]] for it in sub]
        if len(got) >= len(sub) // 2:        # most of the piece is good: the few missing parts get plain pictures
            return [got.get(it["i"]) for it in sub]
        return None
    if n_all <= PLAN_CHUNK:
        out = ask(items)
        if out is None:
            raise ValueError("the picture plan could not be made")
        return [v if v else _plain_plan(it, scenes) for v, it in zip(out, items)]
    def ask_split(sub):
        out_ = ask(sub)
        if out_ is None and len(sub) >= 6:
            mid = len(sub) // 2
            print(f"Picture plan: a piece of {len(sub)} parts failed: it is asked in two halves.", flush=True)
            a_, b_ = ask_split(sub[:mid]), ask_split(sub[mid:])
            a_ = a_ if a_ is not None else [None] * mid
            b_ = b_ if b_ is not None else [None] * (len(sub) - mid)
            return list(a_) + list(b_)
        return out_
    result, k = [], 0
    pieces = max(1, round(n_all / PLAN_CHUNK))
    size = -(-n_all // pieces)
    while k < n_all:
        sub = items[k:k + size]
        out = ask_split(sub)
        if out is None:
            print(f"Picture plan: pieces {k}-{k + len(sub) - 1} use plain pictures of their paragraphs.", flush=True)
            out = [_plain_plan(it, scenes) for it in sub]
        result += [v if v else _plain_plan(it, scenes) for v, it in zip(out, sub)]
        k += len(sub)
    return result


_CONNECT = {"و", "با", "به", "از", "برای", "تا", "یا", "هم"}


def _name_patterns(chars):
    pats = []
    for c in chars:
        n = str(c.get("name") or "").strip() if isinstance(c, dict) else ""
        if not n:
            continue
        parts = [w_ for w_ in re.findall(r"[A-Za-z][A-Za-z'’\-]+", n) if len(w_) >= 3 and w_.lower() not in ("the", "and", "von", "van")]
        pats.append((n, [re.compile(rf"(?<![A-Za-z]){re.escape(w_)}(?![A-Za-z])", re.I) for w_ in (parts or [n])]))
    return pats


def split_beats_by_names(beats, chars, per=None):
    """Free check in code (no Gemini call): one picture shows at most MAX_PEOPLE people with a clear face. When one part of the
    narration names MORE characters than that, the part is cut into several pictures (before the name that would be the third),
    so every character whose name is spoken is also SEEN while his or her name is spoken."""
    per = per or MAX_PEOPLE
    pats = _name_patterns(chars)
    if not pats:
        return beats
    out = []
    for b in beats:
        words = b.split()
        trig = []
        for w_ in words:
            hit = None
            for n, ps in pats:
                if any(p_.search(w_) for p_ in ps):
                    hit = n
                    break
            trig.append(hit)
        if len(set(t_ for t_ in trig if t_)) <= per or len(words) < 8:
            out.append(b)
            continue
        pieces, start, seen = [], 0, []
        for i, w_ in enumerate(words):
            t_ = trig[i]
            if t_ and t_ not in seen and len(seen) == per:
                cut = i
                while cut - 1 > start and words[cut - 1].strip("،,.") in _CONNECT:
                    cut -= 1
                pieces.append(words[start:cut])
                start, seen = cut, []
                for k_ in range(cut, i):
                    if trig[k_] and trig[k_] not in seen:
                        seen.append(trig[k_])
            if t_ and t_ not in seen:
                seen.append(t_)
        pieces.append(words[start:])
        merged = []
        for pc in pieces:
            if merged and len(pc) < 3:
                merged[-1] = merged[-1] + pc
            else:
                merged.append(pc)
        if len(merged) > 1 and len(merged[0]) < 3:
            merged[1] = merged[0] + merged[1]
            merged.pop(0)
        out.extend(" ".join(m_) for m_ in merged if m_)
    return out or beats


def wrap_event_choices(spine, n=4):
    """Real events of the story (its heart: climax, turning points, weight 5, the ending) that the pictures of the closing wrap-up
    must show. The wrap-up talks about the whole story and its meaning, so a picture planned from its words alone becomes a generic,
    unrelated picture (user complaint, Dec 10, 2026): every wrap-up picture is a real moment of the story instead."""
    evs = [e for e in ((spine or {}).get("events") or []) if isinstance(e, dict) and e.get("what_en")]
    prot = protected_events(spine)
    heart = [e for e in evs if e.get("id") in prot or int(e.get("weight") or 3) >= 5]
    pool = heart or sorted(evs, key=lambda e: -int(e.get("weight") or 3))[:n]
    return [" ".join(str(e.get("what_en")).split())[:200] for e in pool][-n:]


def align_visuals(data, book, src=None):
    """Step D: write ONE picture for EVERY beat (about 2 sentences) of the FINAL narration (skipped if it fails).
    Every picture shows the REAL place of ITS moment of the story (taken from the source and from a fixed list of
    places), with rich foreground / middle / background details, and the people in it are large enough for clear faces."""
    scenes = data["scenes"]
    chars = data.get("characters", [])
    places = data.get("locations") or []
    if src and not SRC_LOWER["t"]:                      # the figurative-word check needs the source text (does the book have a monster?)
        SRC_LOWER["t"] = (str(src.get("text") or "") + " " + json.dumps(data.get("spine") or {}, ensure_ascii=False)).lower()
    if not places and src:
        places = design_places(book, src, data.get("era_en", ""))
        data["locations"] = places
    items, ctx = [], []
    spine_ = data.get("spine") or {}
    infer_deaths(spine_.get("events") or [], chars)
    ev_by_id_ = {e["id"]: e for e in (spine_.get("events") or []) if isinstance(e, dict) and "id" in e}
    dead_names = []                                      # characters who died in an earlier paragraph
    for i, s in enumerate(scenes):
        s.pop("beat_visuals", None)
        if s.get("cast_names"):
            sents = split_sentences(s["narration_fa"])
            if len(sents) == len(s["cast_names"]):
                s["beats"] = sents
                s["beat_visuals"] = [cast_visual(chars, n) for n in s["cast_names"]]
                continue
            s.pop("cast_names")                       # sentences were changed: treat as an ordinary paragraph
        s["beats"] = split_beats_by_names(make_beats(s["narration_fa"], beat_words_of(s, data.get("spine"))), chars)
        ctx.append({"scene": i, "part": s.get("part", "story"), "full_paragraph_fa": s["narration_fa"], "place_hint_en": s.get("setting_en", ""),
                    "mood_hint_en": s.get("mood_en", ""), "source_en": s.get("source_en", ""),
                    "key_events_en": key_events_of(s, spine_), "already_dead": list(dead_names)})
        for x_ in (s.get("ev_ids") or []):
            for nm_ in ((ev_by_id_.get(x_) or {}).get("dies") or []):
                if nm_ not in dead_names:
                    dead_names.append(nm_)
        for j, b in enumerate(s["beats"]):
            items.append({"i": len(items), "scene": i, "part": s.get("part", "story"), "narration_fa": b,
                          **({"heart_event": True} if key_events_of(s, spine_) else {})})
    for k, it in enumerate(items):                     # neighbours: pronouns ("he", "she") and the place continue from them
        it["previous_part_fa"] = items[k - 1]["narration_fa"] if k else ""
        it["next_part_fa"] = items[k + 1]["narration_fa"] if k + 1 < len(items) else ""
        fw_ = figurative_words(it["narration_fa"])
        if fw_:
            it["figurative_not_creature"] = fw_              # these Persian words only describe size or force: no monster
        if island_alone_hint(it["narration_fa"]):
            it["alone_on_island"] = True
        if _VOYAGE.search(DIAC.sub("", it["narration_fa"]).replace("\u200c", " ")):
            it["goes_to_sea_by_ship_or_boat"] = True
    wrap_ev_ = wrap_event_choices(spine_)
    if wrap_ev_:
        w_k = 0
        for it in items:                               # the closing wrap-up: every picture is a REAL event of the story
            if it.get("part") in ("wrap", "analysis"):
                it["wrap_must_draw_event_en"] = wrap_ev_[w_k % len(wrap_ev_)]
                w_k += 1
    place_ids = [x["id"] for x in places]
    source_block = f"\nSOURCE TEXT (the truth about who is where and when):\n{src['text']}\n" if src else ""
    prompt = f"""You are a film storyboard artist and a production designer. Below are the FINAL Persian narration parts, in
order, of a video that summarizes the book "{book['title_en']}" by {book['author_en']} (era and place: {data.get('era_en', '')}).
While each part is read aloud (about 15 to 20 seconds, 3 to 4 sentences), ONE wide horizontal picture is shown. For EACH part write the
picture so that it illustrates the exact content of THAT part: a viewer who sees only the picture understands what is being said and
where it happens. Every named person is DOING the action of the sentences with the whole body (hands, posture, eyes), never just standing. NEVER invent a monster, ghost,
demon, creature or person that the story does not have: words like uproar, commotion, noise, fear or chaos are NOT creatures; draw the characters of the story
doing something instead. The picture must COVER ALL the sentences of its part: the main event of the part large in the middle, and what the
other sentences mention (the creatures, objects and places, a visible trace of what happened just before) in the foreground and the
background, without crowding: a clean, tidy, finished composition with rich details, every figure complete (no cut or doubled parts).
{source_block}
PLACES OF THE STORY (fixed, always drawn the same way): {json.dumps(places, ensure_ascii=False)}

Return JSON: {{"visuals": [{{"i": 0, "text_en": "...", "kind": "event", "location": "...", "characters_present": ["..."], "shot": "...", "event_en": "...", "must_show": ["..."], "creatures_en": ["..."], "people_en": "...", "others": ["..."], "roles": {{"Name": "..."}}, "time_en": "", "emotion_en": "...", "visual_en": "...", "gentle_en": "...", "event_card": {{"doers": "...", "action": "...", "receiver": "...", "object": "...", "place": "...", "result": "..."}}}}, ...]}}
("event_card" ONLY for an item with "heart_event": true, otherwise leave it out)
with exactly {len(items)} items, in the same order.

Rules:
- "text_en": a faithful English translation of THIS part, only what the Persian says (nothing added, nothing left out).
  Write it FIRST: the picture is drawn from this text, not from your idea of the book.
  A Persian creature word used as an ADJECTIVE or a comparison (هیولایی, هیولاوار, هیولاگونه, غول پیکر, غول آسا, اژدها گونه, دیو آسا) only tells the
  SIZE or FEROCITY of what it describes: translate it with a plain word (terrible, violent, enormous, fierce), never with «monster»,
  «monstrous», «giant» or «dragon».
- "kind": ALWAYS "event", whatever the part talks about: the opening (also when it names the novel and its author: draw the
  first place of the story with the main hero), the heroes, the story AND the closing wrap-up (a wrap-up sentence about the
  whole story or its central idea is drawn as an event: the main hero in the key situation of the story, in its main place).
  Never draw a writer, a writing desk or a book. A part whose "part" is "wrap" carries "wrap_must_draw_event_en": its "event_en" MUST be
  exactly that real event of the story, with the people who really took part in it, in its real place (the wrap-up words are about
  the whole story or its meaning, so they never decide the picture): never a generic, symbolic or unrelated picture, never a row of
  standing people, never a person, place or object that does not occur in that event.
- "location": the id of the place (from PLACES OF THE STORY: {json.dumps(place_ids)}) where THIS part really happens.
  FIRST read the sentence: when it names or clearly implies a place (a kitchen, a river, a ship's deck, a courtroom, a road,
  a field, a bedroom...), that is the place and "visual_en" draws exactly that place; the fixed list only lends its
  materials and details when it holds the same kind of place. When the sentence names no place, the story is still where the
  previous part was (use "previous_part_fa" and the paragraph); it changes only when the story moves (a journey, a new
  chapter, a flashback). Never pick a place only because it looks nice, never a generic place. If none of the listed
  places fits, write "other" and describe the real place in "visual_en".
- "event_en": ONE English sentence (6 to 14 words) with the central EVENT of this part, as a picture: who does or
  suffers what (for example "a woman is pulled out of the river by two fishermen"). This is the first thing a viewer must
  see. Take it from the sentence itself: what HAPPENS in the sentence (a death, a fight, a meeting, a departure, a
  discovery, a betrayal, a wedding, a trial...) is drawn as that very event, never replaced by a calm unrelated scene or
  a symbol. A death or a killing is shown in a storybook way that is unmistakable: the body collapsed on the ground or on the bed,
  the WEAPON of the story visible (a knife in the hand of the killer, in the body or fallen beside it), a small dark red
  stain on the clothes at the wound, the shocked or grieving people around, a dark mood; the wound is clear but never
  gory (no open flesh, no pools of blood). A person killed by a knife is never drawn as someone who just sleeps.
  GHOSTS AND SPIRITS: a ghost, soul or apparition is drawn as a pale, translucent, softly glowing FULL FIGURE with the
  shape, face and clothes of that person (he or she is counted in "people_en"), floating or standing; never only a halo,
  a light or a mist.
- "must_show": 3 to 5 short English phrases: the concrete things that the sentences of THIS part name or clearly imply
  (people with their NUMBER, objects, features of the place, the action). Every one of them must be visible in the picture,
  so "visual_en" contains all of them. Never add anything that the part does not say.
- "people_en": ONE English sentence with the EXACT number and kind of people who are in the picture, counted from the
  sentence and from the SOURCE TEXT, ending with "nobody else" (for example "exactly 2 people: the young mother and her only
  child, a small boy, nobody else"). «a mother and her child» is ONE adult and ONE child; when the source says that she has
  one child, a second child is NEVER drawn; a crowd, a family or any other person appears only when the part says so.
  Kind "author": "exactly one person, seen only from behind".
- "others": (when two or more unnamed people share a picture, each gets his OWN description with a different age, hair, build and clothes colors: they must never look alike); an EMPTY LIST by default; a person is listed ONLY when the Persian part itself names or clearly implies him or her (a rescuer, a doctor...); NEVER invent a bystander, servant, child, relative or crowd. When there is one: a list with ONE short English description for EVERY person of the picture who is NOT in "characters_present"
  (a rescuer, a doctor, a neighbour, a soldier, a child of the crowd...): gender, age, hair color, build and clothes (color
  and kind) that fit his or her JOB (a soldier in uniform, a doctor in a dark coat; never a uniform on a non-soldier). Each of them must look completely different from every named character and from each other: another hair
  color, other clothes colors and another age or build (the rescuer never looks like the person who is rescued, a stranger
  never looks like the hero). Empty list when there is nobody else.
- PICTURE BY KIND. "event": as described above (also for the opening, the heroes part and the wrap-up). "author": the world of
  the WRITER in the time when the book was written (not the time of the story): a writing desk with a pen and
  manuscript pages, a lamp, a window that shows the writer's town and country, the writer seen ONLY from behind or as a
  silhouette (never a face, never a portrait of a real person); write that time and place in "time_en". "time_en" is empty
  for "event".
- "emotion_en": the FEELING of the people in THIS moment, from the situation and the place, as what the FACE shows: for each
  person with a visible face 6 to 14 English words, e.g. "the mother: wide frightened eyes, raised eyebrows, trembling
  mouth; the boy: tears on his cheeks, lowered eyebrows". Use the right face for the feeling: worry (eyebrows drawn together
  and up, tense lips), fear (wide eyes, open mouth, pale face), joy (a real smile, raised cheeks, bright eyes), sadness (lowered
  eyebrow corners, wet eyes, downturned mouth), anger, shock, relief, calm. The feeling comes from the sentence and from the
  mood of the place (a happy meeting is a bright place with smiles; a loss is a dim place with sad faces); never a neutral
  face unless the moment is neutral.
- "roles": an object that maps EVERY name in "characters_present" to 4 to 12 English words: his or her role in THIS picture and
  what that person does, WHO does it to WHOM, exactly as the sentence says (for example "the mother, sitting at the bed
  and nursing her sick daughter" and "the sick daughter, lying in the bed"). Never swap who gives and who receives
  (caregiver and patient, parent and child, killer and victim, speaker and listener).
- "heart_event": when an item has "heart_event": true it shows an IMPORTANT event of the story (climax, turning point, death, fight, discovery,
  the ending): its "visual_en" is the most detailed of all, 140 to 170 words: the exact moment of the action in progress, the faces with
  the clear feeling of the moment, 6 to 8 foreground objects of THIS moment, the trace of its cause (what just happened), the light, the
  weather and the mood, and every person fully busy with the event; never a calm or empty picture for it. It also has "event_card": six SHORT English phrases (doers, action, receiver, object, place, result = what is visibly left after the action) that the drawing follows exactly; the picture shows the DECISIVE ACTION, and when the part tells a cause AND its result, the result is left to the next picture (never both crammed into one). EVERY person in it takes part in the event (the one who does it and the one it happens to), and its cause, action and visible result are drawn with their own objects: the main character is never drawn merely beside another person who has nothing to do with the event.
- "visual_en": English, 105 to 130 words (140 to 170 for "heart_event"). It STARTS with the shot type, then the event of "event_en" with the people doing it,
  then the PLACE in three layers: (1) the foreground: 4 concrete objects of THIS moment, each with its color and state; (2) the
  middle ground: the architecture or landscape around the people with its materials, colors and 6 to 8 characteristic details
  copied from the place description of the chosen location (furniture, machines, windows, doors, trees, walls, floor, tools...);
  (3) the background: what is far away, the sky, the weather. Then the time of day, the season, the direction and color of the
  light and the atmosphere (dust, mist, rain, smoke, steam, reflections, sparks, shadows). Write it DENSE and telegraphic
  (nouns with their colors and states, no filler words such as "there is"): the picture text has a strict length limit, so
  the most important things come FIRST (the event, then what the people do, then the foreground, middle ground and
  background) and the light and atmosphere come last in a few words. NO unnamed people in
  the background unless the part itself names them (a crowd, soldiers, villagers...); then they are counted in
  \"people_en\". Otherwise \"visual_en\" ends with: no other person anywhere in the picture. Everything belongs to the era of the story; nothing modern in an old story.
- EVENT DETAILS (very important): the picture tells the event of its sentence with its small concrete details: the exact action of each
  hand and body, the object that is used or touched, the traces of what just happened (spilled, broken, wet, burning, torn), the
  weather and the light, and at least 3 characteristic details of THIS place. Never a bare background and never a calm
  generic scene.
- INNER ESCAPE IS NOT RUNNING: «فرار / گریز از» a feeling or a thing that is not a pursuer (a failed love, grief, shame, the past,
  loneliness, poverty, a duty) is drawn as a sad person who walks slowly, sits alone or travels, never as a person who runs.
  Running or fleeing is drawn only when the sentence says that a person physically runs away from something that chases him.
- AGE: every person keeps the age of his or her character sheet in every picture; a child is drawn only when the sentence names a
  child or a childhood.
- ACTION POSES (very important): every person is caught IN THE MIDDLE of a concrete body action of THIS sentence, never standing or
  posing: write for each person a body verb in "visual_en" and in "roles" (climbing, pulling, pushing, reaching,
  gripping, kneeling, turning, bending, leaning, pointing, carrying, hiding, falling, embracing...), with the whole body, the head
  and the eyes turned toward what happens; an emotion-only or talking sentence is shown by a leaning, turning, stepping or
  gesturing body, never a straight standing pose.
- VEHICLES AND ANIMALS THAT MOVE THEM (very important): a carriage, coach, cart, wagon, chariot or sleigh is ALWAYS drawn with its
  horses (or other animals) harnessed in FRONT of it, whole and clearly visible with four legs each, and they are listed in
  "creatures_en" and "must_show"; a moving carriage never has no horse. A ship has its sails or smoke, a car its wheels.
- ONE FACE PER HEAD AND NATURAL PROPORTIONS: "visual_en" never has a second face, a face-like shape, a mask or a portrait on a
  forehead, hat, shirt, shadow or wall; every person has natural proportions (long legs about half of the body height, a small
  head, normal hands and feet), and a character is never described with short legs or oversized parts.
- MOMENT MATCH (very important): the picture shows the ONE most important moment of the part: the event told by its main verb,
  at the instant when it is easiest to see (the door opening, the hand pushing, the ship exploding), and the RESULT of the action
  is visible (an open door, a fallen cup, smoke, a broken window). Every concrete thing that the Persian part names (people and
  their number, objects, animals, vehicles, place, weather, time of day, season, direction of the movement) is visible. A
  thought, a plan or a feeling is shown by the faces, the pose and a concrete object of the story, never by a symbol or a calm
  unrelated scene. When a part tells two events, draw the later and more important one, with the trace of the first one.
- FIGURATIVE SENTENCES: when the part says something with a figure of speech (a metaphor, a personification, an idiom, a
  euphemism: for example a ship that «kills itself»), draw the REAL event behind it, judged from "text_en", the SOURCE TEXT and
  the story, never the literal impossible image.
  Example: «طوفان سخت هیولایی در دریا» is a terrible storm at sea: draw towering dark waves, black clouds, lightning and the vessel tossed
  on the water, NEVER a monster. When a part has "figurative_not_creature", the Persian words listed there are NOT creatures (they only
  describe the size or fury of a storm, a wave, a wind, a night...): no monster, giant, dragon or creature in "creatures_en",
  "must_show", "event_en" or "visual_en" for them.
- SAME AGE EVERYWHERE (very important): every named character is drawn at exactly the age of his or her look sheet in EVERY picture, never as a child in one picture and as a grown person in another. When the narration speaks about the childhood or youth of a character, draw the place, the objects and the other people of that scene, or the adult character remembering (adult age, thoughtful face), NEVER a child version of the named character.
- AGE FIT: every person is drawn at the age that fits his or her ROLE in THIS moment (parent, bride, groom, worker, child,
  old person); a child is NEVER drawn as a bride, a groom, a lover or in a wedding dress or a wedding scene: a person who
  marries or is engaged is drawn as a young adult of at least 18 years.
- NON-HUMAN HEROES: a character whose sheet has "nonhuman": true (a shape, an animal, a robot, a creature) is drawn as WHAT IT
  IS, never as a person: no clothes, hands or hair unless its sheet says so; it keeps its own shape, size and colors in every
  picture; "people_en" counts it as a character («exactly 2 characters: Square (a flat square), Hex (a hexagon), nobody
  else»); its pose and its feeling are shown by its body, its eyes and its mouth. The rules about hands, clothes and ages
  below are for human characters only.
- CREATURES AND THINGS OF THE STORY (very important): every creature, vehicle, machine, cage, fence, weapon or other thing that
  the narration names or implies and that matters for the event (a dinosaur, a monster, a wolf, a ship, a cage) is listed in
  "must_show" and DRAWN, large and clearly, in the place where it is. In a story about dinosaurs the dinosaurs appear in every
  picture that speaks of them: never a picture of only the people while the sentence tells about a creature.
- EVENTS MUST BE SEEN: when the narration tells an attack, a chase, a fall, a capture, a trap, a death, a rescue, a fight or any
  other EVENT, the picture shows that very event happening (the attacker, the victim in danger, the movement, the place), not
  the people standing calmly. A violent event is shown by the THREAT and its RESULT without gore: the huge creature lunging
  with its mouth open and the people fleeing; a person trapped behind the bars of a cage; the creature rearing over the
  empty place where the person stood, a fallen hat or bag on the ground; the mourners with bowed heads, a lit candle and a flower with the creature far away; a hanging is shown ONLY by an
  empty rope above a toppled chair.
- NO EMPTY OR UNRELATED PICTURES (very important): every picture shows the people or the creature of ITS OWN sentence DOING what that sentence says,
  in the place where it happens. NEVER an empty room, an empty landscape, an empty street, a table or a chair alone, an object alone, a name or a
  text on a piece of wood or a sign, or people standing in a row. An object alone is allowed only when the sentence is only about that object, and
  even then a hand or the person who uses it is in the picture. A sentence that tells something that happens to people (a talk, a meeting, a death, a
  journey, a quarrel, a discovery) shows those people and that event.
- EXACT KIND OF CREATURE (very important): a creature is drawn as the exact kind that the story or the sentence names: an octopus has a round head
  and eight tentacles (never a shark), a dog is a dog on four legs (never a monster), a horse is a horse, a bird has two legs and wings; a
  «dangerous animal» is the real animal of the story, never an invented monster. Children are drawn as small children (their heads reach only an
  adult's waist or chest), never as grown people. A person is always smaller than the ship, the house or the door near him or her, a seated
  person has two legs, a carried person lies across the arms with no extra legs on the ground, a helmsman stands behind the ship's wheel (never inside it).
- "creatures_en": the creatures, animals, monsters, vehicles, machines, cages, fences or other THINGS that are the subject of the
  event of this part or that the part names, and that are NOT in the list of characters (a dinosaur, a wolf, a jeep, a
  cage...): each one described in 12 to 25 English words (what it is, its size compared with the people, colors, pose and
  where it is). The picture program draws them FIRST, large and clearly visible; [] only when the part has none. In a story
  about dinosaurs EVERY part that speaks of a dinosaur has it here (or among the characters), drawn big.
- PLACE MATCH (very important): the place of the picture is the place that THIS sentence names or implies (the jungle, the
  fence of the paddock at night in the storm, the control room, the laboratory, a road, a cage, a river), with its own
  materials, plants, weather, light and objects, never a generic room or the place of another part; the first words of
  "visual_en" after the shot name that place.
- "gentle_en" (ONLY for a part with an attack, a fight, a death, a trap, a chase or other danger; "" for every calm part, so the
  answer stays short): English, 50 to 80 words: the SAME event, the same creature(s), people and place (with the main details of the place and the light) as
  "visual_en", but written in the gentlest way a children's picture book would show it, so that a strict safety filter accepts it:
  no blood, no wounds, no dead body, no teeth touching a person, nobody being eaten or hit; the danger is shown by the
  creature ITSELF drawn big and clearly visible (roaring, charging, rearing, looming over the place, its whole head and body
  seen), people running, hiding, climbing or behind bars, and fear on the faces. The creature is NEVER reduced to a shadow, a
  far away dot or something outside the picture.
- KILLING IS PICTURED, VERY GENTLY (very important): when the narration tells a killing, a murder or a death by violence, the
  picture shows THAT moment in the softest storybook way: the killer and the victim in the same picture, the weapon or the threat
  visible, the victim falling or sinking down with a shocked face, the killer standing over in shadow, a dark and sad mood; NO
  blood, NO open wound, NO gore, no explicit body. A death by illness, age, accident or suicide is told by what the LIVING do and
  see: grief on their faces, a lit candle, a flower, an empty chair or bed, a dropped hat or bag; a hanging is shown ONLY by an
  empty rope above a toppled chair. Never draw a body under a sheet or a person hanging. Everybody else is alive, awake and upright
  (standing or sitting), except a person who sleeps or is ill in a BED when the sentence says so.
- SAME SCALE: all people of one picture are drawn at ONE consistent scale: adults about equally tall at the same distance, a
  child clearly smaller, nobody a giant or a dwarf next to the others; the heads of everybody have the same natural size
  relative to the bodies.
- BEAUTIFUL PLACES: every place is attractive and atmospheric: strong tonal contrast from deep black to white, depth
  (foreground, middle ground, background), dramatic light and shadow and MANY fine concrete details (at least five objects,
  textures, plants, architecture, tools of the place); never a bare or dull backdrop. Every character is striking and
  attractive (a beautiful face, a graceful body, a detailed costume).
- HANDS (the picture model often draws a third hand or loses one): every person has EXACTLY two arms and two hands: each arm
  ends in ONE hand, and every hand is either calmly visible (resting at the side, on the lap, on a table, or holding one object
  against the body) or hidden behind a pocket, a sleeve or an object; NEVER a missing hand, an arm without a hand, a third hand
  or a hand that belongs to nobody. People never touch each other with their hands: no hand holding, handshakes, hugs,
  pointing fingers, crossed arms or several hands on one object; the hands of different people stay apart.
- CLOTHES FIT THE SITUATION: everybody is dressed for THIS moment: day clothes or work clothes of the era and the job; a coat,
  hat, scarf or gloves where the weather is cold; nightwear ONLY when the part says that a person goes to bed, is asleep, has
  just woken up or lies ill in bed. Never pajamas, a nightgown or a bathrobe for a person who walks, talks, works, travels or
  fights.
- THE PLACE OF THE SENTENCE (very important): when the part says where it happens (a jungle, a control room, a cage, a laboratory, a fence, a road, a kitchen), that EXACT place is drawn, even when it is not in PLACES: then "location" is "new" and "visual_en" describes that place in full (materials, colors, objects, light). The nearest place of the list is chosen ONLY when it really is the same place. The event of the part (the attack, the escape, the capture, the death, the discovery) is the MAIN thing in the picture, shown as its moment and its visible result (the fence broken, the cage closed, the jaws open, a dropped hat or bag in the grass), never a quiet portrait of people standing.
- PLACE FITS THE EVENT (very important): the place is never a neutral backdrop; its details tell the same story as the
  event and its mood. Take them from the sentence, from the SOURCE TEXT and from the place description: the objects,
  furniture, tools, architecture, weather, season, time of day and light that THIS exact event needs (a deathbed: a bed
  with rumpled sheets, a candle, a medicine bottle, drawn curtains, grey morning light; a flight: an open door, a
  dropped bag, a dark road, the moon). Write them concretely (material, color, state: worn, broken, open, lit, wet), never
  as general words like "a sad room". Details never add a person. At least 2 items of "must_show" are such details.
- NO INVENTED CREATURES (very important): a monster, ghost, dragon, giant or any other creature is drawn ONLY when the SOURCE or
  the sentence really has one. A figurative word («monster» for a bank, «wolves» for hunger, a «giant» company) is NOT a creature:
  draw the real thing behind it (people, a building, a machine, a field). Never add a creature that the story does not have. An ADJECTIVE (هیولایی, غول پیکر, غول آسا...) never creates a creature.
- THE PICTURE IS THE SENTENCE: the picture shows what THIS part says and nothing else: first find the one or two most visual facts
  of the part (who does what, where, to what) and draw exactly them, with the objects the part names; never a generic scene that
  would fit any part, never something from another part.
- FACES FIT THE MOMENT (very important): in a fight, a threat, a loss, hunger, fear, a sad or a bad situation the faces are serious,
  tense, afraid, angry or sad, with closed lips: NOBODY smiles. A smile only in a happy moment of the sentence. Say the feeling in "emotion_en".
- THE DEAD STAY DEAD: once a part tells that a character died or was killed, that character is in NO later picture (the grieving
  people are drawn without him), and he is never drawn alive after his death. The paragraph context lists them in "already_dead":
  nobody named there is in \"characters_present\", in \"people_en\", in \"others\" or anywhere in the picture text (a memory of him is
  drawn as an object of his: a hat, a chair, a grave, never as the living person).
- KEY EVENTS (very important): when the paragraph context has \"key_events_en\", those events are the BACKBONE of the story. Everybody drawn takes part in the event; the main character is never drawn merely beside someone unrelated to it. The FIRST picture of
  that paragraph shows that event itself: its action and its visible result, with the people or the creature that do it, in the place where it
  happens (the way the part tells it), never a calm picture of a place or of people standing.
- AT SEA (very important): when the sentence is at sea (a boat, rowing, fishing, the open water, a fish or a shark), the picture is
  AT SEA: water and sky all around, NO shore, beach, harbor or hut (the shore only when the sentence itself says the person is on
  the shore); every person is INSIDE the boat, or ON THE DECK of the ship when the story has a ship, with the whole vessel visible (nobody ever
  stands, walks or floats on the water or on the waves, not even in a storm);
  every fish, shark and whale is IN the water (never in the sky or the air); a person and a shark are two separate figures, each with
  its own head and its own body, and a shark never has a person's face.
- THE HIGH POINTS MUST BE SEEN (very important): the biggest moments of the story (the fight with an animal, the catch of a giant
  fish, a duel, a chase, a rescue, a storm, the final blow) are the reason people watch: EVERY sentence that tells such a moment gets
  its own picture that SHOWS the action itself with the creature or the opponent large and clearly visible next to the person
  (the person pulling the line while the giant fish leaps from the water; the person striking at the shark with a harpoon while the
  shark rises beside the boat), never a calm picture of a place or of the person alone. Show it by the action, without blood.
- GOING TO SEA (very important): when the part says that a person sails away or goes to sea by ship or boat (the part has
  "goes_to_sea_by_ship_or_boat"), the picture shows the vessel under way on the open water with that person ON it (on the deck or inside
  the boat); never the person on the shore, a beach, a dock or in a harbor. The shore is drawn only when the sentence itself says the
  person stays on land or waits at the harbor.
- A STORM AT SEA: dark towering waves, black clouds, lightning, spray, the vessel tossed on the swell with the people holding on to it.
- DESERTED ISLAND (very important): when a part has "alone_on_island" (a deserted, empty or far-away island, or the person is alone on
  it), the picture shows ONLY that island: sand, rocks, scrub, palm trees, driftwood and the sea around it, with the person completely
  alone: "people_en" is exactly one person (or only the named characters of the part), "others" is an empty list, and "visual_en" has no
  crowd, no figures behind or far away, no street, no alley, no houses, no village or town, no market. A deserted island is never
  drawn as a town.
- FEET AND SHOES (the picture model often doubles shoes and bends feet and hands): plan every person so that the feet and hands are EASY
  to draw: a shot from the waist or the knees up, or the feet hidden behind a foreground object (rocks, grass, sand, a rail, a table,
  breaking waves); when feet are visible both stand flat and side by side, each foot in exactly one plain shoe, one pair per person;
  never a walking stride with crossed or overlapping legs; hands simple (one object, resting, or hidden).
- "shot" is exactly one of {json.dumps(SHOTS)}. Two neighbouring pictures NEVER use the same shot.
- {FRAMING}
- {POSE}
- EVERY CHARACTER OF THE SENTENCE IS IN THE PICTURE: every character who is named in the part, or is meant by "he", "she",
  "they", "his", "her" or "the two of them" (look at "previous_part_fa" to know who is meant), is listed in
  "characters_present" (names exactly as in the characters list) AND is doing something visible in the picture. When the
  sentence names more than 2 characters, list the 2 most important (only they get large clear faces) and show the
  others in "others" as small figures far away or seen from behind, or as a small crowd. Write only what
  the characters DO ("the boy sits alone on a bench"): their fixed look is added automatically, so never write their
  faces, ages, bodies or clothes, and never write names or book titles in the picture description.
- LEGS: when 2 or more people stand or walk close together, use a medium shot from the waist up or hide the legs behind
  furniture, a table, a wall or a cart; full-body shots only for ONE person (crossed or overlapping legs of several people
  are drawn wrongly: a third leg appears).
- HANDS (very important, the picture model often draws a third hand): plan every person with hands that are EASY to draw:
  either both hands clearly separate and doing ONE simple action (holding one object, resting on a table or a knee, covering
  the face), or hands hidden (behind the back, in pockets or sleeves, under a shawl or a table, folded in the lap). Never plan
  two people holding or touching the same object or each other with their hands, never crossed, overlapping or interlocked
  arms, never more than one object in a person's hands, never a hand in front of the face of another person.
- BODIES: every person in the picture is a complete human: one head, two arms, two hands, two legs. When hands matter
  (writing, holding, pulling), say which hand holds what. Never plan a picture in which a body is hidden so that a head or
  a hand could look missing or doubled.
- TWO FACES AT MOST: in one picture at most 2 people have a large, clear face. Every other person (named or not) is a
  small figure far in the background or seen from behind, and "visual_en" says so. Only the people that the part really
  names or implies are drawn: never add a child, a crowd or a helper that the part does not mention.
  EXCEPTION (the viewer must SEE everybody the sentence is about): when the Persian part says that THREE people act together
  («سه نفر»، «هر سه»، three named characters in one sentence), all THREE are listed in "characters_present" and drawn whole, side by
  side, each with a different face, hair color and clothes color. When a run of sentences is about three people, the pictures take
  turns so that every one of them is seen while he or she is spoken about.
- DEC 6 RULES (errors that came back again and again): (a) a boat, ship or raft is drawn ONLY when the Persian part or its paragraph
  names one: «continued along the river» is people walking on the bank, never a boat; (b) every table, chair, bed and shelf stands on
  its own visible legs or base; (c) a monster or other creature has its own skin, fur or scales and NEVER wears human clothes; (d) a
  native hunter, a warrior or a young man or woman is a strong GROWN person, never a child; (e) a character keeps his or her gender and
  age group of the character sheet in every picture (an old man never becomes an old woman).
- VARIETY: when several parts are about the SAME place, the place stays the same (same walls, same objects, same
  landscape) but every picture shows another part of it, another angle, other light and other foreground objects; the event
  of its own sentence always stays the main thing.
- No text, letters, numbers, charts or logos. No real celebrities. No scenes copied from films.
- Do not write an art style (it is added separately).

Characters: {json.dumps(chars, ensure_ascii=False)}
Paragraphs (context): {json.dumps(ctx, ensure_ascii=False)}
Parts: {json.dumps(items, ensure_ascii=False)}"""
    try:
        vis = plan_in_parts(prompt, items, scenes)
        if len(vis) == len(items) and all(isinstance(v.get("visual_en"), str) and v["visual_en"].strip()
                                          for v in vis):
            vis = [{"visual_en": v["visual_en"].strip(), "shot": str(v.get("shot") or "").strip().lower(),
                    "event_en": " ".join(str(v.get("event_en") or "").split()),
                    "location": str(v.get("location") or "").strip(),
                    "characters_present": v.get("characters_present") or [],
                    "kind": str(v.get("kind") or "event").strip().lower(),
                    "must_show": _str_list(v.get("must_show"), 5),
                    "people_en": " ".join(str(v.get("people_en") or "").split()),
                    "others": _str_list(v.get("others"), 3),
                    "time_en": " ".join(str(v.get("time_en") or "").split()),
                    "emotion_en": " ".join(str(v.get("emotion_en") or "").split()),
                    "gentle_en": " ".join(str(v.get("gentle_en") or "").split()),
                    "creatures_en": _str_list(v.get("creatures_en"), 3),
                    "event_card": ({k_: " ".join(str(x_).split()) for k_, x_ in v["event_card"].items()
                                    if k_ in ("doers", "action", "receiver", "object", "place", "result") and str(x_).strip()}
                                   if isinstance(v.get("event_card"), dict) else {}),
                    "roles": v.get("roles") if isinstance(v.get("roles"), dict) else {}} for v in vis]
            for v, it in zip(vis, items):      # ONLY the author part is a writer picture: every other part is a story picture
                v["kind"] = "event"
            vis = diversify_visuals(vis, items, book)
            for v, it in zip(vis, items):      # a character NAMED in the sentence is always in the picture
                v["characters_present"] = force_named_characters(v["characters_present"], it["narration_fa"], chars)
            vis = review_visual_plan(vis, items, book, chars, src)        # text-only check BEFORE drawing
            for v, it in zip(vis, items):
                v["characters_present"] = force_named_characters(v["characters_present"], it["narration_fa"], chars)
                v["heart_event"] = bool(it.get("heart_event"))                # an important event keeps its flag down to the drawing prompt
            for it, v in zip(items, vis):
                v["characters_present"] = drop_substitutes(v.get("characters_present") or [], it["narration_fa"], chars)
            fix_others_in_code(vis, chars)                                # free check in code: unnamed people look different
            k = 0
            for s in scenes:
                if s.get("cast_names"):
                    continue
                n = len(s["beats"])
                s["beat_visuals"] = [{"visual_en": v["visual_en"], "event_en": v.get("event_en", ""),
                                      "location": v.get("location", ""),
                                      "characters_present": v["characters_present"],
                                      "kind": v.get("kind", "event"), "must_show": v.get("must_show", []),
                                      "people_en": v.get("people_en", ""), "others": v.get("others", []),
                                      "time_en": v.get("time_en", ""),
                                      "emotion_en": v.get("emotion_en", ""),
                                      "gentle_en": v.get("gentle_en", ""),
                                      "creatures_en": v.get("creatures_en", []),
                                      "heart_event": bool(v.get("heart_event")),
                                      "event_card": v.get("event_card") or {},
                                      "roles": v.get("roles", {})} for v in vis[k:k + n]]
                k += n
            data["visual_version"] = VISUAL_VERSION
            print(f"Visuals aligned: {len(items)} pictures for {len(scenes)} paragraphs, {len(places)} fixed places.",
                  flush=True)
    except (GeminiBlocked, GeminiQuotaExhausted):
        raise
    except Exception as e:  # noqa: BLE001
        print("Visual alignment skipped:", e, flush=True)
    return data


# ---------------------------------------------------------------- voice
def probe_duration(path):
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1", str(path)])
    return float(out.strip())


_speakers = {}
SEED = 42                 # ONE fixed seed for the whole video: another seed can sound like another voice


def get_speaker(kind, seed=SEED):
    """Load the Pocket TTS Farsi v2 model once per voice (the weights download on first use)."""
    key = (kind, seed)
    if key not in _speakers:
        from sokhanvar import Sokhanvar
        ref = reference_wav(kind)
        cfg = WORK / f"azim_sokhanvar_{kind}_{seed}.yaml"
        cfg.write_text(
            "backend: pocket_tts_farsi\n"
            "model: mehdi-hf/pocket-tts-farsi-v2\n"
            "language: fa\n"
            f"reference_audio: {ref}\n"
            "reference_seconds: 5.0\n"
            "eos_threshold: -4.0\n"
            f"seed: {seed}\n"
            "retries: 1\n"
            f"output_dir: {(WORK / 'tts_out').resolve()}\n", encoding="utf-8")
        _speakers[key] = Sokhanvar.from_yaml(str(cfg))
    return _speakers[key]


def text_variants(text):
    """The same text written in safe ways. The model needs a final full stop to know where to end.
    The last variant has no diacritics at all, in case the voice model does not like them."""
    base = " ".join(text.split())
    core = base.rstrip(" .،,;؛:!?؟…")
    v1 = core + "."                                                  # always ends with a full stop
    v2 = core.replace("\u200c", "") + "."                            # without half-spaces
    v3 = re.sub(r"[،,;؛:!?؟…«»\"'()\-]", " ", v2.rstrip("."))         # without punctuation inside
    v3 = " ".join(v3.split()) + "."
    v4 = DIAC.sub("", v1)                                            # without diacritics
    out = []
    for v in (v1, v2, v3, v4):
        if v not in out:
            out.append(v)
    return out


REPORT_FILE = ROOT / "azim_voice_report.txt"
REWRITTEN = []            # (original sentence, spoken sentence) pairs, used to keep the subtitles equal to the voice


def note(msg):
    """Print and keep a line in the voice report (uploaded as an artifact by the workflow)."""
    print(msg, flush=True)
    try:
        with open(REPORT_FILE, "a", encoding="utf-8") as f:
            f.write(msg + "\n")
    except OSError:
        pass


def suspicious(text, dur):
    """A generation whose length does not fit its words is probably babble or cut speech."""
    words = len(text.split())
    if words < 6:
        return False
    per_word = dur / words
    return per_word < 0.22 or per_word > 0.9


def tts_try(text, kind, out_wav):
    """Read one text with Pocket TTS (always the same seed). Tries several written forms of the text."""
    last = "unknown error"
    for variant in text_variants(text):
        try:
            get_speaker(kind).synthesize(variant, str(out_wav))
            if out_wav.exists() and out_wav.stat().st_size > 2000:
                dur = probe_duration(out_wav)
                if not suspicious(variant, dur):
                    return
                last = f"length cap: suspicious duration {dur:.1f}s for {len(variant.split())} words"
            else:
                last = "empty audio file"
        except Exception as e:  # noqa: BLE001
            last = str(e)
        note(f"  TTS rejected: {variant[:60]} -> {last[:90]}")
        if "ezafe" in last:
            raise RuntimeError(f"Pocket TTS failed: {last}")   # deterministic: other forms do not help
    raise RuntimeError(f"Pocket TTS failed: {last}")


def rewrite_sentence(text, strong=False):
    """Ask Gemini to say the same thing in simpler, shorter sentences (used when the voice cannot read a sentence)."""
    prompt = f"""Rewrite this Persian sentence for a voice engine that cannot handle long noun chains.
Keep exactly the same meaning and information. Use {"2 to 3 very short sentences (each at most 6 words)" if strong else "1 or 2 short, simple sentences (each at most 10 words)"},
spoken Iranian Persian, correct grammar and half-spaces. Avoid more than two consecutive ezafe links
(noun of noun of noun), avoid commas inside noun phrases, keep any English-letter name exactly as it is, no other
Latin letters, no digits, no brackets. Keep all vowel marks (diacritics) of the words you keep.
Return JSON: {{"text": "..."}}
Sentence: {text}"""
    try:
        out = gemini_json(prompt, minutes=3, models=CHEAP_MODELS).get("text", "").strip()
        return out if out and out != text else None
    except Exception as e:  # noqa: BLE001
        print("Rewrite skipped:", e, flush=True)
        return None


def tts_pieces(text, kind, out_wav, level=0, skip=False, rewrites=2):
    """Whole text first; if it fails: sentences (up to 2 simpler rewrites), then phrases, then word groups."""
    if not skip:
        try:
            tts_try(text, kind, out_wav)
            return [out_wav]
        except RuntimeError:
            pass
    if level == 1:
        for k in range(rewrites):
            new = rewrite_sentence(text)
            if not new:
                continue
            note(f"  REWRITE: {text[:70]}\n        -> {new[:70]}")
            try:
                files = tts_pieces(new, kind, out_wav.with_name(f"{out_wav.stem}_rw{k}.wav"),
                                   level=0, rewrites=0)
                REWRITTEN.append((text, new))
                return files
            except RuntimeError:
                continue
    if level == 0:
        parts = [x.strip() for x in re.split(r"(?<=[.!?؟…])\s+", text.strip()) if x.strip()]
    elif level == 1:
        parts = [x.strip() for x in re.split(r"(?<=[،,;؛:])\s+", text.strip()) if x.strip()]
    else:
        words = text.split()
        if len(words) <= 1:
            raise RuntimeError(f"Pocket TTS could not read: {text[:80]}")
        mid = (len(words) + 1) // 2
        parts = [" ".join(words[:mid]), " ".join(words[mid:])]
        note(f"  SPLIT by words: {text[:60]}")
    if len(parts) <= 1:
        if level >= 2:
            raise RuntimeError(f"Pocket TTS could not read: {text[:80]}")
        return tts_pieces(text, kind, out_wav, level + 1, skip=True, rewrites=rewrites)
    files = []
    for j, part in enumerate(parts):
        files += tts_pieces(part, kind, out_wav.with_name(f"{out_wav.stem}_{level}{j}.wav"),
                            level + 1, rewrites=rewrites)
    return files


def tts_text(text, kind, out_wav):
    """Whole scene. The library itself puts natural pauses between sentences; pieces are joined only on fallback."""
    text = force_marks(text)
    files = tts_pieces(text, kind, out_wav)
    if not files:
        raise RuntimeError(f"Pocket TTS could not read this scene at all: {text[:80]}")
    if len(files) == 1:
        if files[0] != out_wav:
            shutil.copy(files[0], out_wav)
        return
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    labels = []
    n = 0
    for k, f in enumerate(files):
        cmd += ["-i", str(f)]
        labels.append(f"[{n}:a]aresample=24000,aformat=channel_layouts=mono[a{n}]")
        n += 1
        if k < len(files) - 1:
            cmd += ["-f", "lavfi", "-t", "0.2", "-i", "anullsrc=r=24000:cl=mono"]
            labels.append(f"[{n}:a]aresample=24000,aformat=channel_layouts=mono[a{n}]")
            n += 1
    ins = "".join(f"[a{i}]" for i in range(n))
    fc = ";".join(labels) + f";{ins}concat=n={n}:v=0:a=1[out]"
    cmd += ["-filter_complex", fc, "-map", "[out]", str(out_wav)]
    sh(cmd)


TRIM = ("silenceremove=start_periods=1:start_silence=0.05:start_threshold=-50dB,areverse,"
        "silenceremove=start_periods=1:start_silence=0.05:start_threshold=-50dB,areverse")
# light noise cleaning + the SAME loudness for every scene (so the voice does not jump between scenes)
CLEAN_AF = "highpass=f=70,afftdn=nr=12:nf=-50,loudnorm=I=-16:TP=-1.5:LRA=7"


class GeminiTTSUnavailable(RuntimeError):
    """Gemini TTS cannot be used any more in this run (daily quota finished): use Pocket TTS."""


_gtts = {"dead": False, "fails": 0, "model": None}
_gtts_dead_models = set()


def gemini_tts_ready():
    return TTS_ENGINE == "gemini" and not _gtts["dead"] and _gtts["fails"] < 3


def tts_style(scene):
    """The delivery style of a scene: the base narrator style + the mood of the picture of this scene."""
    mood = str(scene.get("mood_en") or "").strip()
    return GEMINI_TTS_STYLE + (f". The feeling of this part: {mood}." if mood else "")


def gemini_tts(text, kind, out_wav, style=""):
    """One paragraph -> WAV (24 kHz mono) with Gemini TTS. The text is read verbatim; the delivery goes in
    speech_metadata.style (never inside the text). Persian words and English names are read in one pass."""
    content = {"type": "text", "text": text}
    if "پیپ" in text:
        style = (style + ". " if style else "") + ("Pronounce the word «پیپ» (a smoking pipe) like the English word 'pip': a short "
                                                   "p-ee-p that ends with a plain p sound, never with an extra vowel after the last p")
    if style:
        content["annotations"] = [{"type": "speech_metadata", "style": style}]
    body = {
        "model": _gtts.get("model") or GEMINI_TTS_MODEL,
        "input": [{"type": "user_input", "content": [content]}],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": GEMINI_TTS_VOICES[kind]}]},
    }
    headers = {"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"}
    last = ""
    for attempt in range(3):
        try:
            CALLS["voice"] += 1
            r = requests.post("https://generativelanguage.googleapis.com/v1beta/interactions",
                              headers=headers, json=body, timeout=(30, 180))
            if r.status_code == 200:
                j = r.json()
                data = None
                for st in j.get("steps") or []:
                    if st.get("type") == "model_output":
                        for c in st.get("content") or []:
                            if c.get("type") == "audio" and c.get("data"):
                                data = c["data"]
                if not data:
                    data = (j.get("output_audio") or {}).get("data")
                if not data:
                    raise RuntimeError("the answer has no audio")
                out_wav.write_bytes(base64.b64decode(data))
                if out_wav.stat().st_size < 2000:
                    raise RuntimeError("empty audio")
                tts_usage_add(_gtts.get("model") or GEMINI_TTS_MODEL)
                return
            last = f"{r.status_code} {short_error(r.text)}"
            note(f"  Gemini TTS: {last}")
            if r.status_code == 429 and ("PerDay" in r.text or "limit: 0" in r.text):
                _gtts_dead_models.add(_gtts.get("model") or GEMINI_TTS_MODEL)
                if all(m in _gtts_dead_models for m in GEMINI_TTS_MODELS):
                    _gtts["dead"] = True
                raise GeminiTTSUnavailable(last)
            if r.status_code in (400, 404):
                break
        except GeminiTTSUnavailable:
            raise
        except Exception as e:  # noqa: BLE001
            last = str(e)
            note(f"  Gemini TTS error: {last[:120]}")
        time.sleep(15 * (attempt + 1))
    _gtts["fails"] += 1
    raise GeminiTTSUnavailable(f"Gemini TTS failed: {last[:120]}")


GEMINI_GROUP_WORDS = int(os.environ.get("AZIM_GEMINI_GROUP_WORDS") or 300)   # words per Gemini TTS request (about 6 requests per long video; shorter requests keep the voice steadier)


def split_by_silence(path, weights, extras=None, min_gap=1.0, min_sil=0.3, window_min=4.0, win_frac=0.15):
    """Cuts ONE recording into consecutive pieces (paragraphs, or the sentences of a paragraph) whose texts have the given
    weights (characters). The expected place of every cut comes from the speech rate (solved from the whole length, with the
    expected pauses in "extras" seconds after every piece); then ALL cuts are chosen together (dynamic programming) among the
    detected pauses: close to the expected place, long pauses preferred, always in order. One wrong estimate can no longer
    push the voice several sentences ahead of the text. Returns [(start, end), ...] in seconds."""
    total = probe_duration(path)
    n = len(weights)
    if n <= 1:
        return [(0.0, total)]
    out = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af",
                          f"silencedetect=noise=-35dB:d={min_sil}", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", out)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", out)]
    sil = [((a + b) / 2, b - a) for a, b in zip(starts, ends)]
    extras = list(extras) if extras else [0.0] * n
    extras = (extras + [0.0] * n)[:n]
    wsum = float(sum(max(w, 1) for w in weights))
    rate = max((total - sum(extras[:-1])) / wsum, 1e-4)             # seconds of speech per character
    targets, acc = [], 0.0
    for w, ex in zip(weights[:-1], extras[:-1]):
        acc += max(w, 1) * rate + ex
        targets.append(min(max(acc, 0.0), total))
    window = max(window_min, win_frac * total)
    scale = max(window / 3.0, 0.3)
    cands = []
    for t in targets:
        c = [(mid, ln, 0.6 * abs(mid - t) / scale - 1.5 * min(ln, 1.0)) for mid, ln in sil if abs(mid - t) <= window]
        c.append((t, 0.0, 1.6))                                       # no pause near: the expected place itself
        cands.append(c)
    INF = float("inf")
    best = [[INF] * len(c) for c in cands]
    prev = [[-1] * len(c) for c in cands]
    for i, (mid, ln, cost) in enumerate(cands[0]):
        best[0][i] = cost
    for k in range(1, len(cands)):
        for i, (mid, ln, cost) in enumerate(cands[k]):
            for j, (pm, _, _) in enumerate(cands[k - 1]):
                if best[k - 1][j] < INF and mid >= pm + min_gap and best[k - 1][j] + cost < best[k][i]:
                    best[k][i] = best[k - 1][j] + cost
                    prev[k][i] = j
    cuts = None
    if best and min(best[-1]) < INF:
        i = min(range(len(best[-1])), key=lambda x: best[-1][x])
        cuts = []
        for k in range(len(cands) - 1, -1, -1):
            cuts.append(cands[k][i][0])
            i = prev[k][i]
        cuts.reverse()
    if cuts is None:                                                   # no consistent choice: the expected places
        cuts, last = [], 0.0
        for t in targets:
            last = max(t, last + min(min_gap, 0.2))
            cuts.append(min(last, total))
    edges = [0.0] + cuts + [total]
    return list(zip(edges[:-1], edges[1:]))


def paragraph_extras(texts):
    """Expected pauses (seconds) after every paragraph of one recording: a little after every sentence, more at its end."""
    return [0.35 * max(len(split_sentences(t)), 1) + 0.5 for t in texts]


# Voice-only writing of the short words that the Gemini voice swallows or merges («در این» -> «دین»/«این»,
# «را از» -> «از»). Only these words get vowel marks, only in the text sent to the voice: subtitles stay clean.
_PL = "\u0621-\u065F\u066E-\u06D3\u06D5-\u06FF\u200c"      # Persian letters and marks, NOT «، ؛ ؟» (a word before a comma is a whole word too)
_VOICE_WORDS = (("در", "دَر"), ("این", "اِین"), ("را", "رَا"), ("از", "اَز"))


# Words that the Gemini voice reads with a wrong vowel. The entry matches the word AND every form that starts with it
# (رسوا -> رسوا، رسوایی، رسواکننده...). Only the voice text gets the vowel mark: the subtitles stay clean.
_VOICE_PREFIX = (("رسوا", "رُسوا"), ("دسر", "دِسِر"), ("دلهره", "دلهُره"))
# «عمو» is read with fatha (عَمو) but «عمومی» keeps its damma: so only these exact word forms are marked.
def _dtol(word):
    """A pattern for a word that also matches it WITH vowel marks between the letters (a mark may already be there)."""
    return "".join(r"[\u200c ]?" if ch in " \u200c" else re.escape(ch) + r"[\u064B-\u0655\u0670]*" for ch in word)


_VOICE_REGEX = ((rf"(?<![\u0600-\u06FF]){_dtol('کشنده')}(?![{_PL}])", "کُوشَنده"),
                (rf"(?<![{_PL}])عمو(?=(?:ی|یی|\u200c?ها|\u200c?های|یم|یت|یش|یمان|یتان|یشان)?(?![{_PL}]))", "عَمو"),)


# Words that MUST be read with these exact vowel marks, by BOTH voices (Gemini and Pocket). The entry matches the word
# and every form that starts with it, even if the text already carries some vowel marks (so it also works on spoken_fa).
#   کندوکاو  -> first letter with fatha (کَندوکاو)
#   نورزیده  -> «ن» and «و» with fatha (نَوَرزیده), also نورزید / نورزیدند
#   ییلاق    -> the FIRST ی with kasra (یِیلاق), also ییلاقی / ییلاقات (the voice read it as «یالاق»)
_FORCE_MARKS = (("آذرخش", "آذَرَخْش"), ("اذرخش", "آذَرَخْش"), ("فراق", "فَراق"), ("کتاب", "کِتاب"), ("کولی", "کُولی"), ("کلنل", "کُلُنِل"), ("بگریز", "بِگْریز"), ("رشوه", "رِشوه"), ("زیرشیروانی", "زیرشِیرْوانی"), ("وقار", "وَقار"), ("باوقار", "باوَقار"), ("گراز", "گُراز"), ("کورکورانه", "کُورکُورانه"), ("پرشور", "پُرشور"), ("\u06cc\u06cc\u0644\u0627\u0642", "\u06cc\u0650\u06cc\u0644\u0627\u0642"), ("کندوکاو", "کَندوکاو"), ("نورزید", "نَوَرزید"),
                ("فرافکن", "فَرافْکَن"),
                ("سرکش", "سَرکِش"),          # «سرکش / سرکشی / سرکشان»: ک with KASRA (the voice read it with fatha)
                ("ثروت", "سَروَت"), ("کشنده", "کُوشَنده"),
                ("هفتاد", "هَفتاد"), ("هشتاد", "هَشتاد"), ("شصت", "شَصت"), ("پنجاه", "پَنجاه"), ("چهل", "چِهِل"))      # ثروتمند / ثروت: the voice read «ث» as «ش»; «س» is the same sound      # فرافکنی / فرافکنانه...: the letter ک must be spoken (sukun on ف, fatha on ک)


# Words with a ZWNJ or a space inside (compounds): matched by a pattern; the lookahead keeps the ending of the word.
#   جیب‌بری: first ب with sukun, SECOND ب with damma (the voice read it with fatha: بَری)
#   پاک‌طینت: ک with sukun (no ezafe), «طینت» written with ت so that ط never gets a kasra of its own
#   توطئه: the voice read «توطیه»: written with ع (glottal stop) so that it is said tav-te-e
#   ورطه: «وَرْطه» (the voice said «وارطه»);  پشیمان: «پَ‌شیمان» (the voice said «پِشیمان»)
_FORCE_REGEX = ((rf"(?<![{_PL}]){_dtol('خدمتکار')}", "خِدمَتْ\u200cکار"),            # «خدمتکار»: the voice dropped the ت («خدمکار»)
                (rf"(?<![{_PL}]){_dtol('هندوستان')}", "هِندوستان"),
                (rf"(?<![{_PL}]){_dtol('هند')}(?=(?:ی|ی\u200c?ها|ها|ان)?(?![{_PL}]))", "هِند"),   # «هند» (India): ه with kasra (the voice read it with fatha)
                (rf"(?<![{_PL}]){_dtol('جیب‌بر')}(?=(?:ی|ان|ها|هایی?|ی\u200c?ها)?(?![{_PL}]))", "جیبْ\u200cبُر"),
                (rf"(?<![{_PL}]){_dtol('پاک‌طینت')}", "پاکْ\u200cتینَت"),
                (rf"(?<![{_PL}]){_dtol('توطئه')}", "تَوْتِعِه"),
                (rf"(?<![{_PL}]){_dtol('ورطه')}", "وَرْتِه"),
                (rf"(?<![{_PL}]){_dtol('پشیمان')}", "پَ\u200cشیمان"),
                # «ویرانگر / ویرانگران / ویران‌گر»: ن with sukun, گ with fatha (the voice read «ویرنگار»)
                (rf"(?<![{_PL}]){_dtol('ویران‌گر')}", "ویرانْ\u200cگَر"),
                # «کشتی» = ship: ک with FATHA (the voice read «کُشتی» = wrestling); the wrestling phrases keep their reading
                (rf"(?<![{_PL}]){_dtol('کشتی')}(?![\u200c ]?(?:گیر|گرفت|بگیر|می\u200c?گیر|بازی))", "کَشتی"),
                # «ملوان / ملوانان»: م and ل with FATHA (مَلَوان); the voice read the ل with sukun
                (rf"(?<![{_PL}]){_dtol('ملوان')}", "مَلَوان"),
                # «برانگیزد / برانگیزند / برمی‌انگیزد»: ز with FATHA (the voice read it with sukun)
                (rf"(?<![{_PL}]){_dtol('برانگیز')}(?=(?:د|ند|م|ید|یم)(?![{_PL}]))", "بَرانگیزَ"),
                (rf"(?<![{_PL}]){_dtol('برمی‌انگیز')}(?=(?:د|ند|م|ید|یم)(?![{_PL}]))", "بَرمی\u200cانگیزَ"))


_PIP_RE = re.compile(rf"(?<![{_PL}]){_dtol('پیپ')}(?=(?:\u200c?ها|\u200c?های)?(?![{_PL}]))")


def force_marks(t):
    t = _PIP_RE.sub("پیپ\u0652", t)          # «پیپ»: the last «پ» has a sukun (the voice read it with a kasra)
    for pat, marked in _FORCE_REGEX:
        t = re.sub(pat, lambda m, mk=marked: mk, t)
    for plain, marked in _FORCE_MARKS:
        pat = rf"(?<![{_PL}])" + "".join(re.escape(ch) + r"[\u064B-\u0655\u0670]*" for ch in plain)
        t = re.sub(pat, lambda m, mk=marked: mk, t)
    return t


PRON_FILE = ROOT / "azim_pronunciation.json"
_PRON = {}


def load_pronunciation():
    """Words that the voice reads wrongly. The built-in list is the default; the file azim_pronunciation.json
    (keys: words = exact word, prefixes = the word and every form that starts with it, regex = pattern -> marked text;
    {PL} inside a pattern means 'a Persian letter') adds to it or replaces an entry. A bad entry is skipped."""
    words = dict(_VOICE_WORDS)
    prefixes = dict(_VOICE_PREFIX)
    regexes = {pat: mark for pat, mark in _VOICE_REGEX}
    try:
        if PRON_FILE.exists():
            d = json.loads(PRON_FILE.read_text(encoding="utf-8"))
            words.update({str(k): str(v) for k, v in (d.get("words") or {}).items()})
            prefixes.update({str(k): str(v) for k, v in (d.get("prefixes") or {}).items()})
            for pat, mark in (d.get("regex") or {}).items():
                pat = str(pat).replace("{PL}", _PL)
                try:
                    re.compile(pat)
                    regexes[pat] = str(mark)
                except re.error as e:
                    print(f"Pronunciation: bad pattern skipped ({e})", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"Pronunciation file ignored: {e}", flush=True)
    return words, prefixes, regexes


_VOICE_NAMES = {}


def spell_names_for_voice(t):
    """Every English name of the narration is replaced by its ONE Persian spelling (the map of the video), so that the
    voice says it the same way in every paragraph. A Latin word that is not in the map gets a fixed letter-by-letter spelling."""
    for k in sorted(_VOICE_NAMES, key=len, reverse=True):
        v = _VOICE_NAMES[k]
        if k and v:
            t = re.sub(rf"(?<![A-Za-z]){re.escape(k)}(?![A-Za-z])", lambda m, v=v: v, t)
    return re.sub(r"[A-Za-z][A-Za-z'’\-]*", lambda m: latin_to_fa(m.group(0)), t)


def gemini_voice_text(t):
    t = spell_names_for_voice(t)
    t = fix_numbers(t)
    if not _PRON:
        _PRON["rules"] = load_pronunciation()
        w, pf, rx = _PRON["rules"]
        print(f"Pronunciation rules: {len(w)} words, {len(pf)} prefixes, {len(rx)} patterns", flush=True)
    words, prefixes, regexes = _PRON["rules"]
    for plain, marked in words.items():
        t = re.sub(rf"(?<![{_PL}]){re.escape(plain)}(?![{_PL}])", marked, t)
    for plain, marked in prefixes.items():
        t = re.sub(rf"(?<![{_PL}]){re.escape(plain)}", marked, t)
    for pattern, marked in regexes.items():
        t = re.sub(pattern, marked, t)
    return force_marks(t)


CUT_TRIES = 6          # places tried for one paragraph border
HEAD_SECONDS = 6.0     # the start of a paragraph that is listened to


def head_matches(heard, expected, n=20):
    """True when the words heard right after a cut are the first words of the next paragraph."""
    import difflib
    a, b = letters_only(heard)[:n], letters_only(expected)[:n]
    return bool(a and b) and difflib.SequenceMatcher(None, a, b).ratio() >= 0.65


def heard_words(wav, start):
    """The words spoken in the few seconds after "start" (None = listening not available)."""
    clip = wav.with_name(wav.stem + "_head.mp3")
    try:
        sh(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{max(start, 0):.2f}", "-t", f"{HEAD_SECONDS}", "-i", str(wav),
            "-ac", "1", "-b:a", "48k", str(clip)])
        r = gemini_json('Write down exactly the Persian words of this audio, from the first word, without adding or correcting '
                        'anything. Return JSON: {"text": "..."}', minutes=3, models=CHEAP_MODELS, audio=clip.read_bytes())
        time.sleep(3)
        return str(r.get("text") or "")
    except Exception as e:  # noqa: BLE001
        note(f"  Border check unavailable: {str(e)[:100]}")
        return None


def fix_cuts(wav, cuts, texts, listen=heard_words, pauses=None):
    """Every border between two paragraphs is checked by LISTENING (Dec 29, 2026: a late or early cut put the first sentence of a
    paragraph into the previous one; the re-read of one of them then said it twice, or dropped it). A wrong border is moved to
    the nearest real pause after which the next paragraph really starts. Returns (cuts, borders that could not be confirmed)."""
    cuts, unsure = [list(c) for c in cuts], set()
    if len(cuts) < 2:
        return cuts, unsure
    pauses = silences(wav, 0.25) if pauses is None else pauses
    total = cuts[-1][1]
    for k in range(1, len(cuts)):
        low = cuts[k - 1][0] + 1.0
        now = max(cuts[k][0], low)
        near = sorted(((a + b) / 2 for a, b in pauses if low < (a + b) / 2 < total - 1.0 and abs((a + b) / 2 - now) <= 30),
                      key=lambda x: abs(x - now))
        found = None
        for t in [now] + [x for x in near if abs(x - now) > 0.2][:CUT_TRIES - 1]:
            heard = listen(wav, t)
            if heard is None:
                break
            if head_matches(heard, texts[k]):
                found = t
                break
        if found is None:
            unsure.add(k)
            found = now
        elif abs(found - cuts[k][0]) > 0.2:
            note(f"  Border {k} moved from {cuts[k][0]:.1f} s to {found:.1f} s (heard by listening).")
        cuts[k - 1][1] = cuts[k][0] = found
        cuts[k][1] = max(cuts[k][1], found + 0.5)
    return [tuple(c) for c in cuts], unsure


def gemini_voice_groups(scenes, kind):
    """The free Gemini TTS allows only 10 requests a day: the paragraphs are read in a few GROUPS (about
    GEMINI_GROUP_WORDS words per request), then the recording is cut back into paragraphs at the pauses."""
    groups, cur, words = [], [], 0
    for i, sc in enumerate(scenes):
        w = len(sc["narration_fa"].split())
        if cur and words + w > GEMINI_GROUP_WORDS:
            groups.append(cur)
            cur, words = [], 0
        cur.append(i)
        words += w
    if cur:
        groups.append(cur)
    print(f"Gemini TTS: {len(groups)} request(s) for {len(scenes)} paragraphs", flush=True)
    alone = set()          # paragraphs beside a border that listening could not confirm: each is read on its own
    for gi, idxs in enumerate(groups):
        texts = []
        for i in idxs:
            sc = scenes[i]
            texts.append(((sc.get("spoken_fa") or sc["narration_fa"]) if GEMINI_TTS_TEXT == "spoken"
                          else sc["narration_fa"]).strip())
        full = WORK / f"graw_{gi:02d}.wav"
        gemini_tts("\n\n".join(gemini_voice_text(x) for x in texts), kind, full, GEMINI_TTS_STYLE)
        cuts = split_by_silence(full, [max(len(t), 1) for t in texts], paragraph_extras(texts))
        cuts, unsure = fix_cuts(full, cuts, [gemini_voice_text(x) for x in texts])
        for k in unsure:
            alone.update((idxs[k - 1], idxs[k]))
        note("  Gemini group %d: cuts at %s s" % (gi, ", ".join(f"{b:.1f}" for _, b in cuts[:-1])))
        for i, (a, b) in zip(idxs, cuts):
            sh(["ffmpeg", "-y", "-loglevel", "error", "-i", str(full), "-ss", f"{a:.2f}", "-to", f"{b:.2f}",
                str(WORK / f"raw_{i:02d}.wav")])
        if gi < len(groups) - 1:
            time.sleep(25)                       # free tier: 3 requests per minute
    for i in sorted(alone):
        sc = scenes[i]
        plain = ((sc.get("spoken_fa") or sc["narration_fa"]) if GEMINI_TTS_TEXT == "spoken" else sc["narration_fa"]).strip()
        model = _gtts.get("model") or GEMINI_TTS_MODEL
        if tts_left(model) < 1:
            raise MainVoiceQuota("a paragraph border could not be confirmed and no free voice request is left: the video waits")
        note(f"  Paragraph {i}: its border is not certain, it is read on its own.")
        time.sleep(25)
        gemini_tts(gemini_voice_text(plain), kind, WORK / f"raw_{i:02d}.wav", GEMINI_TTS_STYLE)
    verify_gemini_voice(scenes, kind)
    return [WORK / f"raw_{i:02d}.wav" for i in range(len(scenes))]


VOICE_FIX_MAX = int(os.environ.get("AZIM_VOICE_FIX_MAX") or 6)     # at most this many paragraphs are re-read per video


def voice_missing_words(wav, text):
    """Gemini listens to a paragraph and lists the words of the text that were skipped or replaced in the audio.
    Returns a list (empty = faithful) or None if the check is not available."""
    mp3 = wav.with_name(wav.stem + "_chk.mp3")
    try:
        sh(["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav), "-ac", "1", "-b:a", "48k", str(mp3)])
        prompt = f"""Listen to this Persian audio. It should be the reading of exactly this text:
"{text}"
List (1) the words of the text that are NOT spoken in the audio, or that are replaced by other words, and (2) every sentence or
phrase that is spoken TWICE, that is spoken in a different order than in the text, or that is NOT part of the text at all (for example
the beginning of the next paragraph, or a sentence read again after it was already read). Ignore vowel marks, small pronunciation
differences, pauses, and the way English names are pronounced. Do not list words that are spoken correctly.
Return JSON: {{"missing": ["word", ...], "repeated_or_extra": ["phrase", ...]}} (empty lists if the reading is faithful)."""
        r = gemini_json(prompt, minutes=3, models=CHEAP_MODELS, audio=mp3.read_bytes())
        time.sleep(3)
        out_ = [str(w) for w in (r.get("missing") or []) if str(w).strip()]
        # a repeated / extra / re-ordered sentence is the "voice runs ahead of the subtitles, then reads the lagging text again" error:
        # it counts as a defect (a heavier one than one word, so it is counted twice)
        out_ += ["(تکرار یا اضافه) " + str(w) for w in (r.get("repeated_or_extra") or []) if str(w).strip()] * 2
        return out_
    except Exception as e:  # noqa: BLE001
        note(f"  Voice check unavailable: {str(e)[:100]}")
        return None


VOICE_HOLE = 2.2       # a silence this long inside one paragraph is a cut in the voice, not a natural pause


def voice_hole(wav):
    """The longest silence INSIDE a paragraph recording when it is longer than VOICE_HOLE, else 0."""
    try:
        total = probe_duration(wav)
        inner = [b - a for a, b in silences(wav, VOICE_HOLE) if a > 0.3 and b < total - 0.3]
        return max(inner, default=0.0)
    except Exception:  # noqa: BLE001
        return 0.0


def verify_gemini_voice(scenes, kind):
    """A paragraph in which words were skipped is read again alone (up to VOICE_FIX_MAX per video). The new reading
    replaces the old one only if it misses fewer words. Any problem here never stops the video."""
    fixes, unavailable = 0, 0
    for i, sc in enumerate(scenes):
        if fixes >= VOICE_FIX_MAX or unavailable >= 2:
            break
        wav = WORK / f"raw_{i:02d}.wav"
        plain = ((sc.get("spoken_fa") or sc["narration_fa"]) if GEMINI_TTS_TEXT == "spoken"
                 else sc["narration_fa"]).strip()
        hole = voice_hole(wav)
        miss = voice_missing_words(wav, plain)
        if hole:
            note(f"  Voice check: paragraph {i} has a {hole:.1f} s hole in the sound.")
            miss = (miss or []) + ["(hole)"] * 3
        if miss is None:
            unavailable += 1
            continue
        if not miss:
            continue
        note(f"  Voice check: paragraph {i} skipped or changed: {', '.join(miss[:6])}")
        if not gemini_tts_ready() or tts_left(_gtts.get("model") or GEMINI_TTS_MODEL) < 1:
            break
        new = WORK / f"fix_{i:02d}.wav"
        try:
            time.sleep(25)                                  # free tier: 3 requests per minute
            gemini_tts(gemini_voice_text(plain), kind, new, GEMINI_TTS_STYLE)
        except GeminiTTSUnavailable as e:
            note(f"  Re-read stopped: {str(e)[:100]}")
            break
        fixes += 1
        miss2 = voice_missing_words(new, plain)
        if miss2 is not None and voice_hole(new):
            miss2 = miss2 + ["(hole)"] * 3
        if miss2 is not None and len(miss2) < len(miss):
            shutil.copy(new, wav)
            note(f"  Paragraph {i}: the new reading is better and is used.")


def reference_wav(kind):
    """The 5-second reference recording of a voice (built from azim_voices_data.py if the WAV is not in the repo)."""
    ref = REF_AUDIO[kind].resolve()
    if not ref.exists():
        try:
            import azim_voices_data
            raw = base64.b64decode(getattr(azim_voices_data, f"{kind.upper()}_FLAC_B64"))
            flac = WORK / f"azim_ref_{kind}.flac"
            flac.write_bytes(raw)
            ref = (WORK / f"azim_ref_{kind}.wav").resolve()
            sh(["ffmpeg", "-y", "-loglevel", "error", "-i", str(flac), "-ac", "1", "-ar", "24000", str(ref)])
        except ImportError:
            raise RuntimeError(f"Reference voice file not found: {ref}")
    return ref


class EnglishVoiceError(RuntimeError):
    """The English voice for names is not available: the scene falls back to Persian phonetic spelling."""


_en = {"fails": 0}


def english_tts(text, kind, out_wav):
    """English names are read by the English Pocket TTS model, cloned from the SAME reference recording, so the
    timbre stays the same as the Persian voice. Raises EnglishVoiceError if it cannot."""
    if _en["fails"] >= 3:
        raise EnglishVoiceError("English voice disabled after 3 failures")
    try:
        if "model" not in _en:
            from pocket_tts import TTSModel
            _en["model"] = TTSModel.load_model()
        model = _en["model"]
        if kind not in _en:
            _en[kind] = model.get_state_for_audio_prompt(str(reference_wav(kind)))
        t = text.strip()
        if t[-1] not in ".!?":
            t += "."
        audio = model.generate_audio(_en[kind], t)
        import numpy as np
        from scipy.io import wavfile
        arr = audio.detach().cpu().numpy() if hasattr(audio, "detach") else np.asarray(audio)
        wavfile.write(str(out_wav), int(model.sample_rate), arr)
        if not out_wav.exists() or out_wav.stat().st_size < 2000:
            raise RuntimeError("empty audio")
    except EnglishVoiceError:
        raise
    except Exception as e:  # noqa: BLE001
        _en["fails"] += 1
        note(f"  English voice failed for '{text[:40]}': {str(e)[:100]}")
        raise EnglishVoiceError(str(e))


def concat_wavs(files, out_wav, gap=0.04):
    """Join pieces (trimmed, same sample rate) with a very short gap."""
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    labels, n = [], 0
    for k, f in enumerate(files):
        cmd += ["-i", str(f)]
        labels.append(f"[{n}:a]{TRIM},aresample=24000,aformat=channel_layouts=mono[a{n}]")
        n += 1
        if k < len(files) - 1:
            cmd += ["-f", "lavfi", "-t", f"{gap}", "-i", "anullsrc=r=24000:cl=mono"]
            labels.append(f"[{n}:a]aresample=24000,aformat=channel_layouts=mono[a{n}]")
            n += 1
    ins = "".join(f"[a{i}]" for i in range(n))
    fc = ";".join(labels) + f";{ins}concat=n={n}:v=0:a=1[out]"
    cmd += ["-filter_complex", fc, "-map", "[out]", str(out_wav)]
    sh(cmd)


def tts_mixed(text, kind, out_wav):
    """A scene with English names: Persian parts with the Persian voice, names with the English voice."""
    segs = split_names(text)
    if not any(is_name for is_name, _ in segs):
        return tts_text(text, kind, out_wav)
    files = []
    for k, (is_name, seg) in enumerate(segs):
        seg = seg.strip()
        if not re.search(r"\w", seg):
            continue
        f = out_wav.with_name(f"{out_wav.stem}_m{k}.wav")
        if is_name:
            english_tts(seg, kind, f)
        else:
            tts_text(seg, kind, f)
        files.append(f)
    if len(files) == 1:
        shutil.copy(files[0], out_wav)
    else:
        concat_wavs(files, out_wav)


_DIGRAPHS = (("sh", "ش"), ("ch", "چ"), ("kh", "خ"), ("th", "ت"), ("ph", "ف"), ("ck", "ک"), ("oo", "و"),
             ("ee", "ی"), ("ea", "ی"), ("ou", "او"), ("ai", "ی"), ("ay", "ی"), ("ow", "او"), ("qu", "کو"))
_LETTERS = dict(b="ب", c="ک", d="د", f="ف", g="گ", h="ه", j="ج", k="ک", l="ل", m="م", n="ن", p="پ", q="ک", r="ر",
                s="س", t="ت", v="و", w="و", x="کس", y="ی", z="ز")


def latin_to_fa(word):
    """Last-resort Persian spelling of an English word (only when the English voice is not available and Gemini
    gave no spelling): the voice must never crash on Latin letters."""
    w = word.lower()
    tail = ""
    if w.endswith("ich") and len(w) > 4:       # German «-ich» (Friedrich) ends with the sound «ش»
        w, tail = w[:-3], "یش"
    out, i = [], 0
    while i < len(w):
        ch = w[i]
        if not ch.isalpha():
            i += 1
            continue
        two = next((fa for d, fa in _DIGRAPHS if w.startswith(d, i)), None)
        if two:
            out.append(two)
            i += 2
            continue
        first = not out
        if ch in "aeou":
            out.append({"a": "آ" if first else "َ", "e": "ا" if first else "ِ", "o": "ا" if first else "ُ",
                        "u": "ا" if first else "ُ"}[ch])
        elif ch == "i":
            out.append("ا" if first else "ی")
        elif ch == "c" and w[i + 1:i + 2] in ("e", "i", "y"):
            out.append("س")
        elif ch in _LETTERS:
            if not (out and out[-1] == _LETTERS[ch] and ch not in "ln"):     # collapse doubled letters
                out.append(_LETTERS[ch])
        i += 1
    return "".join(out) + tail


def phonetic_text(text, names):
    """Fallback: every English word replaced by Persian letters (the Persian voice reads it)."""
    for k in sorted(names, key=len, reverse=True):
        text = text.replace(k, names[k])
    return re.sub(r"[A-Za-z][A-Za-z'’\-]*", lambda m: latin_to_fa(m.group(0)), text)


# free voice quota: requests per model per day (counted in azim_tts_usage.json, reset at midnight Pacific time)
TTS_DAILY_LIMIT = int(os.environ.get("AZIM_TTS_DAILY") or 10)
USAGE_FILE = ROOT / "azim_tts_usage.json"


def tts_usage():
    d = load_json(USAGE_FILE, {})
    if not isinstance(d, dict) or d.get("date_pt") != pacific_today():
        d = {"date_pt": pacific_today(), "used": {}}
    return d


def tts_usage_add(model):
    d = tts_usage()
    d["used"][model] = int(d["used"].get(model, 0)) + 1
    try:
        save_json(USAGE_FILE, d)
    except OSError:
        pass


def tts_left(model):
    return TTS_DAILY_LIMIT - int(tts_usage()["used"].get(model, 0))


def gemini_group_count(scenes):
    """How many Gemini voice requests the whole video needs (same grouping as gemini_voice_groups)."""
    groups = n = cur = 0
    for sc in scenes:
        w = len(sc["narration_fa"].split())
        if n and cur + w > GEMINI_GROUP_WORDS:
            groups, n, cur = groups + 1, 0, 0
        n, cur = n + 1, cur + w
    return groups + (1 if n else 0)


GEMINI_VIDEOS_PER_DAY = int(os.environ.get("AZIM_GEMINI_VIDEOS") or 99)   # free Gemini TTS: 10 requests/day = 2 videos
POSTED_REF = []                 # the list of posted videos (set in main), used to count today's Gemini videos
VOICE_USED = {"engine": None}


def pacific_today():
    """Gemini's daily limits reset at midnight Pacific time."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()


def gemini_voice_allowed():
    n = sum(1 for p in POSTED_REF if p.get("engine") == "gemini" and p.get("date_pt") == pacific_today())
    return n < GEMINI_VIDEOS_PER_DAY


MAX_FILL = 45.0      # a voice this many seconds short is filled with slightly longer pauses between paragraphs


def scene_pause(total_talk, n):
    """Pause after each scene: 0.25 s, a little longer only when the voice is slightly too short for an 8-minute video."""
    gap = MIN_SECONDS * MIN_SLOW * 1.03 - (total_talk + 0.25 * n)
    return 0.25 + (gap + 0.5) / n if n and 0 < gap <= MAX_FILL else 0.25


def make_voice(scenes, kind, names=None, wait_for_quota=False):
    """ONE engine and ONE voice for the WHOLE video. wait_for_quota=True (every published video): if the main Gemini voice cannot
    read it now, MainVoiceQuota is raised and the video waits; the backup voice (Pocket TTS) is never used for it."""
    names = apply_fixed_names(names)
    _VOICE_NAMES.clear()
    _VOICE_NAMES.update(names)
    if gemini_tts_ready() and gemini_voice_allowed():
        for mdl in GEMINI_TTS_MODELS:
            if mdl in _gtts_dead_models or not gemini_tts_ready():
                continue
            need = gemini_group_count(scenes) + 1            # +1: one spare request for a re-read
            if tts_left(mdl) < need:
                note(f"Gemini voice model {mdl}: {max(tts_left(mdl), 0)} free request(s) left today, {need} needed: "
                     "not started, so no request is wasted on a half video.")
                continue
            _gtts["model"] = mdl
            try:
                durs = _make_voice(scenes, kind, names, True)
                VOICE_USED["engine"] = "gemini"
                return durs
            except GeminiTTSUnavailable as e:
                note(f"Gemini voice model {mdl} could not read the whole video ({str(e)[:100]}): the WHOLE video is "
                     "read again with the next free voice model, or with Pocket TTS, so only one voice is heard.")
        _gtts["dead"] = True
    if wait_for_quota and TTS_ENGINE == "gemini":
        raise MainVoiceQuota("the main Gemini voice cannot read this video now (free quota or service)")
    if gemini_tts_ready():
        note("Gemini voice is used for only %d videos a day: this video uses the uploaded voices (Pocket TTS)."
             % GEMINI_VIDEOS_PER_DAY)
    VOICE_USED["engine"] = "pocket"
    return _make_voice(scenes, kind, names, False)


def silences(path, min_sil=0.18):
    """[(start, end), ...] of the pauses of a recording."""
    out = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af",
                          f"silencedetect=noise=-35dB:d={min_sil}", "-f", "null", "-"], capture_output=True, text=True).stderr
    return list(zip([float(x) for x in re.findall(r"silence_start: ([\d.]+)", out)],
                    [float(x) for x in re.findall(r"silence_end: ([\d.]+)", out)]))


def level_tempos(scenes, durs, lo=1.0, hi=1.10, tol=0.06, talk=None):
    """Only a clearly fast or slow paragraph is corrected, and only a little (Dec 22, 2026: the earlier correction by words per second,
    x0.86 to x1.18, itself made the narrator sound faster and slower). The rate is LETTERS per second of SPEECH (pauses not counted)."""
    talk = talk or durs
    rates = []
    for k_, d_ in enumerate(talk):
        s_ = scenes[k_] if k_ < len(scenes) else {}
        t_ = str(s_.get("narration_fa") or "")
        rates.append(len(letters_only(t_)) / d_ if (d_ and d_ > 1.0 and len(t_.split()) >= 15) else None)
    ok = sorted(r_ for r_ in rates if r_)
    if len(ok) < 3:
        return [1.0] * len(durs)
    target = ok[len(ok) // 2]
    out = []
    for r_ in rates:
        t_ = target / r_ if r_ else 1.0
        out.append(1.0 if abs(t_ - 1.0) <= tol else max(lo, min(hi, t_)))
    return out


def subtitle_spans(sil, total, weights):
    """Subtitle times (Dec 22, 2026: the text lagged behind the narrator). The share of letters is measured on the SPEECH time only
    (the pauses are skipped), then each cut is moved to a real pause when one is very close."""
    speech, last = [], 0.0
    for a, b in sil:
        if a > last:
            speech.append((last, a))
        last = max(last, b)
    if total > last:
        speech.append((last, total))
    spoken = sum(b - a for a, b in speech) or total
    speech = speech or [(0.0, total)]
    wsum = float(sum(weights)) or 1.0
    cuts, acc, prev = [], 0.0, 0.0
    for w in weights[:-1]:
        acc += w
        need, t = spoken * acc / wsum, total
        for a, b in speech:
            if need <= b - a:
                t = a + need
                break
            need -= b - a
        near = [(a, b) for a, b in sil if a - 0.6 <= t <= b + 0.6]
        if near:
            a, b = min(near, key=lambda x: abs((x[0] + x[1]) / 2 - t))
            t = b - min((b - a) / 2, 0.12)
        t = max(t, prev + 0.2)
        cuts.append(t)
        prev = t
    edges = [0.0] + cuts + [max(total, prev + 0.2)]
    return list(zip(edges[:-1], edges[1:]))


def _make_voice(scenes, kind, names, use_gemini):
    print(f"Voice: {'Gemini TTS' if use_gemini else 'Pocket TTS Farsi v2'} ({kind}), scenes: {len(scenes)}", flush=True)
    (WORK / "tts_out").mkdir(exist_ok=True)
    names = names or {}
    wavs = []

    en_dead = [False]

    def speak(text, p):
        if en_dead[0] and LATIN.search(text):
            tts_text(phonetic_text(text, names), kind, p)
            return
        try:
            tts_mixed(text, kind, p)
        except EnglishVoiceError:
            en_dead[0] = True        # do not try the English voice again in this video
            ph = phonetic_text(text, names)
            note("  English voice not available: English words are read with their Persian spelling.")
            tts_text(ph, kind, p)

    if use_gemini:
        wavs = gemini_voice_groups(scenes, kind)
    for i, s in enumerate(scenes):
        p = WORK / f"raw_{i:02d}.wav"
        plain = s["narration_fa"].strip()
        spoken = (s.get("spoken_fa") or plain).strip()
        REWRITTEN.clear()
        if use_gemini:
            continue                                  # already read (and cut) by gemini_voice_groups
        key = "spoken_fa" if spoken != plain else "narration_fa"
        if s.get("part") == "personal":
            parts_ = []
            for n_, piece in enumerate(x for q in split_sentences(plain) for x in chunk_phrases(q, 12)):
                parts_.append(WORK / f"note_{n_:02d}.wav")
                speak(piece, parts_[-1])
            concat_wavs(parts_, p, gap=0.15)
            wavs.append(p)
            continue
        try:
            speak(spoken, p)
        except RuntimeError as e:
            if spoken == plain:
                raise
            # the voice could not read the prepared text: use the plain text of this scene
            note(f"  Scene {i}: voice text failed ({str(e)[:80]}); using the plain text.")
            REWRITTEN.clear()
            key = "narration_fa"
            speak(plain, p)
        # a simpler rewrite was spoken: keep the text that matches the voice
        for orig, new in REWRITTEN:
            s[key] = s[key].replace(orig, new)
            if key == "narration_fa":
                s["spoken_fa"] = s["narration_fa"]
        wavs.append(p)
    for i_, s_ in enumerate(scenes):               # the first question of the story: intro sentence, PAUSE, question
        try:
            if i_ < len(wavs) and hook_parts(s_.get("narration_fa")):
                wavs[i_] = add_hook_pause(wavs[i_], s_["narration_fa"])
        except Exception as e:  # noqa: BLE001
            note(f"  Pause of the first question skipped ({str(e)[:80]}).")
    # trimmed copies (no long silences at start/end), then speed up a little only if too long
    trimmed = []
    for i, p in enumerate(wavs):
        t = WORK / f"trim_{i:02d}.wav"
        sh(["ffmpeg", "-y", "-loglevel", "error", "-i", str(p), "-af", TRIM, str(t)])
        trimmed.append(t if t.exists() and probe_duration(t) > 0.5 else p)
    raw = [probe_duration(p) for p in trimmed]
    talk = [max(d_ - sum(b_ - a_ for a_, b_ in silences(p_)), 0.0) for p_, d_ in zip(trimmed, raw)]
    tempos = level_tempos(scenes, raw, talk=talk)
    if any(abs(t_ - 1.0) > 0.001 for t_ in tempos):
        print("Voice speed evened out: " + ", ".join(f"{t_:.2f}" for t_ in tempos), flush=True)
    raw = [d / t_ for d, t_ in zip(raw, tempos)]
    global PAD
    PAD = scene_pause(sum(raw), len(raw))
    if PAD > 0.25:
        print(f"Voice a little short: pause between paragraphs is {PAD:.2f} s.", flush=True)
    total = sum(d + PAD for d in raw)
    factor = 1.0
    if total > MAX_SECONDS:
        factor = total / MAX_SECONDS * 1.02
        if factor > MAX_SPEED:
            raise RuntimeError(
                f"Narration too long ({total:.0f}s): needs speed x{factor:.2f}, above the x{MAX_SPEED} limit")
    elif total < MIN_SECONDS:
        factor = total / (MIN_SECONDS * 1.03)            # below 1.0 = slower voice, so the video lasts more than 3 minutes
        if factor < MIN_SLOW:
            raise ScriptTooShort(f"Narration too short ({total:.0f}s): the video would be shorter than 8 minutes")
    print(f"voice total = {total:.1f}s, speed factor = {factor:.2f}", flush=True)
    durs = []
    for i, p in enumerate(trimmed):
        mp3 = WORK / f"voice_{i:02d}.mp3"
        f_ = factor * tempos[i]
        af = CLEAN_AF + (f",atempo={f_:.3f}" if abs(f_ - 1.0) > 0.001 else "")
        hp_ = hook_parts(scenes[i].get("narration_fa"))
        if hp_ and not hp_[2]:
            af += f",apad=pad_dur={HOOK_PAUSE_END}"          # the pause after the first question
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(p), "-af", af,
               "-ac", "1", "-c:a", "libmp3lame", "-q:a", "4", str(mp3)]
        sh(cmd)
        durs.append(probe_duration(mp3))
    tot_ = sum(d + PAD for d in durs)
    if tot_ > MAX_SECONDS + 10:
        raise RuntimeError("Narration is longer than 12 minutes")
    if tot_ < MIN_SECONDS - 4:
        raise ScriptTooShort(f"Narration is shorter than 8 minutes ({tot_:.0f}s)")
    return durs


# ---------------------------------------------------------------- images
# Positive wording only: FLUX has no negative prompt, so "no ..." words could even add those things.
CLEAN = "clean clear pencil linework with visible pencil strokes, hand-drawn pencil sketchbook illustration on light paper, bright paper tone, flat gray pencil lines on white paper, never a photograph, the same drawing style in every picture"
CLEAN_SHORT = "visible pencil strokes, hand-drawn pencil sketch on light paper, natural head size"


def _wc(t):
    return len(str(t).split())


KLEIN_WORDS = 300         # FLUX.2 klein reads a longer text than the old square model
MAX_PEOPLE = 2          # at most this many people with a LARGE clear face in one picture (more of them blend their faces);
                        # every other person is small and far away or seen from behind
ANATOMY = ("Each person has their OWN separate body (two people never share one body, bodies never merge) with one head and one face on the neck, "
           "the face turned the same way as the chest (the head is never turned backward), small head (one eighth of the height), "
           "two arms, two hands with five fingers at the end of the arms, two LONG legs (the legs are half of the whole body height: the hips are at the middle of the figure and the legs are at least as long as the torso with the head, never short, stubby or child-like legs), two feet each fully covered by one closed shoe or boot")
ANATOMY_WAIST = ("Each person has their OWN separate body (two people never share one body, bodies never merge) with one head and one face on a real neck, "
                 "the face turned the same way as the chest, natural head size (the head is about one quarter of the visible upper body: real neck, broad shoulders, chest "
                 "and two arms under it, never a huge head on a tiny body), two arms with two hands of five fingers each, the picture ends at the waist so no legs, no hips and no feet are drawn")
ANATOMY_WAIST_SHORT = "Each person: own body, one head on a real neck, natural head size, two arms, two hands at the end of the arms, picture ends at the waist, no legs drawn"
CHILD_WAIST = "A child's head is one third of the upper body with a real neck and chest, never a bobblehead. "
FIGHT_RX = re.compile(r"\b(?:fight\w*|duel\w*|battle\w*|combat\w*|wrestl\w*|brawl\w*|clash\w*|sword\w*|struggl\w*|attack\w*|stab\w*|strike|strikes|struck|"
                      r"war|wars|warriors?|weapons?|spears?|daggers?|knives|knife|axes?|sabres?|sabers?|arrows?|shoot\w*|slay\w*|slain|murder\w*|kill\w*)\b", re.I)
FIGHT_NOTE = ("Fight drawn simply and cleanly: only ONE weapon in the whole picture, held in one hand by one fighter; the other person is several "
              "steps away with empty hands, a wide clear gap, bodies never cross; two arms and two hands each; "
              "any army is tiny far-away silhouettes with banners, no weapon details. ")
KEY_WAIT = os.environ.get("AZIM_KEY_WAIT", "1") != "0"      # a key picture is never drawn in a poor single version: it waits for the next daily quota
ANIMAL_APART_NOTE = ("The person and the animal are two separate figures with a clear gap between them, never overlapping; the animal has its own long animal head "
                     "and the person a human face, the two heads far apart. ")
KEY_EVENT_NOTE = "Key moment: everyone drawn takes part in the event itself, and its action and visible result fill the picture. "
def key_card_text(card):
    """The event card of a key event as ONE drawing sentence (who does what to whom, with which object, where, and the visible result)."""
    if not isinstance(card, dict) or not card:
        return ""
    g = lambda k: _trim_words(str(card.get(k) or ""), 14)
    parts = [x for x in (g("doers"), g("action"), g("receiver")) if x]
    if not parts:
        return ""
    t = "Key moment: " + " ".join(parts)
    if g("object"):
        t += ", with " + g("object")
    if g("place"):
        t += ", in " + g("place")
    if g("result"):
        t += "; visible result: " + g("result")
    return t + ". "


_GROUP_FEATS = ("one old with a long white beard and a blue hat", "one young and clean-shaven with short dark hair and a green cloak",
                "one heavy middle-aged with a short gray beard and a red hat", "one bald with a black mustache and a brown coat",
                "one with long red hair and a yellow cloak")
_GROUP_RX = re.compile(r"\b(three|four|five|several|3|4|5|trio|a group of|two|both|2)\s+(?:[a-z-]+\s+){0,2}?"
                       r"(wizards?|witches|sorcerers?|sorceresses|mages?|warlocks?|soldiers?|guards?|knights?|monks?|priests?|warriors?|brothers|sisters|men|women|"
                       r"servants|maids|sailors|pirates|thieves|police|policemen|officers|judges|hunters|agents|elves|dwarfs|dwarves|gnomes|giants)\b", re.I)
_GROUP_PAIR_OK = re.compile(r"wizards?|witches|sorcerers?|sorceresses|mages?|warlocks?|soldiers?|guards?|police|policemen|officers|agents|knights|monks|priests|warriors|brothers|sisters", re.I)


def group_distinct_note(text):
    """Three wizards (or soldiers, guards...) drawn exactly alike (user, Dec 19, 2026): every member of a group of one kind gets its own age, face, hair and clothes."""
    m = _GROUP_RX.search(str(text or ""))
    if not m:
        return ""
    n = {"three": 3, "3": 3, "trio": 3, "several": 3, "a group of": 3, "four": 4, "4": 4, "five": 5, "5": 5, "two": 2, "2": 2, "both": 2}.get(m.group(1).lower(), 3)
    role = m.group(2).lower()
    if n == 2 and not _GROUP_PAIR_OK.fullmatch(role):
        return ""
    return f"The {n} {role} look clearly different from each other (age, face, hair, clothes): " + ", ".join(_GROUP_FEATS[:n]) + ". "
NO_EXTRA = "No eyeglasses, no other person anywhere, no crowd, no faces in windows, no second copy, twin, reflection or extra head"


def no_extra_for(present):
    """\"No eyeglasses\" for everybody, except in a picture of a character who wears glasses in the story."""
    if any(isinstance(c, dict) and c.get("glasses") for c in (present or [])):
        return NO_EXTRA.replace("No eyeglasses, ", "Eyeglasses ONLY on the person whose description says so (simple round thin frame, two clear equal lenses), nobody else wears glasses, ")
    return NO_EXTRA
CROWD_WORDS = ("crowd", "soldiers", "villagers", "mourners", "audience", "guests", "students", "workers", "passers",
               "people of", "townspeople", "congregation")
PROMPT_WORDS = 200        # FLUX schnell reads only about the first 256 tokens: everything after that is lost


_STYLE_DRIFT = re.compile(r"\b(?:photograph(?:ic|y)?|photo-?realistic|photo|realistic|hyper-?realistic|cinematic|3d|render(?:ed|ing)?|"
                         r"oil paint\w*|water-?colou?r\w*|anime|manga|cartoon\w*|pixar|disney|comic|vector|digital art|colou?rful|"
                         r"vibrant colou?rs?|neon|painterly|bokeh|depth of field|volumetric|film still|dramatic lighting|moody lighting|lifelike|ultra[- ]detailed|8k|hdr|"
                         r"sharp focus|golden hour|backlit|lens flare|chiaroscuro)\b", re.I)


def _trim_words(t, n):
    w = str(t).split()
    return " ".join(w[:n]).rstrip(",;:- ")


LIP_TYPES = ("thin straight lips", "full rounded lips", "wide lips with a high upper lip", "small narrow lips",
             "a full lower lip and a thin upper lip", "broad flat lips")
MECH_RX = re.compile(r"\b(?:mechanical|robot(?:ic)?|clockwork|cyborg|android|metal(?:lic)?|machine)\b", re.I)


def lips_of(chars, name):
    names = [c.get("name") for c in chars if isinstance(c, dict) and not c.get("nonhuman")]
    return LIP_TYPES[names.index(name) % len(LIP_TYPES)] if name in names else ""


def pick_present(chars, names, cap=None):
    """At most MAX_PEOPLE people with a large clear face plus ONE creature or other non-human character: a creature is never
    dropped to make room for a person (the event of the story often IS the creature)."""
    byname = {c.get("name"): c for c in chars if isinstance(c, dict)}
    names = list(dict.fromkeys(names))          # one character named twice would be drawn twice beside himself
    humans = [n for n in names if not (byname.get(n) or {}).get("nonhuman")]
    others = [n for n in names if (byname.get(n) or {}).get("nonhuman")]
    cap = int(cap or MAX_PEOPLE)
    return [n for n in names if n in humans[:cap] or n in others[:1]]


VEHICLE_RX = re.compile(r"\b(?:carriage|stagecoach|coach and (?:four|six|horses)|wagon|waggon|chariot|sleigh|sledge|hansom|buggy|phaeton|landau|brougham)\b", re.I)
HORSELESS_RX = re.compile(r"\b(?:railway|railroad|train|tram|locomotive|motor|automobile|horseless|truck|tractor|engine|abandoned|broken|wrecked|empty stable|toy)\b", re.I)
HORSE_VEHICLE_EN = "a carriage pulled by two harnessed horses in front of it, both whole horses fully visible, four legs each"


STRANGER_MARKS = ("with gray hair and a long dark coat", "with a bald head, a mustache and a brown vest",
                  "with long black curly hair and a green coat", "with short blond hair, clean-shaven, in a light shirt",
                  "with a white beard and a brown hat", "with red hair, a beard and a gray jacket")


def _plural_marks(o, j):
    """«two agents» or «three men» in ONE description: every one of them gets his own look (they were drawn as identical twins)."""
    if " of the two " in str(o):          # already split into two separate people (each with his own look) by build_prompt
        return ""
    m = re.search(r"\b(two|both|pair|three|2|3)\b", str(o), re.I)
    if not m:
        return ""
    n = 3 if m.group(1).lower() in ("three", "3") else 2
    marks = [STRANGER_MARKS[(j * 2 + k * 2 + 1 + int(_VARIETY.get("n", 0))) % len(STRANGER_MARKS)] for k in range(n)]
    return "; they are different people, the first " + marks[0] + ", the second " + marks[1] + (", the third " + marks[2] if n == 3 else "")


_INSECT_RX = re.compile(r"\b(?:giant |huge |big |enormous )?(?:beetles?|insects?|bugs?|cockroach(?:es)?|vermin|scarabs?|spiders?)\b", re.I)


def place_text(scene, places=None):
    """The place in words: the description of the planned place, otherwise the plan's own words or the paragraph's setting."""
    loc = " ".join(str(scene.get("location") or "").split())
    for x in places or []:
        if isinstance(x, dict) and x.get("id") == loc:
            detail = re.split(r"(?<=[.])\s+", str(x.get("detail_en") or ""))
            return f"{x.get('name_en') or loc.replace('_', ' ')}: {_trim_words(' '.join(detail[:2]), 24)}"
    if loc and loc != "other" and " " in loc:
        return _trim_words(loc, 16)
    setting = " ".join(str(scene.get("setting_en") or "").split())
    return _trim_words(setting or ("" if loc == "other" else loc.replace("_", " ")), 16)


STYLE_SENTENCE = "Light hand-drawn graphite pencil sketch on bright white paper, thin clean lines, fine hatching, black and white."
NIGHT_RX = re.compile(r"\b(?:night|midnight|moonlit|moonlight|dark|darkness|cellar|dungeon|cave|candlelight)\b", re.I)
REDRAW = {"round": 0}             # which redraw is being made now (0 = first drawing)


def compact_prompt(chars, scene, ref_names=None, fix=""):
    """Short ordered prompt: event, people, place, shot, style. Always inside what the picture service reads (1900 characters)."""
    byname = {c.get("name"): c for c in chars if isinstance(c, dict) and c.get("name")}
    clean = lambda t: " ".join(str(t or "").replace("_", " ").split())
    names = pick_present(chars, [n for n in (scene.get("characters_present") or []) if n in byname], scene.get("people_cap"))
    ref_idx = {n: k + 1 for k, n in enumerate(ref_names or [])}
    roles = scene.get("roles") if isinstance(scene.get("roles"), dict) else {}
    event = _trim_words(clean(scene.get("event_en") or scene.get("action_en")), 45).rstrip(".")
    emo = _trim_words(clean(scene.get("emotion_en")), 18)
    people = []
    for n in names:
        c = byname[n]
        who = f"reference image {ref_idx[n]}" if n in ref_idx else _trim_words(clean(c.get("look_en")), 20)
        act = _trim_words(clean(roles.get(n)), 14)
        people.append(f"{n} ({who})" + (f": {act}" if act else ""))
    others = [_trim_words(clean(_person_text(o)), 14) for o in (scene.get("others") or [])][:max(MAX_PEOPLE - len(names), 0)]
    people += [o for o in others if o]
    parts = [f"Pencil sketch illustration of one clear moment: {event}."]
    if fix:          # the judge asked for this in a redraw: it stands right after the event, so it is never cut
        parts.append(f"Must clearly show: {_trim_words(clean(fix), 40)}.")
    if people:
        parts.append(f"Only {len(people)} {'person' if len(people) == 1 else 'people'}: " + "; ".join(people) + ".")
        if ref_idx:
            parts.append("Keep each face, hair and clothes of the reference image, but a new pose that performs the action.")
        parts.append("They look at each other or at what they are doing, never at the viewer.")
    creatures = [_trim_words(clean(x), 20) for x in (scene.get("creatures_en") or []) if str(x).strip()][:2]
    if creatures:
        parts.append("Also: " + "; ".join(creatures) + ".")
    if emo and people:
        parts.append(f"Feelings: {emo}.")
    guards = " ".join(clean(scene.get(k)) for k in ("sea_en", "river_en", "guard_en", "animal_en", "alone_en") if scene.get(k))
    # FLUX draws what it reads: «No boat or ship anywhere» put a ship into the picture, «never children» drew children
    guards = " ".join(x for x in re.split(r"(?<=[.])\s+", guards) if not x.startswith("No "))
    guards = re.sub(r",? never (?:a )?child(?:ren)?\b", "", guards)
    if guards:
        parts.append(_trim_words(guards, 45))
    if FIGHT_RX.search(event):
        parts.append("Only one weapon; the two people stay apart.")
    place = clean(scene.get("place_en")) or place_text(scene)
    era = _trim_words(clean(str(scene.get("era_en") or "").split(". Clothing of that time")[0]), 14)
    parts.append(f"Background filled edge to edge with the detailed place: {place.rstrip('.')}." )
    if era:
        parts.append(f"All clothes, hats and objects are period ones of: {era}.")
    if people and not re.search(r"\b(?:child|children|boy|girl|baby|kid)\b", event + " " + " ".join(people), re.I):
        parts.append("Full-grown adults with adult faces and broad adult shoulders.")
    parts.append("Medium shot from the waist up, place visible behind. Natural head size, two arms and two hands each.")
    parts.append(STYLE_SENTENCE)
    if NIGHT_RX.search(event + " " + place + " " + clean(scene.get("time_en"))):     # night and cellar pictures came out black, photo-like
        parts.append("The darkness is only suggested: a drawn moon or candle and a few hatched shadows, the paper stays mostly white.")
    if REDRAW["round"] >= 2:          # second redraw: another approach, the style first and fewer words competing with it
        parts = [STYLE_SENTENCE] + [x for x in parts if x != STYLE_SENTENCE and not x.startswith(("Feelings:", "Background filled"))]
        parts.append(f"Simple drawn background: {_trim_words(place, 14).rstrip('.')}.")
    return " ".join(parts)[:1900 - len(PLACE_NOTE) - 1]


def compact_ok(chars, scene):
    """The short prompt is for ordinary story pictures with human characters. Writer / book pictures, creatures and crowds keep the long one."""
    byname = {c.get("name"): c for c in chars if isinstance(c, dict)}
    names = [n for n in (scene.get("characters_present") or []) if n in byname]
    return bool(names) and scene.get("kind") in (None, "", "event") and not scene.get("creatures_en") and not any(byname[n].get("nonhuman") for n in names)


def build_prompt(art, chars, scene, fix="", ref_names=None, limit=None, style_ref=False):
    """What happens (the event) and the detailed place come first, then the people, then the era and the style. The whole
    text stays inside the word limit so that nothing important is cut away: when it is too long, the people's notes are
    made shorter first, the picture description is cut only as the very last step. When a person has a reference picture
    (ref_names, in the order in which the pictures are sent), the prompt points to it by number: the model copies the
    face from there."""
    byname = {c.get("name"): feminine_face(dict(c)) for c in chars if isinstance(c, dict) and c.get("name")}
    _cre_txt = " ".join(str(x) for x in (scene.get("creatures_en") or []))
    _animal_only = bool(scene.get("creatures_en")) and bool(ANIMAL_EN_RX.search(_cre_txt)) and not VEHICLE_RX.search(_cre_txt + " " + str(scene.get("visual_en") or ""))
    # people shown from the waist up: no legs, no feet to get wrong (also beside an animal: a person with a horse was drawn with 3 legs, user Dec 19, 2026)
    waist = scene.get("shot") == WAIST_SHOT and scene.get("kind") not in ("author", "book", "theme") and (not scene.get("creatures_en") or _animal_only)
    anat_ = ANATOMY_WAIST if waist else ANATOMY
    cap_ = int(scene.get("people_cap") or MAX_PEOPLE)
    names = pick_present(chars, [n for n in (scene.get("characters_present") or []) if n in byname], cap_)
    present = [byname[n] for n in names]
    ref_idx = {n: k + 1 for k, n in enumerate(ref_names or [])}
    roles = scene.get("roles") if isinstance(scene.get("roles"), dict) else {}
    rw = {"n": 10}                 # words of the "who does what" note of each person (made shorter if the text is too long)

    def role_txt(name):          # who does WHAT in this picture (so e.g. the mother and the daughter are never swapped)
        r = " ".join(str(roles.get(name) or "").split())
        return f", who is {_trim_words(r, rw['n'])}" if (r and rw["n"]) else ""

    era_full = str(scene.get("era_en") or "").strip()
    era_short = era_full.split(". Clothing of that time")[0]
    if scene.get("visual_en"):
        main = _STYLE_DRIFT.sub("", str(scene["visual_en"])).strip()
        ev = str(scene.get("event_en") or "").strip().rstrip(".")
        if ev and ev.lower()[:30] not in main.lower():
            main = f"{ev}. {main}"
    else:
        main = (f"{scene['action_en']}. Setting: {scene['setting_en']}. Mood: {scene.get('mood_en', 'cinematic')}.")
    if waist:      # the waist-up shot is written once, in the composition sentence: the same sentence at the start of the picture text only wastes its words
        main = re.sub(r"^\s*(?:(?:low|high)[- ]angle\s+|over[- ]the[- ]shoulder\s+|side[- ]view\s+)?medium shot from the waist up with the place clearly visible behind\.?\s*", "", main, flags=re.I)
        main = re.sub(r"(?<=\. )Medium shot from the waist up with the place clearly visible behind\.?\s*", "", main)
    head = (f"The picture must clearly show: {fix}. " if fix else "")
    limit = limit or PROMPT_WORDS
    art_s = ", ".join(art.split(", ")[:4])
    if style_ref:
        art_s += (f". Draw with exactly the same pencil technique, line weight, shading and paper tone as reference image "
                  f"{len(ref_names or []) + 1} (copy ONLY its drawing style, never its people, objects or layout)")

    others = [" ".join(str(o).split()) for o in (scene.get("others") or []) if str(o).strip()][:3]
    total = len(present) + len(others)
    people_en = " ".join(str(scene.get("people_en") or "").split()).rstrip(". ")
    if scene.get("kind") in ("author", "book", "theme"):        # a writer / book picture never shows a beetle or another creature of the story
        scene = dict(scene)
        scene["creatures_en"] = []
        for k_ in ("visual_en", "event_en"):
            scene[k_] = _INSECT_RX.sub("object", str(scene.get(k_) or ""))
        scene["must_show"] = [x for x in (scene.get("must_show") or []) if not _INSECT_RX.search(str(x))]
    creatures = [" ".join(str(x).split()) for x in (scene.get("creatures_en") or []) if str(x).strip()][:2]
    _vt = " ".join(str(scene.get(k) or "") for k in ("visual_en", "event_en")) + " " + " ".join(map(str, scene.get("must_show") or [])) + " " + " ".join(creatures)
    if (VEHICLE_RX.search(_vt) and not HORSELESS_RX.search(_vt) and "horse" not in _vt.lower()):
        creatures = ([HORSE_VEHICLE_EN] + creatures)[:2]          # a carriage is never drawn without its horses
    subject = ("Main subject, drawn large: " + "; ".join(_trim_words(x, 28) for x in creatures) + ". "
               if creatures else "")
    mech_c = [c for c in present if c.get("nonhuman") and MECH_RX.search(" ".join(str(c.get(k) or "") for k in ("species_en", "look_en", "key_en")))]
    mech_h = [c for c in present if not c.get("nonhuman") and MECH_RX.search(str(c.get("look_en") or ""))]
    if mech_c or (creatures and any(MECH_RX.search(x) for x in creatures)):
        if not mech_h:
            subject += ("ONLY the animal or machine creature is mechanical; every person has real human skin, flesh arms, hands and legs, "
                        "no metal or machine parts on any person. ")
    if creatures and (present or others) and ANIMAL_EN_RX.search(" ".join(creatures)) and not VEHICLE_RX.search(_vt):
        subject += ANIMAL_APART_NOTE         # a person's face mixed with the face of the horse beside him (user, Dec 19, 2026)
    _gd = group_distinct_note(" ".join([people_en] + [str(o) for o in others] + [str(scene.get(k) or "") for k in ("visual_en", "event_en")]))
    if _gd:
        subject += _gd
    if scene.get("heart_event") and (present or others):
        subject += key_card_text(scene.get("event_card")) or KEY_EVENT_NOTE
        subject += KEY_HINT.get(key_kind(str(scene.get("event_en") or "") + " " + str(scene.get("visual_en") or "")), "")
    sea_note = " ".join(str(scene.get("sea_en") or "").split())
    if sea_note:                     # a picture AT SEA: the rules of the sea stand before everything that may be cut
        subject += sea_note + " "
    for k_ in ("fig_en", "flee_en", "age_en", "alone_en", "shelter_en", "animal_en", "leg_en", "old_en", "river_en", "prop_en", "force_en", "guard_en"):          # a figurative word is not a monster / a deserted island has nobody and no town: before the cut
        note_ = " ".join(str(scene.get(k_) or "").split())
        if note_:
            subject += note_ + " "
    if creatures:                    # "nobody else" must not forbid the creature of the event
        people_en = re.sub(r"\bnobody else\b", "no other people", people_en, flags=re.I)
    if people_en:
        count = people_en[0].upper() + people_en[1:] + ". "
    elif total:
        nh_n = sum(1 for c in present if c.get("nonhuman"))
        h_n = total - nh_n
        if nh_n and h_n:         # people AND an animal / creature: the animal is not counted as a person
            count = (f"Exactly {h_n} {'person' if h_n == 1 else 'people'} and {nh_n} animal or creature{'s' if nh_n > 1 else ''} "
                     f"in the picture, nobody else. ")
        elif nh_n:
            count = f"Exactly {nh_n} character{'s' if nh_n > 1 else ''} in the picture, nobody else. "
        else:
            count = f"Exactly {total} {'person' if total == 1 else 'people'} in the picture, nobody else. "
    else:
        count = ""
    if creatures:
        count = count.replace("nobody else", "no other people")
    if total >= 2:
        count += "Different faces, hairstyles and clothes; same head size; each person has a separate body. "
    if any(0 < (int((re.findall(r"\d+", str(c.get("age") or "")) or ["99"])[0])) < 16 for c in present if not c.get("nonhuman")) \
            or re.search(r"\b(?:child|children|boy|boys|girl|girls|kid|kids|baby|son|daughter)\b", " ".join(others) + " " + people_en, re.I):
        count += "Children have smooth hairless faces. " + (CHILD_WAIST if waist else "")
    if any(re.search(r"\b(man|boy|male|father|husband|king|prince|gentleman)\b", str(c.get("tag_en") or c.get("look_en") or "")[:60], re.I)
           and not re.search(r"\b(woman|girl|female|mother|wife|queen|lady)\b", str(c.get("tag_en") or c.get("look_en") or "")[:60], re.I)
           for c in present):
        count += "Men wear men's clothes. "
    if ((present or others) and not sea_note
            and not BED_WORDS.search(" ".join(str(scene.get(k) or "") for k in ("visual_en", "event_en")) + " "
                                     + " ".join(map(str, scene.get("must_show") or [])))):
        count += ("The people wear proper day clothes. " if any(c.get("nonhuman") for c in present) else "Everybody wears proper day clothes. ")
    nh_all = bool(present) and all(c.get("nonhuman") for c in present) and not others
    nh_any = any(c.get("nonhuman") for c in present)
    if nh_all:
        count = count.replace("Every person has a different face, hair and clothes color. ",
                              "Every character is clearly different in shape, size and color. ").replace(
                              "Everybody wears proper day clothes. ", "")
    has_people = bool(present or others) or bool(people_en and not people_en.lower().startswith("no people"))
    if has_people and scene.get("kind") != "author":        # the writer picture has its own short body rule (its prompt is already long)
        count += ((("Every character keeps exactly the body described in its sheet, with no extra parts and no extra limbs. "
                    if nh_all else anat_ + " (humans only). ")) if nh_any else anat_ + ". ")
        if not any(w in (people_en + " " + " ".join(others)).lower() for w in CROWD_WORDS):
            count += ("No other character anywhere: no crowd, no figures in windows or doorways" if nh_all else no_extra_for(present)) + ". "
    if has_people and scene.get("kind") in (None, "", "event"):
        count += ("Every person mid-action (pulling, rowing, striking, gripping), never idle. " if sea_note else
                  ("Everyone is busy with the exact action of this sentence in a natural pose that fits its mood, never posing or standing in a row, not running unless the sentence says so. " if waist else
                   "Every character busy with the exact action of this sentence in a natural pose that fits its mood (reaching, gripping, turning, kneeling, sitting, walking), never standing in a row or posing, and never running unless the sentence itself says that someone runs; legs simple and natural, feet flat on the ground or hidden behind foreground objects. "))
        if not cane_in_source():
            count += "Hands hold only the objects of the action. "
    if has_people and FIGHT_RX.search(" ".join(str(scene.get(k) or "") for k in ("visual_en", "event_en")) + " " + " ".join(map(str, scene.get("must_show") or []))):
        count += FIGHT_NOTE
    if total > cap_:
        count += f"Only {cap_} people have large clear faces; the others are small, far away or from behind. "
    if has_people and not BED_WORDS.search(" ".join(str(scene.get(k) or "") for k in ("visual_en", "event_en"))):
        count += "Everybody alive and upright. "
    if has_people and ERR_HINT["t"] and scene.get("kind") != "author":
        count += ERR_HINT["t"]          # the most frequent recent mistakes of the channel, as positive reminders
    if not creatures and not ANIMAL_EN_RX.search(_vt) and not scene.get("animal_en"):
        count += "No animals. "          # never when the sentence itself has an animal: «No animals» turned wise horses into people

    def people(full):
        if not (present or others):
            return ""
        if len(present) == 1 and not others and ref_idx.get(present[0]["name"]):
            c = present[0]
            if c.get("nonhuman"):
                return (f"The character is the SAME being as reference image 1: identical shape, size, colors, markings, eyes "
                        f"and mouth ({_trim_words(c.get('key_en') or char_tag(c), 14)}), but NOT its pose or direction"
                        f"{role_txt(c['name'])}. ")
            return (f"The person is the SAME person as reference image 1: identical face, eyes, nose, mouth, hair, age, "
                    f"body and clothes ({_trim_words(c.get('key_en') or char_tag(c), 14)}), but NOT its pose, head "
                    f"direction or close-up size (here the head has natural size, "
                    f"{'one quarter of the visible upper body' if waist else 'one eighth of the body'}){role_txt(c['name'])}. ")
        parts = []
        for k, c in enumerate(present):
            ri = ref_idx.get(c["name"])
            key = c.get("key_en") or ""
            if ri:
                desc = key or _trim_words(char_tag(c), 12)
            elif len(present) == 1 and not others:
                desc = _trim_words(c["look_en"], 42) if full else char_tag(c)
            else:
                desc = char_tag(c)
            try:
                age_n = int(re.findall(r"\d+", str(c.get("age") or ""))[0])
            except (IndexError, ValueError):
                age_n = 0
            if not c.get("nonhuman") and lips_of(chars, c.get("name")):
                desc += ", " + lips_of(chars, c.get("name"))
            if body_trait(c) and "ADULT" not in desc:
                desc += ", " + body_trait(c)
            if age_n and not c.get("nonhuman") and "years old" not in desc:
                desc += f", exactly {age_n} years old"
            if 0 < age_n < 16 and not c.get("nonhuman"):
                desc += ", a smooth hairless child's face"
            if c.get("nonhuman") and re.search(r"horse|dog|cat|rabbit|wolf|fox|bear|lion|tiger|monkey|ape|pig|cow|bull|sheep|goat|bird|owl|mouse|rat|deer|elephant|donkey|camel|fish|shark",
                                               str(c.get("species_en") or ""), re.I):
                desc += ", animal anatomy, never a human body or human face"
            parts.append(("character " if c.get("nonhuman") else "person ") + f"{k + 1}" + (f" = reference image {ri}" if ri else "") + f": {desc}"
                         + role_txt(c["name"]))
        if len(present) == 2 and all(re.search(r"feminine", str(c.get("key_en") or "")) for c in present):
            parts.append("The two women differ clearly in face, hair and dress")
        slots = max(cap_ - len(present), 0)
        duo = []
        for o in others:                      # «two agents» is two DIFFERENT people: the picture model would draw one face twice
            m = re.match(r"(?i)\s*(?:the\s+)?(?:two|both|a pair of|2)\s+(.*)", str(o))
            if m:
                rest_ = _trim_words(m.group(1), 7)
                duo += [f"one of the two {rest_}: tall, thin, long face, blond",
                        f"the other of the two {rest_}: short, stocky, round face, dark mustache"]
            else:
                duo.append(o)
        oth = duo[:3]
        for j, o in enumerate(oth):
            if j >= slots:        # only MAX_PEOPLE faces are large and clear: everybody else is small, far away or from behind
                parts.append(f"person {len(present) + j + 1} (a small figure far in the background or seen from behind, "
                             f"no clear face): {_trim_words(o, 20 if ' of the two ' in o else 14)}")
            elif present or len(oth) > 1:
                mark = (", " + STRANGER_MARKS[(j * 2 + int(_VARIETY.get("n", 0))) % len(STRANGER_MARKS)]) if len(oth) > 1 and " of the two " not in o else ""
                parts.append(f"person {len(present) + j + 1} (a stranger, in no reference image, a completely different "
                             f"face): {_trim_words(o, 22)}{mark}{_plural_marks(o, j)}")
            else:
                parts.append(_trim_words(o, 24) + _plural_marks(o, j))
        lead = (("Copy each character's look from the reference image with the same number, not its pose; "
                 if nh_all else ("Copy each face, hair and clothes from the reference image with the same number, not its pose or size; " if waist else "Copy each face, hair and clothes from the reference image with the same number, not its pose or close-up size (every head stays small); "))
                + "a stranger copies no reference. " if (ref_idx and present) else "")
        who = "characters" if nh_all else "people"
        return lead + (f"Clearly different {who}: " if len(parts) > 1 else ("The character: " if nh_all else "The person: ")) \
            + "; ".join(parts) + ". "

    emo = " ".join(str(scene.get("emotion_en") or "").split())
    if emo and has_people:
        count += f"{'Expressions' if nh_all else 'Faces'} showing the feeling: {_trim_words(emo, 28)}. "
    if has_people and re.search(r"fear|afraid|angry|anger|fight|grief|griev|sad|pain|shock|worr|despair|hunger|hungry|threat|danger|anxious|terrif|"
                                r"cry|weep|loss|lost|suffer|struggl|desperat|poverty|death|dying|attack|flee|escape",
                                " ".join([emo, str(scene.get("visual_en") or ""), str(scene.get("event_en") or "")]), re.I):
        count += "Serious, tense, frightened or sad faces with closed lips: nobody smiles. "
    non_event = (str(scene.get("kind") or "event") != "event") or people_en.lower().startswith("no people")

    def compose(main_t, full, era, tail):
        era_part = f"Setting: {era}. " if era else ""
        if scene.get("cover"):      # writer at the desk below, empty wall above (the big book is laid there later)
            return (f"{head}{art_s}. {subject}{count}{main_t} {era_part}Horizontal 16:9 composition: the writer and the desk large in the "
                    f"lower half, fully inside the picture, the whole upper part an empty plain wall; {tail}")
        if non_event:       # the writer's desk, a book and its readers, a symbolic scene: objects and place first
            return (f"{head}{art_s}. {subject}{count}{main_t} {people(full)}{era_part}"
                    f"Horizontal 16:9 medium-wide shot: the main subject large and fully inside the picture, nothing cut by "
                    f"the border, rich detailed foreground, middle ground and background, no writing on any object; "
                    f"the lower fifth only floor or ground; {tail}")
        if creatures:
            return (f"{head}{art_s}. {subject}{count}{main_t} {people(full)}{era_part}"
                    f"Horizontal 16:9 medium-wide shot: the creature and the people large, whole bodies inside the picture, the EVENT "
                    f"happening right now, clear attractive faces, not looking at the camera; detailed environment; "
                    f"lower fifth only floor or ground; {tail}")
        if nh_all:
            return (f"{head}{art_s}. {subject}{count}{main_t} {people(full)}{era_part}"
                    f"Horizontal 16:9 medium-wide shot: the characters large (half of the picture height), their whole bodies "
                    f"inside the picture, clear shapes and expressive eyes, busy with the action, not looking at the camera; "
                    f"detailed environment; the lower fifth only floor or ground; {tail}")
        return (f"{head}{art_s}. {subject}{count}{main_t} {people(full)}{era_part}" +
                ((f"Horizontal 16:9 medium shot from the waist up: all people at the same scale, large (head and chest fill about half of the picture height), "
                 f"clear attractive faces, both arms and hands whole, no legs and no feet in the picture, busy with the action, not looking at the camera; "
                 f"detailed environment behind them; {tail}") if waist else
                (f"Horizontal 16:9 medium-wide shot: all people at the same scale (about half of the picture height), clear attractive "
                 f"faces, whole bodies inside the picture, busy with the action, not looking at the camera; detailed environment; "
                 f"lower fifth only floor or ground; {tail}")))

    for full, era, tail, n_role in ((True, era_full, CLEAN, 10), (True, era_short, CLEAN, 8),
                                    (True, era_short, CLEAN_SHORT, 6), (False, era_short, CLEAN_SHORT, 0)):
        rw["n"] = n_role
        out = compose(main, full, era, tail)
        if _wc(out) <= limit and len(out) <= 1850:
            return out
    rw["n"] = 0
    spare = limit - _wc(compose("", False, era_short, CLEAN_SHORT))     # keep the people, shorten the picture
    out = compose(_trim_words(main, max(spare, 25)), False, era_short, CLEAN_SHORT)
    while len(out) > 1850 and len(main.split()) > 25:                   # the character limit of the service
        main = _trim_words(main, len(main.split()) - 4)
        out = compose(main, False, era_short, CLEAN_SHORT)
    if len(out) > 1850:        # still too long (many people with references): the general rules get shorter, the end of the prompt (era, shot, style) must not be cut
        g_ = " ".join(str(scene.get("guard_en") or "").split())
        if g_ and g_ in subject:          # the guard notes (octopus, ship scale...) shrink to the first one
            subject = subject.replace(g_, re.split(r"(?<=\.)\s+", g_)[0])
            out = compose(main, False, era_short, CLEAN_SHORT)
        for old_, new_ in ((FIGHT_NOTE, "Two fighters apart, only one weapon. "), (no_extra_for(present) + ". ", ""), ("Everybody alive and upright. ", ""), ("Everybody wears proper day clothes. ", ""),
                           ("No animals. ", ""), (anat_, ANATOMY_WAIST_SHORT if waist else "Each person: own body, one head facing forward on the neck, two arms, two hands at the end of the arms, two long legs, closed shoes fully covering the feet, small head"),
                           (ERR_HINT["t"] or "\u0001", "")):
            count = count.replace(old_, new_)
            out = compose(main, False, era_short, CLEAN_SHORT)
            if len(out) <= 1850:
                break
    if len(out) > 1880:        # the service reads only 1900 characters: the END (setting, shot, style) must never be cut away, so the least important rules go first
        for frag_ in ("Men wear men's clothes. ", "Children have smooth hairless faces. ", "Hands hold only the objects of the action. ",
                      "Different faces, hairstyles and clothes; same head size; each person has a separate body. ",
                      "Everybody wears proper day clothes. ", "The people wear proper day clothes. ", "Everybody alive and upright. ",
                      "Serious, tense, frightened or sad faces with closed lips: nobody smiles. "):
            if frag_ in count:
                count = count.replace(frag_, "")
                out = compose(main, False, era_short, CLEAN_SHORT)
                if len(out) <= 1880:
                    break
        while len(out) > 1880 and len(main.split()) > 14:
            main = _trim_words(main, len(main.split()) - 3)
            out = compose(main, False, era_short, CLEAN_SHORT)
    return out


class ImageServiceUnavailable(RuntimeError):
    """Cloudflare cannot draw now (daily free quota finished, key refused, or down for a long time). The video is NOT
    made with bad pictures: the finished script stays saved and the next run continues with it."""


class ImagePromptRefused(RuntimeError):
    """Cloudflare's safety filter refused every wording of ONE picture. This is not a quota problem and not a reason
    to stop the video: the caller reuses the previous picture."""


def _cf_errors(r):
    """(set of numeric error codes, lower-case message text) of a Cloudflare answer. Codes are read ONLY from the JSON
    field, never searched inside the raw text (a request id such as 'be240066-...' contains '4006' and was once taken
    for 'the daily quota is finished')."""
    codes, msgs = set(), []
    try:
        for e in (r.json().get("errors") or []):
            if isinstance(e, dict):
                try:
                    codes.add(int(e.get("code")))
                except (TypeError, ValueError):
                    pass
                msgs.append(str(e.get("message") or ""))
    except Exception:  # noqa: BLE001
        pass
    msg = " ".join(msgs).lower()
    if not codes and not msg:
        msg = (r.text or "").lower()
    return codes, msg


SAFE_PREFIX = ("Hand-drawn pencil sketchbook illustration with thin contour lines and soft graphite shading, graceful adult proportions with a "
               "natural head size, soft shading, everyone fully clothed, alive and upright. ")


# FLUX.2 [klein] 4B on Cloudflare (free daily allowance, same as before): it takes width/height (so the picture is
# really 9:16 and nothing has to be cut off) and up to 4 reference pictures (the same face in every picture).
CF_MODEL = os.environ.get("AZIM_IMG_MODEL") or "@cf/black-forest-labs/flux-2-klein-4b"
CF_FALLBACK_MODEL = "@cf/black-forest-labs/flux-1-schnell"       # square only: the video builder fits it without cutting
IMG_W = int(os.environ.get("AZIM_IMG_W") or 1024)     # 1024x576 = 4 tiles of 512x512 = about 104 free neurons (the old 512x912 was 2 tiles = 52): twice as sharp, affordable with 2-3 days of quota per video
IMG_H = int(os.environ.get("AZIM_IMG_H") or 576)
SAFE_SIZE = (768, 432)    # used if 1024x576 is refused
REF_SIDE = 512            # reference pictures must be at most 512 px (one tile = the same price as 384 px)
MAX_REFS = int(os.environ.get("AZIM_MAX_REFS") or 3)   # reference pictures sent with ONE picture (each one costs like a picture)
_STATE = {"refs_ok": True, "klein_ok": True, "refs_fail": 0, "klein_fail": 0, "size_ok": True, "scene_ok": False}
STYLE_REF = {"path": None}   # the first good picture with people: every later picture copies its drawing style
CAST_REFS = {}            # {character name: reference picture file}, filled in main() (the image check looks at them too)


def img_size():
    return (IMG_W, IMG_H) if _STATE["size_ok"] else SAFE_SIZE


def _cf_log(r, klein, w, h, n_refs, secs):
    """One line for every Cloudflare picture call: status, time, size, estimated neurons (official price list:
    FLUX.2 klein 26.05 per output 512x512 tile + 5.37 per reference tile; FLUX.1 schnell 4.8 per tile + 9.6 per
    step, 4 steps). A failed call also prints the answer headers (rate-limit / retry information)."""
    if klein:
        est = math.ceil(w / 512) * math.ceil(h / 512) * 26.05 + n_refs * 5.37
    else:
        est = 4 * 4.8 + 4 * 9.6
    ok = r.status_code == 200
    CF_STATS["by_status"][r.status_code] = CF_STATS["by_status"].get(r.status_code, 0) + 1
    if ok:
        CF_STATS["ok"] += 1
        CF_STATS["est_neurons"] += est
        cf_ledger_add(est)
    else:
        CF_STATS["fail"] += 1
    print(f"  CF call #{CALLS['cloudflare']}: status={r.status_code} {secs:.1f}s size={w}x{h} refs={n_refs} "
          f"est_neurons={est:.0f} | run total: {CF_STATS['ok']} ok, {CF_STATS['fail']} failed, "
          f"~{CF_STATS['est_neurons']:.0f} neurons", flush=True)
    if not ok:
        hdr = {k: v for k, v in r.headers.items()
               if k.lower() not in ("set-cookie", "server", "date", "connection", "vary")}
        print(f"  CF answer headers: {str(hdr)[:700]}", flush=True)


def to_gray(path):
    """Every picture is a black-and-white pencil drawing. Whatever colour a model (klein, klein with references, the old
    square model) adds is removed here, in code (free): the pictures of one video can never change to coloured ones."""
    try:
        tmp = path.with_name(path.stem + "_g" + path.suffix)
        sh(["ffmpeg", "-y", "-loglevel", "error", "-i", str(path), "-vf", "hue=s=0,normalize=blackpt=black:whitept=white:smoothing=0,eq=contrast=1.04", "-q:v", "2", str(tmp)])
        if tmp.exists() and tmp.stat().st_size > 1000:
            os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        print(f"Gray conversion skipped ({str(e)[:80]}).", flush=True)


HI_SIZE = (1280, 720)      # the backbone events of the story: 6 tiles = about 156 neurons instead of 104
HI_MAX = int(os.environ.get("AZIM_HIRES_MAX") or 8)           # at most this many big pictures per video
HI_MIN_LEFT = float(os.environ.get("AZIM_HIRES_MIN_LEFT") or 2500)   # only while this many free neurons are left today
HIRES = {"on": False, "bad": False, "n": 0}


def cf_image(model, prompt, path, seed=None, refs=None, size=None):
    """One Cloudflare Workers AI picture. Returns "ok", "hard" (this way of asking is refused: do not repeat it),
    "flagged" (the safety filter refused this wording: waiting does not help, a gentler wording may) or
    "soft" (a short problem: waiting may help)."""
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/{model}"
    headers = {"Authorization": f"Bearer {CF_API_TOKEN}"}
    klein = "flux-2" in model
    w, h = size or (HI_SIZE if (HIRES["on"] and not HIRES["bad"]) else img_size())
    base_prompt = prompt
    last_flagged = False
    for attempt in range(1, 4):
        last_flagged = False
        if not os.environ.get("AZIM_IGNORE_CF_STATE") and cf_ledger_remaining() <= 0:
            raise ImageServiceUnavailable("the daily free quota of Cloudflare Workers AI is finished (own neuron ledger)")
        try:
            print(f"Image(CF {'klein' if klein else 'schnell'}{' +' + str(len(refs)) + ' ref' if refs else ''}): "
                  f"attempt={attempt}", flush=True)
            CALLS["cloudflare"] += 1
            t_call = time.time()
            if klein:           # multipart form (also for a prompt alone), references as input_image_0..3
                files = {"prompt": (None, prompt[:1900]), "width": (None, str(w)), "height": (None, str(h))}
                if seed is not None:
                    files["seed"] = (None, str(int(seed) % 2147483647))
                for k, rp in enumerate((refs or [])[:4]):
                    files[f"input_image_{k}"] = (Path(rp).name, Path(rp).read_bytes(), "image/jpeg")
                r = requests.post(url, headers=headers, files=files, timeout=180)
            else:               # schnell accepts ONLY prompt and steps (a square 1024 picture)
                r = requests.post(url, headers={**headers, "Content-Type": "application/json"},
                                  json={"prompt": prompt[:1900], "steps": 4}, timeout=120)
            _cf_log(r, klein, w, h, len(refs or []), time.time() - t_call)
            if r.status_code == 200:
                ctype = r.headers.get("content-type", "")
                if ctype.startswith("image"):
                    path.write_bytes(r.content)
                    to_gray(path)
                    return "ok"
                b64 = (r.json().get("result") or {}).get("image")
                if b64:
                    path.write_bytes(base64.b64decode(b64))
                    to_gray(path)
                    return "ok"
            print(f"  -> status={r.status_code} body={r.text[:600]!r}", flush=True)
            codes, msg = _cf_errors(r)
            if 4006 in codes or "daily free allocation" in msg:
                cf_ledger_set(max(cf_ledger_used(), CF_DAILY_NEURONS))
                raise ImageServiceUnavailable("the daily free quota of Cloudflare Workers AI is finished")
            if r.status_code in (401, 403):
                raise ImageServiceUnavailable("Cloudflare refused the key (CF_API_TOKEN / CF_ACCOUNT_ID are wrong)")
            if 3030 in codes or "flagged" in msg or "nsfw" in msg:       # false alarm of the safety filter
                last_flagged = True
                seed = (seed or 0) + 7
                prompt = SAFE_PREFIX + base_prompt                        # other seed + gentler wording (not stacked)
                if attempt >= 2:                                          # every try may cost free neurons: stop here
                    return "flagged"
                continue
            if r.status_code == 429:
                time.sleep(30)
                continue
            if r.status_code in (400, 404, 405, 415, 422, 500) or 5006 in codes or 7000 in codes:
                return "hard"
        except ImageServiceUnavailable:
            raise
        except Exception as e:  # noqa: BLE001
            print(f"  -> error: {e}", flush=True)
        time.sleep(8 * attempt)
    if last_flagged:
        return "flagged"
    return "soft"


_VIOLENT = [
    (r"\b(?:is|are|was|were|gets|get|got) (?:eaten|killed|devoured|bitten|attacked|murdered|slaughtered)\b", "is in terrible danger"),
    (r"\b(?:blood(?:y)?|gore|gory|wounds?|wounded|mangled|torn apart|corpses?|dead bod(?:y|ies))\b", ""),
    (r"\b(?:kill(?:s|ed|ing)?|murder(?:s|ed|ing)?|slaughter(?:s|ed|ing)?)\b",
     "stands over, in shadow, threatening, while the shocked victim sinks gently down (soft storybook moment, no blood)"),
    (r"\b(?:devour(?:s|ed|ing)?|attack(?:s|ed|ing)?|assault(?:s|ed|ing)?)\b",
     "charges at"),
    (r"\b(?:bit|bites?|biting)\b", "lunges at"),
    (r"\b(?:hang(?:s|ed|ing)? (?:himself|herself|themselves)|hanged|hanging from (?:a|the) (?:rope|noose|beam))\b", "an empty rope hangs above a toppled chair"),
    (r"\b(?:dying|dies|died|death|dead)\b", "is mourned by the others"),
    (r"\b(?:scream(?:s|ed|ing)?|shriek(?:s|ed|ing)?)\b", "cries out"),
    (r"\b(?:jaws?|teeth|fangs?|claws?)\b", "head"),
    (r"\b(?:guns?|rifles?|gunshots?|(?:is|are|was|were|gets?|got) shot|shot (?:dead|him|her|them|in the)|shoots?|shooting|weapons?|knife|knives|swords?)\b", "tool"),
]


_VIOLENT_ANY = re.compile("|".join(p_ for p_, _ in _VIOLENT), re.I)


def soften_violence(text):
    """Free fallback in code: the same event with the violent words replaced, when the plan has no "gentle_en"."""
    t = str(text or "")
    for pat, new in _VIOLENT:
        t = re.sub(pat, new, t, flags=re.I)
    return " ".join(t.split())


def pick_better_picture(sc, a, b):
    """ONE Gemini call: of two pictures of the same key event, which one is better (right people and action, correct bodies and hands, rich
    details, clean pencil style). Returns "A" or "B"; "A" on any problem."""
    prompt = f"""Two hand-drawn pictures (IMAGE 1 = A, IMAGE 2 = B) of the SAME key moment of a story. Narration (Persian): {sc.get('narration_fa', '')}
Intended picture: {sc.get('visual_en', sc.get('action_en', ''))}
Exact people: {sc.get('people_en') or ''}. Must show: {json.dumps(sc.get('must_show') or [], ensure_ascii=False)}
Choose the BETTER picture: the people and the action of the narration are clearly shown, every body complete with correct hands and legs (no merged or
doubled bodies, no huge heads), faces natural and attractive, rich details of the place in the foreground and background, clean light pencil style on white paper.
Return JSON {{"better": "A" or "B", "reason": "short English"}}"""
    try:
        out = gemini_json(prompt, minutes=3, models=CHEAP_MODELS, images=[Path(a).read_bytes(), Path(b).read_bytes()])
        time.sleep(2)
        return "B" if str(out.get("better")).upper().startswith("B") else "A"
    except Exception as e:  # noqa: BLE001
        print("Picture choice skipped:", str(e)[:80], flush=True)
        return "A"


HI_TRIES = int(os.environ.get("AZIM_HIRES_TRIES") or 3)       # versions drawn of one key event (the ledger guard lowers it)
HI_FIX_MAX = int(os.environ.get("AZIM_HIRES_FIX_MAX") or 3)   # targeted redraws per video (each may cost one cheap Gemini call)
HIRES_FIX = {"n": 0}


def pick_best_picture(sc, paths):
    """ONE Gemini call (light model): the best of several pictures of the same key event, judged against its event card.
    Returns (index, missing) where missing = the card element that is still missing in the best picture ("" = nothing missing)."""
    n = len(paths)
    prompt = f"""{n} hand-drawn pictures (IMAGE 1 to IMAGE {n}) of the SAME key moment of a story. Narration (Persian): {sc.get('narration_fa', '')}
Event card (what the picture MUST show): {json.dumps(sc.get('event_card') or {}, ensure_ascii=False)}
Intended picture: {sc.get('visual_en', sc.get('action_en', ''))}
Exact people: {sc.get('people_en') or ''}. Must show: {json.dumps(sc.get('must_show') or [], ensure_ascii=False)}
Choose the BEST picture: it shows every element of the card (who does it, the action, to whom or what, the object, the place, the visible result),
every body complete with correct hands and legs (no merged or doubled bodies, no huge heads), natural attractive faces, rich details, clean light pencil style.
Return JSON {{"best": a number from 1 to {n}, "missing": "the card element that is still missing or wrong in the BEST picture (short English), or an empty string"}}"""
    try:
        out = gemini_json(prompt, minutes=3, models=CHEAP_MODELS, images=[Path(p).read_bytes() for p in paths])
        time.sleep(2)
        b = int(re.findall(r"\d+", str(out.get("best")))[0]) - 1
        b = b if 0 <= b < n else 0
        return b, " ".join(str(out.get("missing") or "").split())[:160]
    except GeminiQuotaExhausted:
        raise
    except Exception as e:  # noqa: BLE001
        print("Picture choice skipped:", str(e)[:80], flush=True)
        return 0, ""


def key_picture_rounds(sc, build, img, seed):
    """A key event (heart of the story) is drawn up to HI_TRIES times (only while free Cloudflare neurons are left), ONE call picks the best
    against the event card, and when an element of the card is still missing the picture is redrawn ONCE with that element first
    (at most HI_FIX_MAX times per video); the redraw is kept only if it is judged better."""
    cands = [Path(img)]
    for k in range(1, max(HI_TRIES, 1)):
        if cf_ledger_remaining() <= HI_MIN_LEFT:
            break
        alt = WORK / f"alt{k}_{Path(img).name}"
        try:
            make_image(build, alt, seed + 5000 * k, 0)
        except ImageServiceUnavailable:
            break
        if alt.exists():
            cands.append(alt)
    best, missing = 0, ""
    if len(cands) >= 2:
        best, missing = pick_best_picture(sc, cands)
        key_memory_add(key_kind(str(sc.get("event_en") or "") + " " + str(sc.get("visual_en") or "")), missing)
        if best:
            shutil.copy(cands[best], img)
            print(f"Key picture {Path(img).name}: version {best + 1} of {len(cands)} was the best.", flush=True)
    if missing and HIRES_FIX["n"] < HI_FIX_MAX and cf_ledger_remaining() > HI_MIN_LEFT:
        HIRES_FIX["n"] += 1
        fixed = WORK / f"fix_{Path(img).name}"
        make_image(build, fixed, seed + 9000, 0, fix=missing)
        if fixed.exists() and pick_better_picture(sc, img, fixed) == "B":
            shutil.copy(fixed, img)
            print(f"Key picture {Path(img).name}: the targeted redraw ({missing[:50]}) was better.", flush=True)


def make_image(build, path, seed, scenes_left, fix="", safe_build=None):
    """build(fix, use_refs) -> (prompt, [reference files]). First FLUX.2 klein with the references, then klein without
    them, then the old square model. If Cloudflare has a short problem, wait (2 and 5 minutes) and try again.
    If the SAFETY FILTER refuses the picture, waiting is useless: gentler wordings are tried (safe_build level 1, then
    level 2 = a quiet scene without people), and if even that fails ImagePromptRefused is raised (the caller reuses the
    previous picture). A refused picture NEVER stops the whole video."""
    for wait in (0, 120, 300):
        if wait:
            if time.time() - START_TIME + wait + (scenes_left + 1) * 15 > JOB_BUDGET:
                break
            print(f"Cloudflare could not draw this picture: waiting {wait} s and trying again.", flush=True)
            time.sleep(wait)
        plans = []
        if _STATE["klein_ok"]:
            if _STATE["refs_ok"]:
                plans.append((CF_MODEL, True))
            plans.append((CF_MODEL, False))
        else:
            plans.append((CF_FALLBACK_MODEL, False))      # the old square model only when klein itself is refused for good: its style differs
        tried = flagged = 0
        for model, use_refs in plans:
            prompt, refs = build(fix, use_refs, KLEIN_WORDS if model == CF_MODEL else PROMPT_WORDS)
            if use_refs and not refs:
                continue                                  # nobody in this picture has a reference: same as no refs
            res = cf_image(model, prompt, path, seed, refs if use_refs else None)
            if res == "hard" and HIRES["on"] and not HIRES["bad"]:
                HIRES["bad"] = True                          # the big size is refused: normal size from now on, nothing else is blamed
                print(f"WARNING: the size {HI_SIZE[0]}x{HI_SIZE[1]} was refused: key pictures keep the normal size.", flush=True)
                res = cf_image(model, prompt, path, seed, refs if use_refs else None)
            if (res == "hard" and model == CF_MODEL and _STATE["size_ok"] and not _STATE["scene_ok"]
                    and img_size() != SAFE_SIZE):
                _STATE["size_ok"] = False
                print(f"WARNING: the size {IMG_W}x{IMG_H} was refused: using {SAFE_SIZE[0]}x{SAFE_SIZE[1]} instead.",
                      flush=True)
                res = cf_image(model, prompt, path, seed, refs if use_refs else None)
            tried += 1
            if res == "ok":
                if model == CF_MODEL:
                    _STATE["scene_ok"] = True
                time.sleep(1)
                return
            if res == "flagged":
                flagged += 1
                continue
            if res == "hard":
                if use_refs:
                    _STATE["refs_fail"] += 1
                    if _STATE["refs_fail"] >= 2:
                        _STATE["refs_ok"] = False
                        print("WARNING: reference pictures are refused: drawing without them from now on.", flush=True)
                elif model == CF_MODEL:
                    _STATE["klein_fail"] += 1
                    if _STATE["klein_fail"] >= 3:
                        _STATE["klein_ok"] = False
                        print("WARNING: FLUX.2 klein is refused: using the old square model from now on.", flush=True)
        if tried and flagged == tried:
            print("Safety filter refused this picture in every way: trying gentler wordings (no waiting).", flush=True)
            break
    if safe_build:
        # three gentler wordings (the same event, told softly), ONE call each with the model that works: never more calls than before
        for level in (1, 2, 3):
            model = CF_MODEL if _STATE["klein_ok"] else CF_FALLBACK_MODEL
            lim = KLEIN_WORDS if model == CF_MODEL else PROMPT_WORDS
            print(f"Gentler wording, level {level} ({'klein' if model == CF_MODEL else 'schnell'}).", flush=True)
            res = cf_image(model, safe_build(level, lim), path, seed + 13 * level, None)
            if res == "ok":
                time.sleep(1)
                return
    raise ImagePromptRefused("the safety filter refused this picture in every wording")


SAVE_DIR = ROOT / "azim_saved_pics"      # pictures already drawn for the book that is still unfinished (kept in git)


def saved_pics_dir(book):
    """The folder with the pictures already drawn for THIS book (made in an earlier run that stopped because the free
    daily Cloudflare allowance ended). Pictures of another book are deleted. Nothing is drawn (and paid for) twice."""
    key = norm(book["title_en"]) + f"|v{VISUAL_VERSION}|{IMG_W}x{IMG_H}"
    marker = SAVE_DIR / "azim_book.txt"
    try:
        if not (marker.exists() and marker.read_text(encoding="utf-8").strip() == key):
            if SAVE_DIR.exists():
                wipe_save_dir()
            SAVE_DIR.mkdir(parents=True, exist_ok=True)
            marker.write_text(key, encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print(f"Saved pictures folder not usable ({e}).", flush=True)
    return SAVE_DIR


def keep_saved(src_file, name):
    try:
        if SAVE_DIR.exists():
            shutil.copy(src_file, SAVE_DIR / name)
    except Exception as e:  # noqa: BLE001
        print(f"Picture could not be saved for the next run ({e}).", flush=True)


ERR_FILE_NAME = "azim_error_memory.json"      # lives in azim_saved_pics (committed by the workflow like azim_cf_state.json) and survives the wipe
ERR_RULES = (            # (key, words in the judge's text, a POSITIVE reminder for the picture prompt)
    ("hands", r"hand|finger|arm\b|arms\b", "every hand clearly drawn with five fingers at the end of its arm"),
    ("head", r"head|turned backward|big head", "a small natural head facing the way the chest faces"),
    ("legs", r"\bleg|\bfoot|\bfeet|shoe|\btoes?\b|knee|stubby|short legs", "two long legs, half of the body height, each foot fully inside a closed shoe"),
    ("bodies", r"merge|share one body|two bodies|extra body|separate body|six legs|extra legs?|three legs", "every person has a separate complete body"),
    ("style", r"photo|style|pencil|dark|colou?r|paper", "light gray pencil lines on white paper"),
    ("people", r"exactly \d+ (?:person|people)|extra person|other person|nobody else", "only the named people are in the picture"),
    ("face", r"reference|same person|\bface", "each face and hairstyle exactly as in its reference"),
    ("weapon", r"weapon|sword|gun|knife|axe|spear", "each weapon whole and straight in one hand"),
    ("animal", r"animal|shark|horse|creature|monster", "animals with correct bodies, only those the sentence names"),
    ("invented", r"invented|not name|needle|syringe|ghost|striking object", "only the things and creatures that the sentence names"),
    ("empty", r"empty|bare place|lone table|no action|name on|text on|piece of wood|no people", "the people or the creature of the sentence clearly doing its action"),
    ("species", r"octopus|dog drawn|wrong kind|instead of a (?:dog|octopus|horse)|monster instead", "each creature is exactly the kind that the sentence names"),
    ("child", r"child|adult body|kid", "children are small kids with childlike faces and short bodies"),
    ("scale", r"scale|bigger than|taller than the (?:ship|house|door)|wheel|sofa|one leg|helmet", "every person smaller than the ship, with two legs and the right gear"),
)
ERR_HINT = {"t": ""}          # the most frequent recent mistakes as positive reminders (set at the start of the run)
KEY_MEM_FILE = "azim_key_memory.json"       # in azim_saved_pics (committed by the workflow): what the key-event pictures of earlier videos were missing
KEY_HINT = {}                               # event kind -> one positive reminder, set at the start of the run
_KEY_KINDS = (("death", r"\b(?:kill\w*|murder\w*|death|dead|dies|died|dying|slain|hang\w*|drown\w*|funeral|grave)\b"),
              ("fight", r"\b(?:fight\w*|duel\w*|battle\w*|attack\w*|clash\w*|struggl\w*|war|stab\w*|shoot\w*)\b"),
              ("chase", r"\b(?:chase\w*|flee\w*|fled|escap\w*|pursu\w*|run\w*|hunt\w*)\b"),
              ("discovery", r"\b(?:discover\w*|find\w*|found|opens?|opened|letter|secret|reveal\w*|recogni[sz]\w*)\b"),
              ("disaster", r"\b(?:storm|flood\w*|fire|burn\w*|earthquake|shipwreck\w*|crash\w*|collaps\w*)\b"),
              ("rescue", r"\b(?:rescu\w*|save[sd]?|saving|pull\w* out|carr(?:y|ies|ied))\b"))
_KEY_ELEMS = (("result", r"result|aftermath|outcome|consequence"), ("object", r"object|weapon|letter|item|prop|tool"),
              ("place", r"place|setting|background|location|room|landscape"), ("receiver", r"receiver|victim|whom|target"),
              ("doers", r"who|person|people|character|doer|figure"), ("action", r"action|doing|gesture|pose|motion|moment"))
_KEY_ELEM_HINT = {"result": "the visible result of the action drawn large and clear",
                  "object": "the key object large and clear in the foreground",
                  "place": "the exact place filled with its own details",
                  "receiver": "the person or thing that the action happens to clearly shown",
                  "doers": "every person who does the action fully visible",
                  "action": "the exact action in progress, not a pose"}


def key_kind(text):
    for k_, rx_ in _KEY_KINDS:
        if re.search(rx_, str(text or ""), re.I):
            return k_
    return "other"


def key_missing_elem(text):
    for k_, rx_ in _KEY_ELEMS:
        if re.search(rx_, str(text or ""), re.I):
            return k_
    return "action"


def key_memory_load():
    d = load_json(SAVE_DIR / KEY_MEM_FILE, {})
    return d if isinstance(d, dict) else {}


def key_memory_add(kind, missing):
    """Free (no call): after the judge picked the best key picture, remember the kind of event and which card element was still missing (or that
    nothing was). Old counts fade a little with every record so that fixed problems stop appearing."""
    try:
        d = key_memory_load()
        for e_ in d.values():
            if isinstance(e_, dict):
                e_["ok"] = round(float(e_.get("ok", 0)) * 0.95, 2)
                e_["miss"] = {k_: round(float(v_) * 0.95, 2) for k_, v_ in (e_.get("miss") or {}).items()}
        e_ = d.setdefault(kind, {"ok": 0, "miss": {}})
        if missing:
            el_ = key_missing_elem(missing)
            e_["miss"][el_] = round(float(e_["miss"].get(el_, 0)) + 1, 2)
        else:
            e_["ok"] = round(float(e_.get("ok", 0)) + 1, 2)
        SAVE_DIR.mkdir(parents=True, exist_ok=True)
        save_json(SAVE_DIR / KEY_MEM_FILE, d)
    except Exception as e:  # noqa: BLE001
        print(f"Key-event memory not saved ({e}).", flush=True)


def key_memory_hints(d=None):
    """kind -> one positive reminder: the card element that the key pictures of this kind were most often missing (at least twice recently)."""
    d = key_memory_load() if d is None else d
    out = {}
    for kind, e_ in d.items():
        miss = (e_ or {}).get("miss") or {}
        if miss:
            el_, cnt = max(miss.items(), key=lambda kv: float(kv[1]))
            if float(cnt) >= 2 and el_ in _KEY_ELEM_HINT:
                out[kind] = "Take extra care: " + _KEY_ELEM_HINT[el_] + ". "
    return out


def classify_errors(text):
    t = str(text or "")
    return [k_ for k_, rx_, _h in ERR_RULES if re.search(rx_, t, re.I)]


def error_memory_load():
    d = load_json(SAVE_DIR / ERR_FILE_NAME, {})
    return d if isinstance(d, dict) else {}


def error_memory_add(counts):
    """Adds the mistakes found in THIS video; old counts fade (x0.85 per video) so that fixed problems stop appearing in the prompts."""
    try:
        if not counts:
            return
        d = error_memory_load()
        d = {k_: round(float(v_) * 0.85, 2) for k_, v_ in d.items() if isinstance(v_, (int, float)) and float(v_) * 0.85 >= 0.3}
        for k_, v_ in counts.items():
            d[k_] = round(float(d.get(k_, 0)) + float(v_), 2)
        SAVE_DIR.mkdir(parents=True, exist_ok=True)
        save_json(SAVE_DIR / ERR_FILE_NAME, d)
        print("Error memory:", d, flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"Error memory not saved ({e}).", flush=True)


def error_hints_text(d=None):
    """The (at most 3) most frequent recent mistakes as one short positive sentence for every picture prompt ('' while nothing is frequent)."""
    d = error_memory_load() if d is None else d
    hint = {k_: h_ for k_, _rx, h_ in ERR_RULES}
    top = [k_ for k_, v_ in sorted(d.items(), key=lambda kv: -float(kv[1])) if k_ in hint and float(v_) >= 3][:3]
    return ("Take extra care: " + "; ".join(hint[k_] for k_ in top) + ". ") if top else ""


def wipe_save_dir():
    """Empties azim_saved_pics (a new book / a finished book) but keeps the error memory."""
    keep = error_memory_load()
    keep_key = key_memory_load()
    keep_files = {}
    for fp in (CF_LEDGER_FILE, CF_STATE_FILE):      # today's quota accounting must survive a new book
        try:
            if fp.exists():
                keep_files[fp] = load_json(fp, None)
        except Exception:  # noqa: BLE001
            pass
    shutil.rmtree(SAVE_DIR, ignore_errors=True)
    try:
        SAVE_DIR.mkdir(parents=True, exist_ok=True)
        if keep:
            save_json(SAVE_DIR / ERR_FILE_NAME, keep)
        if keep_key:
            save_json(SAVE_DIR / KEY_MEM_FILE, keep_key)
        for fp, val in keep_files.items():
            if val is not None:
                save_json(fp, val)
    except Exception as e:  # noqa: BLE001
        print(f"Error memory could not be kept ({e}).", flush=True)


SAFE_BELOW = int(os.environ.get("AZIM_SAFE_BELOW") or 5)      # a picture whose best score stays below this is replaced by a safe picture without people
SAFE_MAX = int(os.environ.get("AZIM_SAFE_MAX") or 4)           # at most this many safe pictures per video (each costs one free Cloudflare picture)
_PERSON_EN = re.compile(r"\b(?:man|men|woman|women|boy|boys|girl|girls|child|children|people|person|persons|he|she|they|his|her|their|soldiers?|guards?|"
                        r"police|king|queen|father|mother|son|daughter|crowd|figures?|fisherman|fishermen|sailors?|writer|hero|heroine|villagers?|"
                        r"workers?|lovers?|couple|family|doctor|nurse|captain|prisoner|servant|friends?|brothers?|sisters?)\b", re.I)


def safe_place_prompt(sc):
    """A picture of the PLACE (and the important things) of this moment, without any person: nothing in it can have a third hand or a merged body."""
    era = str(sc.get("era_en") or "").split(". Clothing of that time")[0]
    if sc.get("river_en"):
        place = "a calm river between two grassy banks, ripples on the water"
    elif sc.get("sea_en"):
        place = "the open sea, thin pencil waves and a bare sky"
    else:
        sents = re.split(r"(?<=[.;])\s+", str(sc.get("setting_en") or sc.get("visual_en") or ""))
        place = _trim_words(" ".join(x for x in sents if not _PERSON_EN.search(x) and len(x.split()) > 4), 40)
    objs = [_trim_words(x, 14) for x in (sc.get("must_show") or []) if str(x).strip() and not _PERSON_EN.search(str(x))][:2]
    subject = "; ".join(x for x in [place] + objs if x) or "a quiet atmospheric place of the story with its typical objects"
    art_s = ", ".join(FIXED_STYLE.split(", ")[:4])
    return (f"Hand-drawn pencil sketchbook illustration of an empty place without any person or animal: {subject}. Setting: {_trim_words(era, 40)}. "
            f"Style: {art_s}. Horizontal 16:9 composition, wide framing, richly detailed environment, {CLEAN_SHORT}")


def _simple_event_scene(sc):
    """The same EVENT told simply (at most two people, no crowd, no weapon details): a safe picture that still shows what happens."""
    sc2 = dict(sc)
    sc2["characters_present"] = list(sc.get("characters_present") or [])[:2]
    sc2["others"] = [] if sc2["characters_present"] else list(sc.get("others") or [])[:1]
    sc2["must_show"] = list(sc.get("must_show") or [])[:2]
    sc2["people_en"] = ""
    sc2["emotion_en"] = (str(sc.get("emotion_en") or "serious") + ", eyes on the action, never posing or smiling at the viewer")
    return sc2


def safe_replace(jobs, best, notes):
    """A picture that is STILL bad after the redraw (best score below SAFE_BELOW) never reaches the video: it is replaced by a safe picture of
    its place without people (worst pictures first, at most SAFE_MAX per video). If the drawing fails, the old picture stays."""
    cand = sorted((v_[0], k_) for k_, v_ in best.items() if v_[0] < SAFE_BELOW)
    done = 0
    for _score, k in cand:
        if done >= SAFE_MAX:
            break
        j = jobs[k]
        sc = j.get("sc") or {}
        if j.get("card") or sc.get("kind") in ("author", "book", "theme") or not (sc.get("characters_present") or sc.get("others")):
            continue
        old = j["img"].read_bytes()
        try:
            if sc.get("characters_present") or sc.get("others") or sc.get("creatures_en"):
                sc_s = _simple_event_scene(sc)
                bld = j.get("build")
                make_image(lambda fix="", use_refs=True, limit=None, sc=sc_s, bld=bld: (bld("the same event in a simple wide shot: at most two people, whole bodies, each with two arms and two legs, doing the action", False, KLEIN_WORDS, sc=sc)[0], []),
                           j["img"], j["seed"] + 777, 0)
            else:
                make_image(lambda fix="", use_refs=True, limit=None, sc=sc: (safe_place_prompt(sc), []), j["img"], j["seed"] + 777, 0)
            j["safe"], j["painting_box"] = True, None
            notes.setdefault(k, []).append("تصویر امن ساده‌شدهٔ همان رویداد")
            done += 1
            print(f"Picture {k + 1} stayed bad (score {_score}): replaced by a simple safe picture of the SAME event (never an empty place).", flush=True)
        except ImageServiceUnavailable:
            j["img"].write_bytes(old)
            raise
        except Exception as e:  # noqa: BLE001
            j["img"].write_bytes(old)
            print(f"Safe picture for {k + 1} failed ({e}): the old picture is kept.", flush=True)



def _ref_prompt(c, era_short, extra=""):
    if c.get("nonhuman"):
        return (f"Hand-drawn pencil sketchbook illustration (thin contour lines, soft graphite shading), character reference picture of {c.get('species_en') or 'a character'}: "
                f"{_trim_words(c['look_en'], 70)}. The whole character from one end to the other, large, in the middle, "
                f"facing the viewer, a clear simple outline, plain soft light-gray background, nothing else. {extra}"
                f"Setting: {era_short}. Style: {_trim_words(FIXED_STYLE, 24)}. Clean visible pencil strokes on light paper, bright paper tone.")
    return (f"Hand-drawn pencil sketchbook portrait (thin contour lines, fine flowing hair strands, soft graphite shading), attractive character reference portrait. {_trim_words(c['look_en'], 95)}. {(body_trait(c) + '. ') if body_trait(c) else ''}Dressed in {DAY_CLOTHES_RULE}. "
            f"From the head down to the "
            f"waist, the face large and carefully drawn with clear eyes, eyebrows, nose and mouth, facing the viewer with a "
            f"calm neutral expression, the whole head and both shoulders inside the picture, plain soft light-gray "
            f"background, nothing else. {extra}Setting: {era_short}. Style: {_trim_words(FIXED_STYLE, 24)}. "
            f"Clean visible pencil strokes on light paper, bright paper tone.")


def _draw_ref(c, k, prompt, cseed, tag=""):
    raw, small = WORK / f"refraw_{k}{tag}.jpg", WORK / f"ref_{k}{tag}.jpg"
    if cf_image(CF_MODEL, prompt, raw, cseed, None, size=(512, 512)) != "ok":
        return None
    if photo_like(raw):          # a coloured or photo-like portrait would pull every later picture away from the pencil style
        print(f"Reference picture {k} is coloured or photo-like: drawn once again as a gray pencil sketch.", flush=True)
        if cf_image(CF_MODEL, "a LIGHT hand-drawn gray pencil sketch on bright white paper, thin pencil lines, no color. " + prompt, raw, cseed + 7, None, size=(512, 512)) != "ok":
            return None
    sh(["ffmpeg", "-y", "-loglevel", "error", "-i", raw.name, "-vf", f"scale=-2:{REF_SIDE},hue=s=0", small.name], cwd=WORK)
    if not tag:
        keep_saved(small, f"ref_{k}.jpg")
    return small


REF_PAIRS = int(os.environ.get("AZIM_REF_PAIRS") or 4)       # the first characters get TWO portraits; the more attractive one is kept
PAIR_MIN_LEFT = float(os.environ.get("AZIM_PAIR_MIN_LEFT") or 3000)


def pick_attractive_refs(chars, refs, alts, index):
    """ONE Gemini call per set of pairs: for every character it sees portrait A (the first) and B (a second one drawn from the same look sheet)
    and keeps the more attractive and cleaner one (symmetrical face, natural expressive eyes, clean lines, exactly the look sheet). Every picture
    of the video copies this face, so the better face is worth the few extra neurons. Any problem keeps the first portrait."""
    names = [n for n in alts if n in refs and Path(alts[n]).exists()]
    if not (IMAGE_CHECK and names):
        return
    by_name = {c["name"]: c for c in chars if isinstance(c, dict) and c.get("name")}
    imgs, blocks = [], []
    for k, n in enumerate(names):
        imgs += [refs[n].read_bytes(), Path(alts[n]).read_bytes()]
        blocks.append({"pair": k + 1, "name": n, "A": 2 * k + 1, "B": 2 * k + 2, "look_sheet": by_name.get(n, {}).get("look_en", "")})
    prompt = f"""You choose the better character portrait for an illustrated video. The images above are labeled IMAGE 1 to IMAGE {len(imgs)}, in pairs:
{json.dumps(blocks, ensure_ascii=False)}
For EACH pair choose the portrait that is MORE ATTRACTIVE and cleaner: a symmetrical, harmonious face with natural, expressive eyes, a natural-size head
on a real neck and shoulders, clean fine pencil lines, nothing melted, doubled or cut off, and gender, age, hair and clothes exactly as in the look sheet.
A distorted, caricature-like or photo-like portrait always loses. Return JSON {{"picks": [{{"pair": 1, "better": "A"}}]}} with one pick per pair."""
    try:
        out = gemini_json(prompt, minutes=4, models=CHEAP_MODELS, images=imgs)
        time.sleep(3)
    except Exception as e:  # noqa: BLE001
        print("Portrait choice skipped:", e, flush=True)
        return
    kept_b = 0
    for pk in out.get("picks") or []:
        try:
            n = names[int(pk.get("pair")) - 1]
        except (TypeError, ValueError, IndexError):
            continue
        if str(pk.get("better")).upper().startswith("B"):
            k = index.get(n)
            refs[n] = Path(alts[n])
            if k is not None:
                keep_saved(alts[n], f"ref_{k}.jpg")
            kept_b += 1
    print(f"Portrait choice: {len(names)} pairs compared, the second portrait was better in {kept_b}.", flush=True)


def check_cast_refs(chars, refs, index, era_short, _round=1):
    """ONE Gemini call looks at all reference faces: a face that is distorted, does not fit its look sheet or looks like
    another character is drawn again (once). Every picture of the video copies these faces, so they must be good."""
    if not (IMAGE_CHECK and refs):
        return
    names = list(refs)
    by_name = {c["name"]: c for c in chars if isinstance(c, dict) and c.get("name")}
    blocks = [{"n": k, "name": n, "look_sheet": by_name.get(n, {}).get("look_en", ""),
               **({"not_human": by_name[n].get("species_en")} if by_name.get(n, {}).get("nonhuman") else {})}
              for k, n in enumerate(names, 1)]
    prompt = f"""You check character reference portraits for an illustrated video. The images above are labeled IMAGE 1 to
IMAGE {len(names)}. Items: {json.dumps(blocks, ensure_ascii=False)}
For EACH image answer: "ok": true only if (a) the face is drawn cleanly and naturally (two eyes, one nose, one mouth,
natural proportions, nothing melted, doubled or cut off), (b) gender, age, hair, build and clothes fit the look sheet,
(c) the whole head is inside the picture, (d) this person looks clearly DIFFERENT from every other image (face shape, hair,
age, clothes), (e) no text or letters, (e2) it is a hand-drawn PENCIL drawing with visible strokes: a photograph, a realistic render or a dark cinematic picture is NOT ok (say in "fix_en": a hand-drawn pencil sketch on light paper), (f) the person wears real day or work clothes of the story's world, NOT pajamas,
nightwear or a bathrobe (when the clothes look like sleepwear, set "ok" to false and say in "fix_en" which day clothes to
draw). Otherwise "ok": false and "fix_en": what the new portrait must clearly show, in
positive words, at most 25 words.
For an item with "not_human": it is NOT a person: the criteria about a face, eyebrows, shoulders, hair and clothes do not apply; it
is "ok" when the WHOLE being is drawn cleanly, matches its look sheet (shape, size, colors, parts) and nothing is melted,
doubled or cut off.
Also list in "similar_pairs" EVERY pair of images whose faces, hair or clothes look alike, even a little: [n, m].
Return JSON {{"checks": [{{"n": 1, "ok": true, "fix_en": ""}}], "similar_pairs": [[1, 3]]}} with one check per image."""
    try:
        out = gemini_json(prompt, minutes=4, models=CHEAP_MODELS, images=[refs[n].read_bytes() for n in names])
        time.sleep(3)
    except Exception as e:  # noqa: BLE001
        print("Reference face check skipped:", e, flush=True)
        return
    bad = []
    for c in out.get("checks") or []:
        try:
            k = int(c.get("n"))
        except (TypeError, ValueError):
            continue
        if 1 <= k <= len(names) and c.get("ok") is False:
            bad.append((names[k - 1], " ".join(str(c.get("fix_en") or "").split())))
    for pr in out.get("similar_pairs") or []:
        try:
            a_, b_ = sorted(int(x) for x in pr[:2])
        except (TypeError, ValueError, IndexError):
            continue
        if 1 <= a_ < b_ <= len(names) and names[b_ - 1] not in [x for x, _ in bad]:
            face = by_name.get(names[b_ - 1], {}).get("face_en", "")
            bad.append((names[b_ - 1], "a clearly different face shape, hair style, hair color and clothes than every other "
                        "character" + (f"; {face}" if face else "")))
    print(f"Reference face check: {len(names)} checked, {len(bad)} to draw again.", flush=True)
    for n, fix in bad:
        c = by_name.get(n)
        k = index.get(n)
        if not c or k is None:
            continue
        try:
            cseed = zlib.crc32(("again" + n).encode("utf-8")) % 1000000
            new = _draw_ref(c, k, _ref_prompt(c, era_short, f"The portrait must clearly show: {fix}. " if fix else ""),
                            cseed)
            if new:
                refs[n] = new
        except ImageServiceUnavailable:
            raise
        except Exception as e:  # noqa: BLE001
            print(f"Reference picture of {n} not redrawn: {e}", flush=True)
    if bad and _round < 2:             # the redrawn faces are looked at once more (two faces that still look alike are drawn again)
        check_cast_refs(chars, refs, index, era_short, _round=2)


def make_cast_refs(chars, era, book, seed):
    """ONE reference picture per important character (drawn once per video, then sent with every picture of that
    character so the face, hair and clothes stay the same). Returns {name: file}. Without klein: no references."""
    refs = {}
    if not (_STATE["klein_ok"] and "flux-2" in CF_MODEL):
        return refs
    era_short = str(era or "").split(". Clothing of that time")[0]
    index = {}
    alts = {}
    for k, c in enumerate([x for x in chars if isinstance(x, dict) and x.get("name") and x.get("look_en")][:8]):
        cseed = zlib.crc32((book["title_en"] + c["name"]).encode("utf-8")) % 1000000
        saved = SAVE_DIR / f"ref_{k}.jpg"
        small = WORK / f"ref_{k}.jpg"
        index[c["name"]] = k
        if saved.exists():                                # drawn in an earlier run: not drawn (and paid for) again
            shutil.copy(saved, small)
            refs[c["name"]] = small
            continue
        try:
            got = _draw_ref(c, k, _ref_prompt(c, era_short), cseed)
            if not got:                                   # no reference = a face that changes in every picture: one more try, another seed
                print(f"Reference picture of {c['name']} failed: drawn once more with another seed.", flush=True)
                got = _draw_ref(c, k, _ref_prompt(c, era_short), cseed + 13)
            if got:
                refs[c["name"]] = got
                if k < REF_PAIRS and cf_ledger_remaining() > PAIR_MIN_LEFT and not c.get("nonhuman"):
                    alt = _draw_ref(c, k, _ref_prompt(c, era_short), cseed + 101, tag="b")      # a second portrait of the same look sheet
                    if alt:
                        alts[c["name"]] = alt
        except ImageServiceUnavailable:
            raise
        except Exception as e:  # noqa: BLE001
            print(f"Reference picture of {c['name']} skipped: {e}", flush=True)
    if alts and not (SAVE_DIR / "azim_refs_checked.txt").exists():
        pick_attractive_refs(chars, refs, alts, index)
    if not (SAVE_DIR / "azim_refs_checked.txt").exists():       # a reference set that was already checked is not checked again
        check_cast_refs(chars, refs, index, era_short)
        try:
            (SAVE_DIR / "azim_refs_checked.txt").write_text("1", encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    print(f"Reference pictures: {len(refs)} of {len(chars)} characters.", flush=True)
    return refs


REDRAW_ROUNDS = int(os.environ.get("AZIM_REDRAW_ROUNDS") or 2)   # a bad picture is drawn again this many times (each costs free neurons)
CHECK_BATCH = int(os.environ.get("AZIM_CHECK_BATCH") or 4)    # pictures checked in ONE Gemini call
MIN_SCORE = int(os.environ.get("AZIM_MIN_SCORE") or 7)


def expected_people(sc):
    """How many people the picture must show (None = a crowd or unknown: the count is not enforced)."""
    people = str(sc.get("people_en") or "").lower()
    if any(w in people + " " + " ".join(sc.get("others") or []).lower() for w in CROWD_WORDS):
        return None
    if sc.get("cover") or sc.get("kind") == "author":
        return 1
    if people.startswith("no people"):
        return 0
    m = re.search(r"exactly\s+(\d+|one|two|three|four|five)\b", people)
    if m:
        w = m.group(1)
        return int(w) if w.isdigit() else {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}[w]
    n = len(sc.get("characters_present") or []) + len(sc.get("others") or [])
    return n if n else None


def redraw_request(specific, general):
    """What a redraw is asked for: the judge's own words about THIS picture first, then at most one general rule. The image prompt
    keeps only about 40 words of it, so the specific part must never be behind the general rules."""
    specific = " ".join(str(specific or "").split()).strip(" ;.")
    rule = str(general or "").split(";")[0].strip(" ;.")
    return "; ".join(x for x in (specific[:170], rule[:150]) if x)


def check_images(jobs, models=None):
    """ONE Gemini call looks at up to CHECK_BATCH pictures. Returns a list with (score, what is missing) or None for
    each picture; returns None if the check is not available (the pictures are then kept as they are)."""
    blocks = []
    for k, j in enumerate(jobs, 1):
        sc = j["sc"]
        sheets = sc.get("look_sheets") or []
        blocks.append({"n": k, "narration_fa": sc["narration_fa"],
                       "intended_picture": sc.get("visual_en", sc.get("action_en", "")),
                       "exact_people": sc.get("people_en") or "", "must_show": sc.get("must_show") or [],
                       "kind": sc.get("kind") or "event", "cover": bool(sc.get("cover")),
                       "expected_people": expected_people(sc),
                       "character_sheets": sheets, "era": str(sc.get("era_en") or "").split(". Clothing")[0],
                       "glasses_for": [x.split(":")[0] for x in sheets if _GLASSES_RX.search(x)]})
    ref_names = []
    for j in jobs:
        for n in (j["sc"].get("characters_present") or []):
            if n in CAST_REFS and n not in ref_names:
                ref_names.append(n)
    ref_names = ref_names[:4]
    style_img = None
    try:
        sp_ = STYLE_REF.get("path")
        if sp_ and Path(sp_).exists():
            style_img = Path(sp_).read_bytes()
    except Exception:  # noqa: BLE001
        style_img = None
    ref_note = ""
    if ref_names:
        ref_note = ("\nAfter the pictures come REFERENCE portraits of characters, labeled IMAGE "
                    f"{len(jobs) + 1} and up: {json.dumps({n: len(jobs) + 1 + k for k, n in enumerate(ref_names)}, ensure_ascii=False)} "
                    "(character name: its IMAGE number). Every picture must show that character with THE SAME face (face shape, "
                    "eyes, nose, hair, age) and the same clothes as in his or her reference portrait.\n")
    if style_img:
        ref_note += (f"\nThe LAST image (IMAGE {len(jobs) + len(ref_names) + 1}) is the STYLE REFERENCE of the whole video. For \"style_ok\": "
                     "false when a picture differs from it in drawing technique, line weight, shading, paper tone or head-to-body proportions.\n")
    prompt = f"""You check illustrations for a video. The pictures to check are labeled IMAGE 1 to IMAGE {len(jobs)}.
For each one you get the Persian narration that is read while it is shown, the intended picture, and (maybe) the look
sheets of its characters. Items: {json.dumps(blocks, ensure_ascii=False)}
{ref_note}
For EACH picture return:
- "score" 0-10: how clearly it shows the main subject and main action of ITS narration (10 = a viewer understands what is
  said just by looking; 0 = unrelated). Strict limits:
  * the EVENT of the narration (a death, a fight, a meeting, a departure, a discovery...) must be recognisable; a calm
    or unrelated picture of a place or a person gets at most 3;
  * a killing or murder: it is shown GENTLY (killer, weapon or threat and victim in a soft storybook moment); an explicit,
    bloody or gory scene, a wound or open flesh, a body under a sheet, or a person hanging: at most 2; a killing that cannot be
    recognised at all (only a calm place or only mourners): at most 4. A death by illness, age or accident: shown by the grief of
    the living and objects (candle, flower, empty chair or bed); ANY dead lying body: at most 3. A ghost or spirit must be a
    translucent glowing figure with the person's shape and clothes; only a halo, light or mist: at most 3;
  * two bodies that merge under one head, a body with two heads, or a man in a dress or women's clothes (or a woman in men's
    clothes) against his or her sheet: at most 2;
  * the place and situation must fit the narration (inside/outside, kind of place, time, weather), else at most 5;
  * every character of the sheets must be visible in the picture; one missing: at most 5;
  * FACE CHANGE: compare the face of EVERY character with his or her REFERENCE portrait (face shape, eyes, nose, mouth, hairstyle and hair color,
    beard or no beard, age, scar): a face or hairstyle that clearly differs from the reference (another person, straight vs curly hair, a different
    age or gender, a mustache that is not in the reference): at most 4 and "trait_ok" false;
  * who does what to whom must match the narration (for example the mother nurses the daughter, not the other way
    round); roles swapped between the people: at most 3;
  * people who just stand and face the viewer or look into the camera with no action of the narration: at most 5;
  * STYLE: every picture must be the same hand-drawn PENCIL SKETCHBOOK illustration: thin confident contour lines, loose visible sketch
    strokes, soft graphite shading with light hatching, large expressive eyes, hair drawn as many fine flowing strands, attractive
    semi-realistic characters on white paper, softly sketched backgrounds. A colored picture, a photo-like, 3D, flat vector, painted,
    smooth digital or heavy dark look, characters whose heads are suddenly much bigger (a chibi look) or whose style differs from
    the other pictures: at most 3; a picture that looks like a PHOTOGRAPH, a film still, a realistic render or a dark cinematic picture
    (real skin, real fabric, deep black background, no visible pencil strokes) is ALWAYS wrong, even when all the pictures look like that: at most 2;
  * AGE: a grown-up (young man or woman) of the narration drawn as a child, or a child drawn as a grown-up: at most 2;
  * ACTION ON A BODY PART: something put on, touching or done to one part of the body (eyelids, lips, hand, ear) must be on exactly that part;
    on another part (juice for the eyelids put on the mouth): at most 2;
  * HANDS AND LEGS: count them: a person with 3 or more arms or hands, or 3 or more legs: at most 2 and "limbs_ok" false;
  * TOO EARLY: a transformed look (for example a man with a donkey head) before the narration of this picture says it: at most 2;
  * SCALE: a person much bigger or much smaller than the others at the same distance (a giant or a dwarf; a child is smaller by
    nature): at most 4;
  * a missing arm, hand or head, or a hand growing from the wrong place: "limbs_ok" false;
  * SEA: a person at sea who stands or walks on the water or on the waves, or floats with no boat or ship, or a vessel that is not visible: at most 2;
  * WALKING ON WATER (any water: sea, river, lake, lagoon, waves): a person who stands, walks or runs ON the surface of the water or on waves: at most 2;
  * WAIST-UP FRAMING IS INTENDED: people are drawn from the waist up on purpose; missing legs or feet are NOT a mistake (never lower a score for them);
  * BIG HEAD / CARICATURE: a head bigger than one third of the visible figure, a bobblehead, a chibi or caricature look, or a body that is tiny or missing under
    the head (also for children: a child's head is at most about one third of the upper body): at most 2 and "proportion_ok" false;
  * CREATURE ANATOMY: a creature (crocodile, dragon, snake, lion...) with two bodies, two heads, a doubled body or a body and a head that do not belong together,
    or missing parts: at most 2 and "animal_ok" false;
  * SAME PERSON TWICE: the same character (same face and clothes) drawn two times in one picture, a copy of him or her beside himself or herself: at most 2 and "extra_face" true;
    a picture at the shore, on a beach or dock or in a village when the narration is at sea (a boat, a ship, rowing, the open water, a person going to sea
    by ship): at most 2;
  * DESERTED ISLAND: when the narration puts the hero alone on a deserted island, any other person or figure (also small or far away), a street,
    an alley, houses or a town in the picture: at most 2;
  * CREATURE IN THE WRONG PLACE: a shark, a fish, a whale or another sea creature in the sky, in the clouds or on dry land: at most 2;
  * MERGED FACE: a creature (a shark, a fish) whose head or face is the same as, or mixed with, a person's face, or a person with an
    animal's head: at most 2 and "extra_face" true;
  * LIMBS ON THE HEAD: feet, legs, hands or arms that grow out of or are stuck to the head, or a head attached to a limb: at most 2
    and "limbs_ok" false;
  * ANATOMY COUNT (count it for EVERY person): one head, two arms, two hands, two legs, two feet. Toes sticking out of a shoe, a hand inside or
    touching a shoe, three or more legs, two bodies standing side by side that have six legs, a head clearly bigger than one fifth of the body,
    a person with no hands: at most 2 and "limbs_ok" false;
  * SHORT LEGS: an adult whose legs are clearly shorter than the upper body (hips lower than the middle of the figure, short stubby legs), or legs that
    do not match the body size: at most 3 and "limbs_ok" false;
  * LOW DRAWING QUALITY / UNATTRACTIVE: crude, scribbled, childish or unfinished drawing, flat empty faces, ugly or lifeless characters, an unclear
    composition: at most 4 (the score is for a finished, beautiful, carefully drawn illustration with attractive faces and rich detail);
  * UNRELATED STANDING PEOPLE: several people who only stand in a row or pose and take no part in the event of the narration, or a person, place or
    object that the narration does not mention: at most 3;
  * FIGHT WEAPONS: weapons that merge into each other or into the hands, bent, unequal or incomplete weapons, or two fighters melted into one shape: at most 3;
  * IDENTICAL GROUP: three or more people of one kind (wizards, witches, soldiers, guards, brothers...) who look alike (same face, hair, beard, hat or robe): at most 3;
  * KEY EVENT: an important event of the story (a death, a discovery, a fight, a turning point) where the main character only stands beside a person who has nothing to do
    with the event, or where the event and its result are not drawn: at most 3;
  * INVENTED THINGS: a monster, ghost, needle, syringe or another striking object that its narration does not name (guards, forces, shadows or
    pain are people and shadows, not monsters; an experiment is not a needle): at most 2;
  * HIGH POINT: the narration tells a fight, a catch, a hunt or another high point but the picture does not show that action (the creature
    or the opponent missing, the person only sitting or standing calmly): at most 3;
  * SIGNATURE TRAIT: a character whose sheet names a visible body trait (a hunchback, a limp...) must clearly show it and look like
    the adult of the sheet (a hunchback man has a big visible hump and a stooped body and is never a boy or a straight figure):
    "trait_ok" false, at most 3 (a hump required by the sheet is NOT a proportion mistake);
  * EXTRA FACE: a second face, an eye, a mouth or any face-like shape on a forehead, hat, hair, shirt, hand, shadow or wall: "extra_face" true, at most 2;
  * PROPORTIONS: legs clearly shorter than the torso, tiny or huge hands or feet, arms too short or too long, a body part out of scale
    with the others of the same person: "proportion_ok" false, at most 2;
  * VEHICLE: a carriage, coach, cart, wagon or chariot without its horses (or other pulling animals) in front of it, or horses that are
    not attached to it: "vehicle_ok" false, at most 3;
  * CLOTHES FIT THE JOB: every person wears what his or her job, class and the era say (a merchant in a merchant's coat,
    a servant in plain work clothes, a soldier in uniform ONLY if he is a soldier); a wrong costume: at most 4;
  * CLOTHES FIT THE SITUATION: a person who wears pajamas, a nightgown or a bathrobe while the narration is NOT about
    going to bed, sleeping, waking up or lying ill in bed: at most 4;
  * EVENT AND CREATURE: the narration tells an event (an attack, a chase, a trap, a fall, a death, a rescue...) or names a
    creature or a thing (a dinosaur, a cage, a vehicle) but the picture shows only people standing or walking calmly, or the
    creature is missing: at most 3;
  * EMPTY PICTURE: an empty room, an empty landscape, an empty street, a lone table, chair or object, a name or a text on a piece of wood, or any
    picture without the people or the creature that do the action of ITS narration sentence, while the sentence tells an event: at most 2 and "text_ok" false;
  * WRONG KIND OF CREATURE: a creature that is not the kind that the sentence names (an octopus drawn as a shark, a dog drawn as a monster,
    a horse as a person, a sea creature in the sky): at most 2 and "animal_ok" false;
  * CHILD AS ADULT: a person that the narration calls a child (or a character sheet under 13 years) who has an adult body, an adult face or
    the height of the adults: at most 3 and "age_ok" false;
  * SCALE: a person bigger than the ship, the boat, the house or the door next to him or her: at most 3 and "proportion_ok" false;
  * SEATED OR CARRIED: a person sitting with one leg or without legs, a body carried in the arms that has extra legs standing on the ground,
    a body inside the wheel of a ship, or a person with a diving helmet who is not diving: at most 2 and "limbs_ok" false;
  * PLACE MATCH: the place that is visible (jungle, laboratory, road, cage, room...) is not the place that the narration
    names: at most 4;
  * PLACE DETAIL: a bare, empty or generic place that lacks the objects, materials and light that "intended_picture" names
    (so the viewer cannot tell where and in what situation this is): at most 5;
  * a face or a body cut off by the border of the picture, or a zoomed close-up, at most 4;
  * LOOK AT EVERY BODY: one head, two arms, two hands (five fingers each), two legs. A person with a third arm or hand,
    extra fingers or legs, a missing head or a headless body, a head on the wrong place, merged or floating bodies, melted
    faces, or a head lying on an object: at most 2. Hands that hold nothing but look doubled: at most 4; doubled, stacked or extra shoes, an extra or deformed foot, a deformed hand: at most 2 and "limbs_ok" false;
  * COUNT THE PEOPLE: their number and kind must equal "exact_people" (for example one mother and ONE child: two girls
    next to the mother is wrong); one person too many or too few: at most 4. Any extra figure that is not in "exact_people" (a small person far away,
    a crowd, a face in a window, a figure in a painting or a statue that looks like a person): at most 3;
  * SMILE IN A BAD MOMENT: a person who smiles or laughs in a fight, a threat, danger, grief, hunger, loss or another bad situation: at most 3;
  * FACE FEELING: the faces must show the feeling of the moment (worry, fear, joy, sadness, anger, shock...) that fits the
    narration and the place; blank, smiling-by-default or wrong-feeling faces (a smile at a death, a calm face in danger):
    at most 5;
  * every item of "must_show" must be visible; two or more of them missing: at most 5;
  * two different people who look like twins or clones (the same face, the same hair, the same clothes): at most 3, and
    the person who rescues, helps, attacks or talks to another person must not look like that other person;
  * with 3 or more people, any two with the same hair color or the same color of shirt or trousers: at most 4;
  * when "cover" is true: ONE writer (the gender and age in "exact_people"; a wrong gender: at most 3) INDOORS in the LOWER
    half, doing something with writing (desk, typewriter, library table, reading), seen from the side or behind (no
    portrait); outdoors: at most 3; the UPPER 40 percent must be an EMPTY plain wall: any
    object, window, shelf full of books, text or person in that upper wall, a second person, or no writer: at most 4;
  * any insect, beetle or other animal on the table or anywhere (kind "author"), or a ceiling, ceiling beam or ceiling lamp visible in the picture: at most 4;
  * kind "author": the writer must be ACTIVELY WRITING (a pen touching paper, or hands on the keys of a typewriter), not reading or idle: at most 4;
  * a head twisted backward, a neck turned unnaturally or a face looking over the shoulder at the viewer (kind "author"): at most 2;
  * AGE FIT: a person who looks like a child but is a bride, a groom, a lover or in a wedding scene: at most 3;
  * kind "author" (and "cover" false): ONE writer of the gender in "exact_people", seen from behind or the side (no portrait),
    INDOORS in a library with bookshelves and a large EMPTY plain wall area in the upper middle (nothing hangs there: the program
    adds a painting later); any object, frame, shelf, lamp, window or plant in that upper-middle wall area, or a writer whose
    head reaches it: at most 4; a wrong gender: at most 3; any other person: at most 3. Kind
    "book": the book as an object with readers and ONE sign of THIS story (never an insect, beetle, animal or creature; one on the desk or on the book: at most 3); kind "theme": a symbolic scene made of things of
    THIS story; an unrelated landscape or a random scene for these kinds: at most 3.
- "look_score" 0-10, only when sheets are given: each person looks like his or her sheet and like his or her reference
  portrait (same face shape, eyes, nose, hair, age, build, clothes); a person whose face, hair or age is clearly different
  from the reference: at most 3; a face that differs from the reference in face shape, eye shape, nose, hairstyle or age
  even slightly (it could be another person): at most 5; a face that is blurred, distorted or too small to see: at most 5; several people are
  clearly different from each other in face, body, hair and clothes (with 3 or more people, any two with the same hair
  color or clothes colors: at most 4); clothes and objects fit the era (10 = all correct).
- "people_count": the NUMBER of people you can see in the picture. Count EVERY person (the same character drawn twice counts as two people): also small ones, far away, in a
  window or doorway, in a painting or a statue, half hidden or cut by the border. Count first, then compare with
  "expected_people" (null = a crowd, do not compare).
- A character that is NOT human (a shape, an animal, a robot, a creature: its look sheet says so) counts as a person in
  "people_count"; for it "limbs_ok" is true when its body matches its look sheet with no extra and no missing parts, and
  "hands_per_person" is [].
- "limbs_ok": false if ANY person has a wrong body (when you are NOT SURE about the count of a hand, an arm or a leg, say false). Look at EVERY person from the head down to the feet, one by one and COUNT
  the hands of each person (exactly two, never three: look at hands that hold something, at hands near the face and at hands
  between two people, they are often doubled): more or fewer than two legs, two arms, two hands or two feet (a third leg or a doubled leg between two standing people is
  common: check it), a doubled, missing or misplaced head, merged bodies; ALSO look closely at every FOOT and every HAND: a doubled, stacked or extra shoe or boot, two shoes on
  one foot, a third foot, merged or twisted feet, a foot pointing the wrong way, or a deformed hand (fused, bent or missing fingers, more than five
  fingers, a twisted wrist) (when unsure, say false). Otherwise true.
- "head_ok": false when the head of ANY person is even a little too big for his or her body (a big-head, chibi, bobble-head or toy look; a
  natural head is about one seventh to one eighth of the body height; when in doubt say false), or when the people at the same distance have very different head sizes.
  Otherwise true.
- "style_ok": false when the picture looks like a photograph, a film still or a realistic render (always, whatever the other pictures look like), or when it is NOT the same hand-drawn pencil sketchbook illustration as the other pictures of this call
  (it looks colored, 3D, painted, photographic, flat vector, smooth digital or very dark, or its line work and shading differ
  clearly from the other pictures). Otherwise true.
- "hands_per_person": a list with ONE number for each person you can see: how many HANDS that person has in the picture
  (count them one by one: two is right; three or more is a mistake that must be reported here).
- "twins": true if two people in the picture look alike (the same face, the same hair or the same clothes).
- "glasses": true if a person wears eyeglasses although his or her sheet does not say so (only the people named in "glasses_for" wear glasses).
  "glasses_ok": when "glasses_for" is not empty: false if ANY person named there has NO eyeglasses on the face, or if the eyeglasses are
  deformed (a missing or uneven lens, lenses merged into the eyes or the face, a frame that crosses the face wrongly); otherwise true (always true when "glasses_for" is empty).
- "age_ok": false when a named character looks clearly younger or older than the age of his or her look sheet (a child instead of an
  adult or an adult instead of a child) or than his or her reference portrait. Otherwise true.
- "idle": true when ANY person (named or not) only stands, sits or poses and is NOT visibly DOING the action of ITS "narration_fa" sentence with the
  body (pictures are framed from the waist up: judge the hands, shoulders, head and eyes, not the legs). Otherwise false.
- "trait_ok": false when a character with a visible body trait in its sheet (hunchback...) does not show it or looks like a child. Otherwise true.
- "extra_face": true when a second face or a face-like shape appears anywhere except on the real head of a person. Otherwise false.
- "proportion_ok": false when any person has legs shorter than the torso or a body part clearly out of scale. Otherwise true.
- "vehicle_ok": false when a carriage, coach, cart, wagon or chariot lacks its harnessed horses (true when there is no such vehicle).
- "outfit_ok": false when the clothes of a person clearly contradict his or her job or class in the description (a writer in a guard's
  uniform, a farmer in royal robes, a servant in a general's uniform). Otherwise true.
- "invented": true when the picture shows a monster, ghost, demon, creature or person that the narration and the cast do NOT have
  (for example a monster chasing people when the sentence only speaks of noise or excitement, or a monster or giant drawn for a figurative word
  such as a «monstrous storm» or «giant waves»: the storm or the waves must be drawn instead). Otherwise false.
- "animal_ok": false when ANY animal or creature (pig, dog, horse, bird, dragon...) has a wrong body: not exactly four legs (a bird two)
  unless its look sheet says otherwise, two heads, a head WITHOUT clearly visible eyes, nose and mouth, a flat or melted face, a tail growing
  from the belly or the side instead of the rear, a doubled or merged body, extra limbs. Count the legs and the heads of EVERY animal.
  Otherwise true; when unsure say false.
- "text_ok": false when the picture does NOT show the main subject and the action of ITS "narration_fa" sentence: the sentence says the
  animals gather but the picture shows people; another number of subjects; another place; another action. Judge by the sentence first
  ("intended_picture" is only a help). Otherwise true.
- "duplicate": true when the SAME person (same face, hair and clothes) appears twice in one picture (a copy, a twin, a reflection
  that looks like a second person, an extra head or a second body of the same person).
- "missing": a short English phrase: the key thing that is missing or wrong (empty if the score is 8 or more).
- "fix_en": only if the score is below 8: what a new picture must clearly show, in POSITIVE words, at most 22 words
  (for example "a woman lying motionless on the ground, two men standing over her in shock, all fully visible, wide shot").
Return JSON {{"checks": [{{"n": 1, "people_count": 2, "limbs_ok": true, "head_ok": true, "style_ok": true, "hands_per_person": [2, 2], "twins": false, "glasses": false, "glasses_ok": true, "age_ok": true, "animal_ok": true, "text_ok": true, "idle": false, "extra_face": false, "trait_ok": true, "proportion_ok": true, "vehicle_ok": true, "outfit_ok": true, "invented": false, "duplicate": false, "score": 7, "look_score": 7, "missing": "...", "fix_en": "..."}}]}} with one item per picture."""
    try:
        out = gemini_json(prompt, minutes=4, models=models or CHEAP_MODELS,
                          images=[j["img"].read_bytes() for j in jobs] + [CAST_REFS[n].read_bytes() for n in ref_names] + ([style_img] if style_img else []))
        time.sleep(3)
        by_n = {}
        for c in out.get("checks") or []:
            if isinstance(c, dict) and str(c.get("n", "")).isdigit():
                by_n[int(c["n"])] = c
        res = []
        for k, j in enumerate(jobs, 1):
            c = by_n.get(k)
            if not c:
                res.append(None)
                continue
            score = int(c.get("score", 10))
            if j["sc"].get("look_sheets"):
                score = min(score, int(c.get("look_score", 10)))
            specific = str(c.get("fix_en") or c.get("missing", "")).strip()
            fix = ""                       # general rules collected below; the judge's own request is put in front of them at the end
            try:
                if j["sc"].get("look_sheets") and int(c.get("look_score", 10)) < MIN_SCORE:
                    fix = ("every person with exactly the face shape, eyes, nose, hairstyle and age of his or her reference "
                           "image, the same person as in the other pictures; " + fix)[:200]
            except (TypeError, ValueError):
                pass
            exp, pc = expected_people(j["sc"]), c.get("people_count")
            if isinstance(exp, int) and isinstance(pc, (int, float)) and not isinstance(pc, bool) and int(pc) != exp:
                score = min(score, 2 if int(pc) > exp else 4)         # counted by the judge, enforced by the program
                fix = (f"exactly {exp} {'person' if exp == 1 else 'people'} in the whole picture, nobody else anywhere; "
                       + fix)[:200]
            hp = c.get("hands_per_person")
            many = isinstance(hp, list) and any(isinstance(x, (int, float)) and not isinstance(x, bool) and x > 2 for x in hp)
            if c.get("limbs_ok") is False or many:
                score = min(score, 2)
                fix = ("every person with exactly one head, two arms, two hands and exactly two legs, hands hidden behind "
                       "the back or in pockets, no third hand, no third leg, exactly one shoe on each foot; " + fix)[:200]
            if c.get("head_ok") is False:
                score = min(score, 2)
                fix = ("every person with a natural small head about one seventh of the body height, adult proportions, never a big head; "
                       + fix)[:200]
            if c.get("style_ok") is False:
                score = min(score, 3)
                fix = ("a hand-drawn pencil sketchbook illustration with thin contour lines and soft graphite shading on white paper, exactly like the other pictures; "
                       + fix)[:200]
            if c.get("trait_ok") is False:
                score = min(score, 3)
                fix = ("the hunchback man is a grown adult with a big visible hump on his back and a stooped body, never a boy; " + fix)[:200]
            if c.get("extra_face") is True:
                score = min(score, 2)
                fix = ("every head has exactly one face; no second face or face-like shape on any forehead, hat, hair, clothes or shadow; " + fix)[:200]
            if c.get("proportion_ok") is False:
                score = min(score, 2)
                fix = ("natural adult proportions seen from the waist up, natural head size, broad shoulders, normal hands; " + fix)[:200]
            if c.get("vehicle_ok") is False:
                score = min(score, 3)
                fix = ("the carriage is pulled by two harnessed horses fully visible in front of it; " + fix)[:200]
            if c.get("glasses") is True:
                score = min(score, 4)
                fix = ("only the person whose sheet says so wears eyeglasses, everybody else has clean natural eyes; " + fix)[:200]
            if c.get("glasses_ok") is False:
                score = min(score, 3)
                fix = ("the bespectacled person wears simple round thin-framed eyeglasses with two clear equal round lenses, clearly visible on the face; " + fix)[:200]
            if c.get("age_ok") is False:
                score = min(score, 3)
                fix = ("every named person at exactly the age of his or her reference image, never a child instead of an adult or the other way round; " + fix)[:200]
            if c.get("idle") is True:
                score = min(score, 4)
                fix = ("seen from the waist up, hands, shoulders and eyes busy with the action of the sentence; " + fix)[:220]
            if c.get("outfit_ok") is False:
                score = min(score, 3)
                fix = ("every person wears clothes that fit his or her job and class, never another profession's uniform; " + fix)[:220]
            if c.get("invented") is True:
                score = min(score, 2)
                fix = ("draw ONLY the characters and things of the story and the sentence: no monster, ghost or invented creature; " + fix)[:220]
            if c.get("animal_ok") is False:
                score = min(score, 2)
                fix = ("every animal has a normal body: four legs, ONE head with two eyes, a nose and a mouth clearly drawn, the tail at the REAR; " + fix)[:220]
            if c.get("text_ok") is False:
                score = min(score, 3)
                fix = ("show EXACTLY what the narration sentence says: its subjects (animals if animals, people if people), its action and its place; " + fix)[:220]
            if c.get("duplicate") is True:
                score = min(score, 2)
                fix = ("every person appears exactly ONCE with one head and one body, never a copy or a second version of the same person; " + fix)[:200]
            if c.get("twins") is True and isinstance(exp, int) and exp >= 2:
                score = min(score, 3)
                fix = ("the people with clearly different faces, hair colors and clothes colors; " + fix)[:200]
            box = c.get("painting_box")
            try:
                box = [float(x) for x in box][:4] if isinstance(box, (list, tuple)) and len(box) >= 4 else None
                if box and not (0 <= box[0] < box[2] <= 1000 and 0 <= box[1] < box[3] <= 1000):
                    box = None
            except (TypeError, ValueError):
                box = None
            if box:
                fr = c.get("painting_free")
                fr = {k_: (fr.get(k_) is True) for k_ in ("bottom", "top")} if isinstance(fr, dict) else {}
                box = {"box": box, "free": fr}
            res.append((score, redraw_request(specific, fix), box))
        return res
    except (GeminiBlocked, GeminiQuotaExhausted):
        raise
    except Exception as e:  # noqa: BLE001
        print("Image check skipped:", e, flush=True)
        return None


def _is_multi(sc):
    return len(sc.get("characters_present") or []) + len(sc.get("others") or []) >= 2


def _judge_groups(todo, jobs):
    """Pictures with 2 or more people (counting them and telling twins apart is hard) are judged by the stronger
    models, the others by the cheap ones. The number of Gemini calls stays about the same; a finished quota falls
    back to the next model by itself."""
    multi = [k for k in todo if _is_multi(jobs[k]["sc"])]
    ms = set(multi)
    single = [k for k in todo if k not in ms]
    out = []
    for lst, models in ((multi, WRITE_MODELS), (single, CHEAP_MODELS)):
        for a in range(0, len(lst), CHECK_BATCH):
            out.append((lst[a:a + CHECK_BATCH], models))
    return out


WRITER_SCENES = ("the writer sits at a wooden writing desk and writes in a thick open book with a pen, a lamp and "
                 "manuscript pages on the desk",
                 "the writer sits at a long reading table in a quiet library, a notebook and a pen in front, tall stacks of books "
                 "and a reading lamp on the table",
                 "the writer sits in an armchair beside a small table and reads a handwritten manuscript, a cup of tea and a "
                 "pile of pages on the table")


def author_gender(book):
    """'woman' / 'man' / '' from Wikidata (property P21) of the author's Wikipedia page: no Gemini call, no guessing."""
    try:
        t = wiki_search("en", book.get("author_en") or "")
        if not t:
            return ""
        d = wiki_api("en", {"action": "query", "prop": "pageprops", "ppprop": "wikibase_item", "redirects": 1, "titles": t[0]})
        qid = d["query"]["pages"][0]["pageprops"]["wikibase_item"]
        r = requests.get(f"https://www.wikidata.org/wiki/Special:EntityData/{qid}.json", headers=WIKI_HEADERS, timeout=40)
        r.raise_for_status()
        cl = r.json()["entities"][qid]["claims"].get("P21") or []
        sex = cl[0]["mainsnak"]["datavalue"]["value"]["id"]
        return {"Q6581072": "woman", "Q6581097": "man"}.get(sex, "")
    except Exception as e:  # noqa: BLE001
        print("Author gender not found:", e, flush=True)
        return ""


WRITER_CUES = {
    "woman": "a woman with long hair pinned up in a bun and a few loose strands on her shoulders, narrow shoulders, a long dress with a shawl",
    "man": "a man with short hair, broad shoulders, a jacket and trousers",
}
_MALE_WORDS = re.compile(r"\b(man|male|he|his|him|gentleman|beard|mustache|moustache|boy)\b", re.I)
_FEMALE_WORDS = re.compile(r"\b(woman|female|she|her|lady|girl|dress|skirt|blouse)\b", re.I)


def writer_look(a):
    """The look sheet of the writer. The gender is a fact (Wikidata): when the sheet of the robot says the other gender, or
    says nothing visible from behind, the sheet is built from clear gender cues (hair, shoulders, clothes), because a
    writer seen from behind is otherwise drawn as a man."""
    a = a or {}
    gender = a.get("gender") if a.get("gender") in WRITER_CUES else ""
    look = str(a.get("look_en") or "").strip()
    if not gender:
        return look or "a writer"
    wrong = _MALE_WORDS.search(look) if gender == "woman" else _FEMALE_WORDS.search(look)
    if not look or wrong:
        return WRITER_CUES[gender]
    return f"{look}; {WRITER_CUES[gender]}"


def design_author(book, src):
    """ONE small Gemini call: who the writer is (gender, age, outfit of the writer's time) and 4 indoor writing places
    of the writer's time. The look is pasted into every writer picture, so it never changes."""
    prompt = f"""The novel "{book['title_en']}" was written by {book['author_en']}. Return JSON with exactly these keys:
- "gender": "woman" or "man" (the real gender of this writer{(": it is a " + book["author_gender"]) if book.get("author_gender") else ""}).
- "age": the age of the writer when the book was written (a number).
- "look_en": 25 to 35 English words: gender, age, hair (length and style, visible from behind), build and the clothes (colors)
  of that writer in the time when the book was written. The gender in the words is the one of "gender" above. No face details.
  Starting points so that the writers of different videos do not look alike (the real gender, age and era of the writer always win):
  main outfit color {WRITER_OUTFITS[writer_slot(None, book) % len(WRITER_OUTFITS)]}, hair {WRITER_HAIRS[(writer_slot(None, book) // 3) % len(WRITER_HAIRS)]} (a writer who was old then may have gray or white hair),
  build {WRITER_BUILDS[(writer_slot(None, book) // 5) % len(WRITER_BUILDS)]}.
- "scenes_en": 4 English texts of 25 to 40 words, each ONE different INDOOR place and activity that has to do with
  writing, fitting the writer's own time (a writing desk with pen and ink; a typewriter only if typewriters already existed;
  a library reading table with stacks of books; an armchair with a manuscript...). Each starts with "the writer sits" and
  names 4 concrete objects. Everything stands in the LOWER part of the picture; nothing is outdoors."""
    try:
        d = gemini_json(prompt, minutes=4, models=CHEAP_MODELS)
        sc = [" ".join(str(x).split()) for x in (d.get("scenes_en") or []) if str(x).strip()][:4]
        look = " ".join(str(d.get("look_en") or "").split())
        gender = "woman" if str(d.get("gender") or "").lower().startswith("w") else "man"
        gender = book.get("author_gender") or gender          # the fact from Wikidata wins over the guess
        if look and sc:
            print(f"Writer designed: {gender}, {look[:80]}", flush=True)
            return {"gender": gender, "look_en": look, "scenes_en": sc}
    except GeminiQuotaExhausted:
        raise
    except Exception as e:  # noqa: BLE001
        print("Writer design skipped:", e, flush=True)
    return {}


def writer_desk_plan(era, author=None, n=0):
    """Parts about the author, the book or its message: ONE picture plan for all three. The writer (always the same
    person, always indoors) works in a writing-related place in the lower half; the upper part stays an empty wall,
    where the big book with the English names is laid later (make_title_cards)."""
    a = author or {}
    scenes = [x for x in (a.get("scenes_en") or []) if not re.search(r"insect|beetle|bug|cockroach|animal|creature|spider", str(x), re.I)] \
        or list(WRITER_SCENES)
    who = writer_look(a)
    gender = a.get("gender") or "person"
    visual = (f"Horizontal hand-drawn pencil sketchbook scene in two parts, INDOORS in a room, never outdoors. LOWER half: {scenes[n % len(scenes)]}. "
              f"The writer is {who}; seen from behind (back view), the head and the body facing the SAME direction, never a head turned around; exactly "
              f"one head, two arms and two hands. On the desk only paper, a pen and a lamp (no insects, no animals, no creatures anywhere). UPPER 45 percent of the picture: a completely empty plain warm-toned wall with "
              f"a faint soft shadow, no objects, no window, no shelves, no people, no text.")
    return {"kind": "author", "visual_en": visual, "event_en": "the writer works on a book", "cover": True,
            "characters_present": [], "others": [], "roles": {},
            "people_en": f"exactly one person: the writer, a {gender}, seen from behind (back view, head and body facing the wall), nobody else",
            "must_show": [f"one {gender} writer indoors", "a writing-related place (desk, typewriter or library table)",
                          "an empty plain wall in the upper part of the picture"]}


def _no_uniform(t):
    return re.sub(r"\b(?:uniform\w*|police\w*|officer\w*|soldier\w*|guard\w*|military|army|navy|armou?r\w*|costume\w*)\b", "", str(t or ""), flags=re.I)


LIBRARY_ROOMS = (
    "a grand old university library hall with tall wooden bookshelves on both sides, a rolling wooden ladder and a long reading table",
    "a cozy private home study with a stone fireplace at the right side, a leather armchair at the left side and a small round writing table",
    "a quiet stone library with tall arched windows at the sides letting in daylight, dark wooden shelves and a heavy oak table",
    "a library with a wooden gallery balcony at the sides and a spiral iron staircase at the left side, and a green-shaded desk lamp on the table",
    "a bright modern minimal library with white shelves full of books at both sides, a light wooden table and a large floor plant at the right side",
    "an old monastery library with rounded stone arches at the sides, rows of heavy leather-bound books and a simple wooden writing table with a candle",
    "a small cozy library of an old house with warm rugs, stacks of books on the floor, a round globe at the left side and a brass desk lamp",
    "a long narrow library with book-filled shelves on both sides and a long table lit by two hanging lamps",
    "a library of a seaside house with shelves of books at both sides, a small model ship on a low shelf and a wooden writing table",
    "a library with dark red side walls beside the shelves, a velvet chair and a polished desk with a green lamp",
    "a wide public reading room with long tables, tall shelves at the sides and green reading lamps",
    "a library in an old castle with thick stone side walls, wooden shelves, a heavy oak table and a standing iron candle holder at the right side",
)


def library_room(author=None):
    """A different library for every video (the number of videos already posted moves the choice on, so two videos in a row
    never get the same room)."""
    import zlib
    name = str((author or {}).get("name") or (author or {}).get("author_en") or "")
    return LIBRARY_ROOMS[(int(_VARIETY.get("n", 0)) * 5 + zlib.crc32(name.encode("utf-8"))) % len(LIBRARY_ROOMS)]


WRITER_POSES = (
    "sits low at a table in the lower part, seen from the SIDE (face turned down to the paper), ACTIVELY WRITING: the pen tip touches a manuscript page, the arm and shoulder show the writing movement, the other hand rests flat",
    "stands at a tall wooden writing lectern in the lower part, seen from the SIDE, leaning forward and WRITING with a quill pen on a sheet, the other hand holding the edge of the lectern",
    "sits sideways in a leather armchair in the lower part, a big open notebook on the knees, WRITING with a pen, the head bowed over the page",
    "kneels beside a low table covered with papers in the lower part, seen from the SIDE, WRITING quickly on a sheet with a pen",
    "sits on a stool at a high wooden bench in the lower part, seen three-quarter from BEHIND, bent over a page, WRITING with a pen, a stack of pages beside the elbow",
    "leans with one elbow on a table in the lower part, seen from the SIDE, WRITING with a pen while the other hand holds the page flat, a lamp beside it",
)
WRITER_OUTFITS = ("deep green", "burgundy", "navy blue", "mustard yellow", "charcoal gray", "dark teal", "chestnut brown", "plum purple")
WRITER_HAIRS = ("black", "dark brown", "gray", "white", "light brown", "copper red", "blond")
WRITER_BUILDS = ("slim", "stocky", "tall and thin", "broad-shouldered", "heavy-set", "short and wiry")


def writer_slot(author=None, book=None):
    """A number that is different for every video (the number of videos already posted + the name of the writer): it picks the pose,
    the outfit color, the hair and the build of the writer, so the writers of different videos never look and sit alike."""
    import zlib
    a = author or {}
    name = str(a.get("name") or a.get("author_en") or (book or {}).get("author_en") or "")
    return int(_VARIETY.get("n", 0)) * 7 + zlib.crc32(name.encode("utf-8"))


def author_library_plan(author=None):
    """The ONE picture about the writer: the first picture of the video. A library; on its wall a framed painting of a samurai."""
    a = author or {}
    who = writer_look(a)
    gender = a.get("gender") or "person"
    visual = (f"Horizontal pencil sketchbook scene INDOORS in {library_room(a)}. The back wall rises to the very top edge of the picture "
              f"(NO ceiling, NO beams visible) and its upper middle is a large completely EMPTY plain smooth wall area, about 36 percent of the "
              f"picture width and height (nothing hangs on it: no frame, picture, shelf, lamp, window, plant or text). "
              f"A {gender} writer, {_no_uniform(who)}, in plain ordinary clothes of his or her era, {WRITER_POSES[writer_slot(a) % len(WRITER_POSES)]}. "
              f"The face is turned down to the paper, never toward the viewer. On the table only a notebook, paper and a lamp "
              f"(no insects, no animals). One head, two arms, two hands.")
    return {"kind": "author", "visual_en": visual, "event_en": "the writer sits in a library", "cover": False,
            "characters_present": [], "others": [], "roles": {}, "emotion_en": "",
            "people_en": f"exactly one person: the writer, a {gender}, seen from the side or three-quarter back view, actively writing, nobody else",
            "painting": True,
            "must_show": [f"one {gender} writer indoors", "a library with bookshelves", "a large empty plain wall area in the upper middle of the picture"]}


def _ass_rect(x1, y1, x2, y2):
    return f"m {x1} {y1} l {x2} {y1} {x2} {y2} {x1} {y2}"


def _wrap_latin(text, size, width_px):
    import textwrap
    maxch = max(int(width_px / (0.62 * size)), 4)
    return textwrap.wrap(text, maxch, break_long_words=False) or [text]


def cover_ass(title, author, font, bold, title_fa=""):
    """An ASS file (drawn by ffmpeg/libass, no extra library) with a BIG book standing in the background: leather cover,
    spine, page edges, gold frame, and the English title and author name on its cover."""
    X1, Y1, X2, Y2 = 752, 70, 1312, 590                # the cover: top middle of a 2064x1161 canvas (62 % size), so the writer stays visible below
    fx1, fy1, fx2, fy2 = X1 + 70, Y1 + 30, X2 - 30, Y2 - 30
    cx = (fx1 + fx2) // 2
    width = fx2 - fx1 - 36

    def shape(layer, color, rects, alpha="00", blur=0):
        path = " ".join(_ass_rect(*r) for r in rects)
        tag = f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H{color}&\\1a&H{alpha}&" + (f"\\blur{blur}" if blur else "") + "\\p1}"
        return f"Dialogue: {layer},0:00:00.00,0:00:10.00,Card,,0,0,0,,{tag}{path}{{\\p0}}"

    ev = [shape(0, "000000", [(X1 + 14, Y1 + 18, X2 + 24, Y2 + 28)], alpha="80", blur=10),          # shadow
          shape(1, "C8E6F1", [(X1 + 8, Y1 + 8, X2 + 16, Y2 + 16)]),                              # page block
          shape(2, "9FB8C4", [(X2 + 4, Y1 + 14, X2 + 5, Y2 + 14), (X2 + 9, Y1 + 14, X2 + 10, Y2 + 14),
                              (X1 + 14, Y2 + 4, X2 + 14, Y2 + 5), (X1 + 14, Y2 + 9, X2 + 14, Y2 + 10)]),   # page lines
          shape(3, "1A1A6B", [(X1, Y1, X2, Y2)]),                                                # leather cover
          shape(4, "0E0E40", [(X1, Y1, X1 + 38, Y2)]),                                           # spine
          shape(5, "37AFD4", [(X1 + 38, Y1, X1 + 42, Y2), (fx1, fy1, fx2, fy1 + 4), (fx1, fy2 - 4, fx2, fy2),
                              (fx1, fy1, fx1 + 4, fy2), (fx2 - 4, fy1, fx2, fy2),
                              (fx1 + 12, fy1 + 12, fx2 - 12, fy1 + 14), (fx1 + 12, fy2 - 14, fx2 - 12, fy2 - 12),
                              (fx1 + 12, fy1 + 12, fx1 + 14, fy2 - 12), (fx2 - 14, fy1 + 12, fx2 - 12, fy2 - 12),
                              (cx - 70, 426, cx + 70, 429)])]                                   # gold lines and frame
    for size in (68, 60, 52, 46, 40, 34):             # the biggest title size that fits in 4 lines inside the frame
        tl = _wrap_latin(title, size, width)
        if len(tl) <= 4 and all(len(x) * 0.62 * size <= width for x in tl):
            break
    ty = 272
    ev.append(f"Dialogue: 6,0:00:00.00,0:00:10.00,Card,,0,0,0,,{{\\an5\\pos({cx},{ty})\\fs{size}\\1c&H37AFD4&\\3c&H000000&"
              f"\\bord2\\shad0\\fsp1}}" + "\\N".join(tl))
    if title_fa:                                       # the PERSIAN translation of the title, under the gold line (user rule, Dec 6, 2026)
        tfs = 46
        while tfs > 28 and len(title_fa) * 0.55 * tfs > width:
            tfs -= 4
        ev.append(f"Dialogue: 6,0:00:00.00,0:00:10.00,Card,,0,0,0,,{{\\an5\\pos({cx},452)\\fs{tfs}\\1c&HE6F0F5&\\3c&H000000&\\bord2\\shad0}}"
                  + "\u2067" + title_fa + "\u2069")
    if author:
        al, asz = [author], 34
        for size_try in (42, 36, 30):                  # one line if it fits, else two lines of a smaller size
            one = _wrap_latin(author, size_try, width)
            if len(one) == 1 and len(author) * 0.62 * size_try <= width:
                al, asz = one, size_try
                break
        else:
            al, asz = _wrap_latin(author, 32, width)[:2], 32
        ev.append(f"Dialogue: 6,0:00:00.00,0:00:10.00,Card,,0,0,0,,{{\\an5\\pos({cx},{514 if len(al) == 1 else 504})\\fs{asz}\\1c&HE6F0F5&\\3c&H000000&"
                  f"\\bord2\\shad0\\fsp3}}" + "\\N".join(al))
    return ("[Script Info]\nScriptType: v4.00+\nPlayResX: %d\nPlayResY: %d\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: Card,%s,60,&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,%d,0,0,0,100,100,0,0,1,2,0,5,10,10,0,1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n") % (
        2064, 1161, font, 1 if bold else 0) + "\n".join(ev) + "\n"


CALM_MAX = float(os.environ.get("AZIM_CALM_MAX") or 26)    # brightness spread (0-255) of a calm plain area of the canvas


def region_spread(img, x, y, rw, rh, w, h):
    """How busy a rectangle of the picture is: the spread (standard deviation) of its brightness. A plain wall or canvas
    corner is small; a head, a lamp, a book or a shelf makes it large. None when the rectangle cannot be read."""
    try:
        x, y = max(int(x), 0), max(int(y), 0)
        rw, rh = max(min(int(rw), w - x), 4), max(min(int(rh), h - y), 4)
        raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(img), "-vf",
                                       f"crop={rw}:{rh}:{x}:{y},scale=64:-2,format=gray", "-f", "rawvideo", "-"], timeout=60)
        if len(raw) < 16:
            return None
        m = sum(raw) / len(raw)
        return (sum((b - m) ** 2 for b in raw) / len(raw)) ** 0.5
    except Exception as e:  # noqa: BLE001
        print(f"Painting check could not read the picture ({e}).", flush=True)
        return None


PAINT_ASPECT = 733 / 418           # height / width of the painting file
PAINT_W_FRAC = float(os.environ.get("AZIM_PAINT_W") or 0.17)       # the painting is this part of the picture width wide


def painting_file():
    """The ONE samurai painting of the channel: the user's own picture (a black-and-white samurai kneeling and reading a scroll, only
    the small seal 侍 «samurai» is red), used WITHOUT any change in EVERY video. It is written from the data at the end of this
    script every run, so an old file with the same name in the repository can never replace it."""
    p = WORK / "azim_samurai_painting.jpg"
    try:
        WORK.mkdir(parents=True, exist_ok=True)
        data = base64.b64decode(_PAINTING_B64)
        if not p.exists() or p.read_bytes() != data:
            p.write_bytes(data)
        sg = WORK / "azim_samurai_painting_signed.jpg"
        font = next((f for f in ("/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
                     if Path(f).exists()), None)
        if font and not sg.exists():
            try:                    # «Samurai Reader» as a painter's signature INSIDE the painting, small, in the lower left corner
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(p), "-vf",
                                f"drawtext=fontfile={font}:text='Samurai Reader':fontsize=h*0.030:fontcolor=0x303030@0.85:x=w*0.07:y=h*0.935",
                                "-frames:v", "1", "-q:v", "2", str(sg)], check=True, timeout=60)
            except Exception as e:  # noqa: BLE001
                print(f"Painting signature skipped ({e}).", flush=True)
        if sg.exists():
            return sg
        return p
    except Exception as e:  # noqa: BLE001
        print(f"Samurai painting file could not be written ({e}).", flush=True)
        return None


def _wall_gray(img, x, y, rw, rh):
    """The grey level (0-255) of the plain wall: the mean of a band of the picture, or None."""
    try:
        raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(img), "-vf",
                                       f"crop={int(rw)}:{int(rh)}:{int(x)}:{int(y)},scale=1:1,format=gray",
                                       "-f", "rawvideo", "-"], timeout=60)
        return raw[0] if raw else None
    except Exception as e:  # noqa: BLE001
        print(f"Wall colour could not be read ({e}).", flush=True)
        return None


def _fg_mask(img, x, y, pw, ph, out_path):
    """Writes a raw 8-bit mask (255 = something of the drawing stands IN FRONT of the wall here) for the rectangle of the painting.
    Foreground = pixels that differ from the plain wall colour (thin hatching and specks are ignored); from the TOP-most foreground
    pixel of a column down to the bottom of the rectangle everything is foreground, so the inside of a head, a body or a coat
    (whose colour can equal the wall) hides the painting too. Returns True when the mask was written."""
    try:
        import numpy as np
        from scipy import ndimage as ndi
        raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(img), "-vf", f"crop={pw}:{ph}:{x}:{y},format=gray",
                                       "-f", "rawvideo", "-"], timeout=60)
        if len(raw) != pw * ph:
            return False
        a = np.frombuffer(raw, dtype=np.uint8).reshape(ph, pw).astype(np.float32)
        a = ndi.gaussian_filter(a, 1.5)
        band = a[: max(int(ph * 0.12), 6)]
        wall, sd = float(np.median(band)), float(band.std())
        fg = np.abs(a - wall) > max(28.0, 3.0 * sd)
        fg = ndi.binary_opening(fg, structure=np.ones((3, 3), bool), iterations=2)
        lab, n = ndi.label(fg)
        if n:
            sizes = ndi.sum(fg, lab, range(1, n + 1))
            keep = np.zeros(n + 1, bool)
            keep[1:] = sizes >= 150
            fg = keep[lab]
        fg = ndi.binary_dilation(fg, structure=np.ones((3, 3), bool), iterations=3)
        fg = np.maximum.accumulate(fg, axis=0)               # everything below the top of a thing in front is hidden
        m = ndi.gaussian_filter(fg.astype(np.float32) * 255.0, 1.2)
        Path(out_path).write_bytes(np.clip(m, 0, 255).astype(np.uint8).tobytes())
        return True
    except Exception as e:  # noqa: BLE001
        print(f"Wall mask could not be made ({e}).", flush=True)
        return False


def _frame_d(pw):
    return max(int(pw * 0.055), 5) + max(int(pw * 0.025), 3)


def _framed_h(pw):
    """Height of the painting WITH its frame and mat for a given outer width."""
    return (int((pw - 2 * _frame_d(pw)) * PAINT_ASPECT) + 2 * _frame_d(pw)) // 2 * 2


def stamp_painting(jobs):
    """The library picture of the writer has an EMPTY plain wall on purpose. The fixed painting (the user's own picture, black and
    white, only its seal red) is hung there ON THE WALL: the calmest free place is chosen (a smaller painting is tried when the wall is
    busy), and everything of the drawing that is NOT plain wall inside the painting's rectangle (a head, a lamp, a shelf) is drawn
    again IN FRONT of the painting, so a person or thing in front of the painting hides that part of it."""
    pf = painting_file()
    if not pf:
        return
    pf = str(Path(pf).resolve())
    for k, j in enumerate(jobs):
        sc = j.get("sc") or {}
        if not (sc.get("painting") and sc.get("kind") == "author"):
            continue
        img = j["img"]
        try:
            dims = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                            "stream=width,height", "-of", "csv=p=0:s=x", str(img)], text=True).strip()
            w, h = (int(x) for x in dims.split("x"))
            best = None
            for frac in (PAINT_W_FRAC, 0.15, 0.13, 0.11):
                pw = int(w * frac) // 2 * 2
                ph = _framed_h(pw)
                for cxf in (0.5, 0.40, 0.60, 0.33, 0.67):
                    for tyf in (0.08, 0.05, 0.12, 0.03):
                        x, y = int(w * cxf - pw / 2), int(h * tyf)
                        if x < 4 or x + pw > w - 4 or y + ph > h * 0.62:
                            continue
                        sd = region_spread(img, x, y, pw, ph, w, h)
                        score = (sd if sd is not None else 255.0) + 6 * abs(cxf - 0.5) + 14 * abs(tyf - 0.08)
                        if best is None or score < best[0]:
                            best = (score, x, y, pw, ph, sd)
                if best and best[5] is not None and best[5] <= CALM_MAX:
                    break                                   # a calm wall place was found at this size
            if best is None:
                pw = int(w * 0.12) // 2 * 2
                ph = _framed_h(pw)
                best = (0, max((w - pw) // 2, 0), int(h * 0.06), pw, ph, None)
            _, x, y, pw, ph, sd = best
            tmp = f"painting_tmp_{k}.jpg"
            made = False
            maskraw = WORK / f"painting_mask_{k}.raw"
            if _fg_mask(img, x, y, pw, ph, maskraw):
                d_, b_, m_ = _frame_d(pw), max(int(pw * 0.055), 5), max(int(pw * 0.025), 3)
                fc = (f"[1:v]scale={pw - 2 * d_}:{ph - 2 * d_}:flags=lanczos,pad=iw+{2 * m_}:ih+{2 * m_}:{m_}:{m_}:color=0xe6e6e6,"
                      f"pad=iw+{2 * b_}:ih+{2 * b_}:{b_}:{b_}:color=0x262626,drawbox=x=0:y=0:w=iw:h=ih:color=0x6a6a6a:t=2[p];"
                      f"[0:v]split=2[v0][v1];[v1]crop={pw}:{ph}:{x}:{y},format=rgb24[c];[c][2:v]alphamerge[fg];"
                      f"[v0]drawbox=x={x + 6}:y={y + 8}:w={pw}:h={ph}:color=black@0.22:t=fill[v0s];"
                      f"[v0s][p]overlay={x}:{y}[b];[b][fg]overlay={x}:{y}")
                try:
                    sh(["ffmpeg", "-y", "-loglevel", "error", "-i", img.name, "-i", pf, "-f", "rawvideo", "-pixel_format", "gray",
                        "-video_size", f"{pw}x{ph}", "-i", maskraw.name, "-filter_complex", fc,
                        "-frames:v", "1", "-q:v", "2", tmp], cwd=WORK)
                    made = True
                except Exception as e:  # noqa: BLE001
                    print(f"Painting with the wall mask failed ({e}): plain placing is used.", flush=True)
            if not made:
                sh(["ffmpeg", "-y", "-loglevel", "error", "-i", img.name, "-i", pf, "-filter_complex",
                    f"[1:v]scale={pw - 2 * _frame_d(pw)}:{ph - 2 * _frame_d(pw)}:flags=lanczos,pad=iw+{2 * max(int(pw * 0.025), 3)}:ih+{2 * max(int(pw * 0.025), 3)}:{max(int(pw * 0.025), 3)}:{max(int(pw * 0.025), 3)}:color=0xe6e6e6,pad=iw+{2 * max(int(pw * 0.055), 5)}:ih+{2 * max(int(pw * 0.055), 5)}:{max(int(pw * 0.055), 5)}:{max(int(pw * 0.055), 5)}:color=0x262626[p];[0:v][p]overlay={x}:{y}", "-frames:v", "1", "-q:v", "2", tmp],
                   cwd=WORK)
            shutil.move(str(WORK / tmp), str(img))
            print(f"Samurai painting placed at {x},{y} ({pw}x{ph}) on the {w}x{h} library picture "
                  f"(wall spread {sd if sd is None else round(sd, 1)}, people/things in front hide it: {made}).", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"Samurai painting could not be placed ({e}): the plain picture is used.", flush=True)

def make_title_cards(jobs, book):
    """Parts about the author, the book or its message: the picture (a writer at a desk) is drawn and checked like every
    other picture; here a BIG book with the ENGLISH title and author name is laid over its empty upper wall."""
    if os.environ.get("AZIM_BOOK_ON_PICTURES") != "1":       # user decision (Dec 18, 2026): no big book with the names on the pictures
        return
    cards = [k for k, j in enumerate(jobs) if j.get("card")]
    if not cards:
        return

    def esc(t):
        return re.sub(r"[{}\\]", "", str(t or "")).replace("\n", " ").strip()

    title, author = esc(book.get("title_en")), esc(book.get("author_en"))
    if not title:
        return
    font = setup_sub_font()
    (WORK / "azim_cover.ass").write_text(cover_ass(title, author, font, _sub_bold, esc(book.get("title_fa"))), encoding="utf-8")
    done = 0
    for k in cards:
        img = jobs[k]["img"]
        tmp = f"cover_tmp_{k}.jpg"
        try:
            sh(["ffmpeg", "-y", "-loglevel", "error", "-i", img.name, "-vf",
                f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                f"subtitles=azim_cover.ass:fontsdir=azim_fonts", "-frames:v", "1", "-q:v", "2", tmp], cwd=WORK)
            shutil.move(str(WORK / tmp), str(img))
            done += 1
        except Exception as e:  # noqa: BLE001
            print(f"Book cover {k} failed ({e}): the plain picture is used.", flush=True)
    print(f"Book covers: {done} of {len(cards)} author / book / message parts got the big book with the English names.",
          flush=True)


# 2 videos a day use about 2 x 2,000 of the 10,000 free neurons, so there is room to draw weak pictures again more often.
# (A NEW variable name on purpose: the workflow still sets the old AZIM_REDRAW_FRAC=0.4, which is no longer read.)
REDRAW_SHARE_ENV = os.environ.get("AZIM_REDRAW_SHARE")


def redraw_frac():
    return float(REDRAW_SHARE_ENV or (0.9 if STAGE["v"] == "prep" else 0.6))


REDRAW_MIN_LEFT = float(os.environ.get("AZIM_REDRAW_MIN_LEFT") or 1500)   # fewer free neurons left today: no more redraws, finish the video
STYLE_REF_GEN = os.environ.get("AZIM_STYLE_REF_GEN") == "1"   # a picture as style reference copies its CONTENT too: off by default
DUP_SSIM = float(os.environ.get("AZIM_DUP_SSIM") or 0.55)


def _ssim_pair(a, b):
    """Structural similarity of two pictures (0..1) on small gray copies; None when it cannot be measured."""
    try:
        out = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(a), "-i", str(b), "-lavfi",
                              "[0:v]scale=160:90,format=gray[x];[1:v]scale=160:90,format=gray[y];[x][y]ssim", "-f", "null", "-"],
                             capture_output=True, text=True, timeout=60).stderr
        m = re.search(r"All:([\d.]+)", out)
        return float(m.group(1)) if m else None
    except Exception:  # noqa: BLE001
        return None


PHOTO_FIX = ("a LIGHT hand-drawn pencil sketch in bright daylight on WHITE paper: thin gray pencil lines, light hatching, "
             "large areas of bare white paper")


def _chroma(path):
    """Mean colour strength (max channel - min channel, 0..255) of a picture. A gray pencil sketch on paper is below 10;
    a coloured picture or a photo is far above."""
    try:
        raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-vf", "scale=96:54,format=rgb24", "-f", "rawvideo", "-"],
                                      timeout=60)
        n = len(raw) // 3
        if n < 200:
            return 0.0
        tot = 0
        for k in range(n):
            r, g, b = raw[3 * k], raw[3 * k + 1], raw[3 * k + 2]
            tot += max(r, g, b) - min(r, g, b)
        return tot / n
    except Exception:  # noqa: BLE001
        return 0.0


def photo_like(path):
    """Free check in code: the style of the channel is a pencil sketch on WHITE paper. A picture that is mostly dark with almost no
    white paper (a photo-like or cinematic picture) is not that style. Measured on the pictures of a real video: the pencil
    pictures have 26 % white pixels and a mean brightness of 106; the photo-like ones 1-2 % white and a mean of 23-43."""
    try:
        raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-vf", "scale=54:96,format=gray", "-f", "rawvideo", "-"],
                                      timeout=60)
        if len(raw) < 500:
            return False
        if _chroma(path) > 22:                           # a pencil sketch is gray: a coloured picture is another style
            return True
        mean = sum(raw) / len(raw)
        white = sum(1 for b in raw if b > 200) / len(raw)
        if mean < 75 and white < 0.08:                  # a dark, cinematic picture
            return True
        paper = sum(1 for b in raw if b > 228) / len(raw)
        mid = sum(1 for b in raw if 60 <= b <= 200) / len(raw)
        return paper < 0.06 and mid > 0.72              # a bright photo-like picture: smooth gray tones everywhere, no bare white paper at all
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- style fingerprint, place references, picture report
PLACE_REF_OF = {}                 # scene number -> reference picture of its place
PLACE_CALLS = {"n": 0}            # Cloudflare pictures drawn for place references (taken from the redraw budget)
PLACE_NOTE = ("The last reference picture shows this place: draw the same place with the same buildings, objects and light, "
              "with the people and the event of this sentence in it.")
PLACE_MAX = int(os.environ.get("AZIM_PLACE_REFS") or 3)
_PLACE_STOP = set("the a an of in on at and with by to from inside outside near during night day morning evening afternoon dawn dusk light warm "
                  "soft cold dark bright early late old small large big long same under over main place story time summer winter spring autumn "
                  "that this there their his her its while where when into onto across through toward towards other some very shot wide".split())


def place_groups(scenes):
    """Free: the story paragraphs whose place (setting_en) is the same place are grouped by their words; only the places that come back
    in 3 or more paragraphs get one reference picture (at most PLACE_MAX places per video)."""
    items = []
    for i, sc in enumerate(scenes):
        if sc.get("part") != "story" or sc.get("kind") == "author":
            continue
        w = {x for x in re.findall(r"[a-z]{4,}", str(sc.get("setting_en") or "").lower()) if x not in _PLACE_STOP}
        if len(w) >= 2:
            items.append((i, w))
    clusters = []
    for i, w in items:
        best = None
        for c in clusters:
            if len(w & c["w"]) / len(w | c["w"]) >= 0.34:
                best = c
                break
        if best is None:
            clusters.append({"w": set(w), "idx": [i]})
        else:
            best["idx"].append(i)
            best["w"] |= w
    clusters = [c for c in clusters if len(c["idx"]) >= 3]
    clusters.sort(key=lambda c: -len(c["idx"]))
    return clusters[:PLACE_MAX]


def make_place_refs(scenes, era, seed):
    """One small empty-place picture for each place that comes back 3 or more times; every picture of that place gets it as the last
    reference, so the place keeps the same look. At most PLACE_MAX Cloudflare pictures; a coloured one is dropped (no second try)."""
    PLACE_REF_OF.clear()
    PLACE_CALLS["n"] = 0
    if PLACE_MAX <= 0:
        return
    art = ", ".join(FIXED_STYLE.split(", ")[:4])
    for g, c in enumerate(place_groups(scenes)):
        name = f"placeref_{g}.jpg"
        small = WORK / name
        try:
            if (SAVE_DIR / name).exists():
                shutil.copy(SAVE_DIR / name, small)
            else:
                setting = str(scenes[c["idx"][0]].get("setting_en") or "")
                prompt = (f"{art}. A hand-drawn wide view of this place with NO people and no animals: {_trim_words(setting, 40)}. "
                          f"World and time: {_trim_words(era, 25)}. Many small characteristic objects and textures drawn in pencil lines, "
                          f"horizontal 16:9 composition, {CLEAN_SHORT}")
                raw = WORK / f"placeraw_{g}.jpg"
                PLACE_CALLS["n"] += 1
                if cf_image(CF_MODEL, prompt, raw, seed + 500 + g, None, size=(448, 768)) != "ok":
                    continue
                if photo_like(raw):
                    print(f"Place reference {g + 1} is not a pencil sketch: dropped.", flush=True)
                    continue
                sh(["ffmpeg", "-y", "-loglevel", "error", "-i", raw.name, "-vf", f"scale=-2:{REF_SIDE},hue=s=0", small.name], cwd=WORK)
                keep_saved(small, name)
            for i in c["idx"]:
                PLACE_REF_OF[i] = small
            print(f"Place reference {g + 1}: {len(c['idx'])} paragraphs share this place.", flush=True)
        except ImageServiceUnavailable:
            break
        except Exception as e:  # noqa: BLE001
            print(f"Place reference {g + 1} not made ({e}).", flush=True)


def _gray_stats(path):
    """(share of white paper, mean brightness) of a picture: the fingerprint of its drawing style."""
    try:
        raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-vf", "scale=54:96,format=gray", "-f", "rawvideo", "-"], timeout=60)
        if len(raw) < 200:
            return None
        return (sum(1 for b in raw if b > 200) / len(raw), sum(raw) / len(raw))
    except Exception:  # noqa: BLE001
        return None


def pencil_filter(path):
    """Every finished picture is made gray (the story style is gray pencil only): even a picture that slipped through with a colour cast
    ends up in the same palette as the others. Free, no quota."""
    try:
        tmp = Path(str(path) + ".gray.jpg")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(path), "-vf", "hue=s=0", "-q:v", "2", str(tmp)], check=True, timeout=120)
        if tmp.exists() and tmp.stat().st_size > 2000:
            tmp.replace(path)
    except Exception as e:  # noqa: BLE001
        print(f"Pencil filter skipped ({e}).", flush=True)


def write_picture_report(jobs, notes, redrawn, final_scores):
    """A short table for each video (GitHub run Summary + file azim_picture_report.md): what was flagged, drawn again, and the last score."""
    try:
        rows = ["", "### گزارش تصاویر", "", f"- تعداد تصویر: {len(jobs)} | بازکشی‌شده: {redrawn} | تصویر مکان: {PLACE_CALLS['n']}", "",
                "| # | نمره | یادداشت |", "|---|---|---|"]
        for k in range(len(jobs)):
            rows.append(f"| {k + 1} | {final_scores.get(k, '-')} | {'; '.join(notes.get(k, [])) or '-'} |")
        text = "\n".join(rows) + "\n"
        (WORK / "azim_picture_report.md").write_text(text, encoding="utf-8")
        path = os.environ.get("GITHUB_STEP_SUMMARY")
        if path:
            with open(path, "a", encoding="utf-8") as f:
                f.write(text)
    except Exception:  # noqa: BLE001
        pass


POLISH_RESERVE = float(os.environ.get("AZIM_POLISH_RESERVE") or 600)   # free neurons kept for the safe pictures and a re-run
POLISH_TRIES = int(os.environ.get("AZIM_POLISH_TRIES") or 3)          # extra versions of one weak picture
POLISH_TARGET = 9                                                      # a picture with this score is good enough


def polish_pictures(jobs, best):
    """MAXIMUM use of the free quotas (user, Dec 25, 2026): while free Cloudflare neurons and Gemini checks are left today, the weakest
    pictures of the video get one more version each (4 per check call); the new one is kept only when it scores higher."""
    tries, done = {}, 0
    try:
        while not os.environ.get("AZIM_IGNORE_CF_STATE") and cf_ledger_remaining() > POLISH_RESERVE:
            cand = sorted((v[0], k) for k, v in best.items()
                          if v[0] < POLISH_TARGET and tries.get(k, 0) < POLISH_TRIES and not jobs[k].get("card") and jobs[k].get("build"))[:4]
            if not cand:
                break
            drawn, old = [], {}
            for _s, k in cand:
                if cf_ledger_remaining() <= POLISH_RESERVE:
                    break
                tries[k] = tries.get(k, 0) + 1
                j = jobs[k]
                old[k] = j["img"].read_bytes()
                try:
                    make_image(j["build"], j["img"], j["seed"] + 5000 * tries[k], 0)
                    drawn.append(k)
                except ImageServiceUnavailable:
                    j["img"].write_bytes(old[k])
                    raise
                except Exception as e:  # noqa: BLE001
                    j["img"].write_bytes(old[k])
                    print(f"Extra version of picture {k + 1} failed ({e}).", flush=True)
            if not drawn:
                continue
            checked = set()
            try:
                for grp, models in _judge_groups(drawn, jobs):
                    for k, r in zip(grp, check_images([jobs[x] for x in grp], models) or []):
                        if r is None:
                            continue
                        checked.add(k)
                        score = min(r[0], 3) if photo_like(jobs[k]["img"]) else r[0]
                        if score > best[k][0]:
                            best[k] = (score, jobs[k]["img"].read_bytes(), r[2] if len(r) > 2 else None)
                            done += 1
            finally:
                for k in drawn:                        # the file always holds the best version
                    jobs[k]["img"].write_bytes(best[k][1])
            if not checked:
                break
    except (ImageServiceUnavailable, GeminiQuotaExhausted, GeminiBlocked) as e:
        print(f"Extra picture versions stopped ({str(e)[:100]}).", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"Extra picture versions skipped ({e}).", flush=True)
    print(f"Spare quota: {sum(tries.values())} extra picture version(s) drawn, {done} picture(s) improved.", flush=True)


def check_and_fix_images(jobs):
    """Every picture is checked (4 per Gemini call). A picture with a low score is drawn again with the missing
    thing at the START of the prompt, up to 2 times; the best picture of all tries is kept. If the check or the
    redraw is not available, the pictures that already exist are kept: the video never fails because of this step."""
    best = {}                                              # picture number -> (score, bytes)
    err_counts = {}                                        # mistakes found in this video (for the error memory)
    redrawn = 0
    notes = {}                                             # picture number -> what was found (for the report)
    todo = list(range(len(jobs)))     # every picture is checked (the writer pictures too); a copied (failed) one as well
    for rnd in range(3):
        results = {}
        for grp, models in _judge_groups(todo, jobs):
            try:
                res = check_images([jobs[k] for k in grp], models)
            except GeminiBlocked as e:
                # one picture in the group was refused by Gemini: check them one by one, keep the refused ones as they are
                print(f"Image check blocked for a group ({e}); checking pictures one by one.", flush=True)
                res = []
                for k in grp:
                    try:
                        one = check_images([jobs[k]], models)
                        res.append(one[0] if one else None)
                    except GeminiBlocked:
                        print(f"Image check: picture {k + 1} refused by Gemini, kept as it is.", flush=True)
                        res.append(None)
                    except GeminiQuotaExhausted:
                        res.append(None)
            except GeminiQuotaExhausted as e:
                print(f"Image check stopped ({e}): the pictures are kept as they are.", flush=True)
                res = None
            if res is None:
                continue
            for k, r in zip(grp, res):
                if r is not None:
                    results[k] = r
        for k in todo:                                      # photo-like pictures: found by code (no Gemini call), drawn again
            if jobs[k].get("card") or not photo_like(jobs[k]["img"]):
                continue
            r0 = results.get(k) or (10, "", None)
            results[k] = (min(r0[0], 3), (PHOTO_FIX + "; " + str(r0[1]))[:230], r0[2] if len(r0) > 2 else None)
            print(f"Picture {k + 1} is a dark, photo-like picture (not a pencil sketch on white paper): drawn again.", flush=True)
            notes.setdefault(k, []).append("عکس‌گونه/رنگی")
        # style fingerprint of THIS video: a picture far from the middle of the other pictures (paper white, brightness) is another style
        fp = {k: _gray_stats(jobs[k]["img"]) for k in range(len(jobs)) if not jobs[k].get("card") and (jobs[k].get("sc") or {}).get("kind") != "author"}
        fp = {k: v for k, v in fp.items() if v}
        if len(fp) >= 6:
            med_w = sorted(v[0] for v in fp.values())[len(fp) // 2]
            med_m = sorted(v[1] for v in fp.values())[len(fp) // 2]
            for k in todo:
                v = fp.get(k)
                if not v or (v[0] < med_w - 0.18 or v[1] < med_m - 35 or v[1] > med_m + 40):
                    if not v:
                        continue
                    r0 = results.get(k) or (10, "", None)
                    if r0[0] <= 2:
                        continue
                    results[k] = (2, (PHOTO_FIX + "; " + str(r0[1]))[:230], r0[2] if len(r0) > 2 else None)
                    notes.setdefault(k, []).append("سبک دور از بقیهٔ تصویرها")
                    print(f"Picture {k + 1} has another drawing style than the other pictures of this video: drawn again.", flush=True)
        if not results:
            break
        for k in sorted(results):                           # near-copies of one of the 2 pictures before: drawn again, different
            jk = jobs[k]
            if k == 0 or jk.get("card") or (jk.get("sc") or {}).get("kind") == "author":
                continue
            for back in (1, 2):
                if k - back < 0 or (jobs[k - back].get("sc") or {}).get("kind") == "author":
                    continue
                sim = _ssim_pair(jk["img"], jobs[k - back]["img"])
                if sim is not None and sim > DUP_SSIM:
                    r0 = results[k]
                    results[k] = (min(r0[0], 3), ("a COMPLETELY different picture: another camera angle, another framing, another arrangement, "
                                                 "other objects; nothing copied from the previous pictures; " + str(r0[1]))[:230],
                                  r0[2] if len(r0) > 2 else None)
                    print(f"Picture {k + 1} is almost the same as picture {k + 1 - back} (similarity {sim:.2f}): drawn again.", flush=True)
                    break
        low = []
        for k, r in sorted(results.items()):
            score, missing = r[0], r[1]
            box = r[2] if len(r) > 2 else None
            data = jobs[k]["img"].read_bytes()
            if k not in best or score > best[k][0]:
                best[k] = (score, data, box)
            if score < MIN_SCORE:
                print(f"Image check: picture {k + 1} score {score}/10 - {missing}", flush=True)
                low.append((k, missing))
                if rnd == 0:
                    for key_ in classify_errors(missing):
                        err_counts[key_] = err_counts.get(key_, 0) + 1
        print(f"Image check round {rnd + 1}: {len(results)} checked, {len(low)} to draw again.", flush=True)
        if rnd >= REDRAW_ROUNDS or not low:
            break
        if not os.environ.get("AZIM_IGNORE_CF_STATE") and cf_ledger_remaining() < REDRAW_MIN_LEFT:
            print(f"Redraw skipped: only {cf_ledger_remaining():.0f} free Cloudflare neurons are left today (ledger); "
                  "they are kept to finish the video. The best pictures so far are used.", flush=True)
            break
        todo = []
        # free quota is precious: the total number of redraws of one video is limited and the WORST pictures go first
        low.sort(key=lambda kv: best[kv[0]][0] if kv[0] in best else 0)
        budget = max(2, int(len(jobs) * redraw_frac()) - PLACE_CALLS["n"]) - redrawn     # the place references come out of this budget
        low = low[:max(budget, 0)]
        if not low:
            print("Redraw budget of this video is used: the best pictures so far are kept.", flush=True)
            break
        redrawn += len(low)
        try:
            for k, missing in low:
                j = jobs[k]
                try:
                    REDRAW["round"] = rnd + 1
                    make_image(j["build"], j["img"], j["seed"] + 1000 * (rnd + 1), 0, fix=missing)
                    j["reused"] = False
                    todo.append(k)
                except ImageServiceUnavailable:
                    raise
                except Exception as e:  # noqa: BLE001
                    print(f"Redraw of picture {k + 1} failed ({e}): the others continue.", flush=True)
        except ImageServiceUnavailable as e:
            print(f"Redraw stopped ({e}): the best pictures so far are kept.", flush=True)
            break
        finally:
            REDRAW["round"] = 0
    polish_pictures(jobs, best)                            # the free quota that is left today goes into the weakest pictures
    for k, (score, data, box) in best.items():             # keep the best picture of all tries
        jobs[k]["img"].write_bytes(data)
        jobs[k]["painting_box"] = box
    try:
        safe_replace(jobs, best, notes)                    # still bad after the redraw: a safe picture of the place, without people
    except ImageServiceUnavailable as e:
        print(f"Safe pictures stopped ({e}).", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"Safe pictures skipped ({e}).", flush=True)
    for ns_ in notes.values():
        if any(("عکس" in n_ or "سبک" in n_) for n_ in ns_):
            err_counts["style"] = err_counts.get("style", 0) + 1
    error_memory_add(err_counts)                           # the error memory of the channel (read at the start of every run)
    for k, j_ in enumerate(jobs):                          # one palette for the whole video: gray pencil (the writer's painting keeps its red signature)
        if not j_.get("card") and (j_.get("sc") or {}).get("kind") != "author":
            pencil_filter(j_["img"])
    write_picture_report(jobs, notes, redrawn, {k: v[0] for k, v in best.items()})
    if best:
        low_left = sum(1 for sc_, _, _ in best.values() if sc_ < MIN_SCORE)
        print(f"Image check done: {len(best)} pictures, {low_left} still below {MIN_SCORE}/10.", flush=True)


# ---------------------------------------------------------------- video
def srt_time(t):
    h = int(t // 3600)
    m = int(t % 3600 // 60)
    s = int(t % 60)
    ms = int((t - int(t)) * 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


SUB_PHRASE_WORDS = int(os.environ.get("AZIM_SUB_WORDS") or 8)    # words per subtitle line (0 = whole sentences)


def chunk_phrases(sent, maxw=None):
    """Like the reference video: a short one-line phrase at a time (inside the dark box), cut at commas first and then
    into equal parts. An English name made of several words is never cut in the middle."""
    maxw = SUB_PHRASE_WORDS if maxw is None else maxw
    if maxw <= 0:
        return [sent]
    out = []
    for part in [p for p in re.split(r"(?<=[\u060c\u061b:,;])\s+", sent) if p.strip()]:
        toks = []
        for w in part.split():
            if toks and re.match(r"[A-Za-z]", w) and re.match(r"[A-Za-z]", toks[-1].split()[-1]):
                toks[-1] += " " + w
            else:
                toks.append(w)
        if len(toks) <= maxw:
            out.append(" ".join(toks))
            continue
        n = -(-len(toks) // maxw)
        size = -(-len(toks) // n)
        out += [" ".join(toks[k:k + size]) for k in range(0, len(toks), size)]
    final = []
    for c in out:                                  # a line must fit the screen: cut long ones in two
        w = c.split()
        if len(c) > 50 and len(w) > 1:
            h = len(w) // 2
            final += [" ".join(w[:h]), " ".join(w[h:])]
        else:
            final.append(c)
    return final or [sent]


_NUM_UNITS = "یک|دو|سه|چهار|پنج|شش|هفت|هشت|نه"
_NUM_TEENS = "ده|یازده|دوازده|سیزده|چهارده|پانزده|شانزده|هفده|هجده|نوزده"
_NUM_TENS = "بیست|سی|چهل|پنجاه|شصت|هفتاد|هشتاد|نود"
_NUM_HUNDREDS = "صد|دویست|سیصد|چهارصد|پانصد|ششصد|هفتصد|هشتصد|نهصد"
_NUM_BIG = "هزار|میلیون|میلیارد"
_NUM_ALL = f"{_NUM_BIG}|{_NUM_HUNDREDS}|{_NUM_TENS}|{_NUM_TEENS}|{_NUM_UNITS}"
_GLUED_NUM = re.compile(
    rf"(?<![\u0600-\u06FF])({_NUM_TENS}|{_NUM_HUNDREDS}|{_NUM_BIG})\u200c?و\u200c?"
    rf"({_NUM_UNITS}|{_NUM_TEENS}|{_NUM_TENS}|{_NUM_HUNDREDS})"
    rf"(?:(?![\u0600-\u06FF])|(?=\u200c?و\u200c?(?:{_NUM_ALL})(?:[^\u0600-\u06FF]|$|\u200c?و)))")


_YEAR_WORDS = {"شانزده": "هزار و ششصد", "پانزده": "هزار و پانصد", "هفده": "هزار و هفتصد", "هجده": "هزار و هشتصد",
               "نوزده": "هزار و نهصد"}
_YEAR_RE = re.compile(r"(?<![\u0600-\u06FF])(?:هزار و )?(شانزده|پانزده|هفده|هجده|نوزده)[\u200c ]?صد(?![\u0600-\u06FF])")


def _fix_year_words(text):
    """«هفده صد و هشتاد» is not Persian for 1780: it is «هزار و هفتصد و هشتاد» (also for the voice and the subtitles)."""
    return _YEAR_RE.sub(lambda m: _YEAR_WORDS[m.group(1)], str(text or ""))


_YEAR_UNIT = r"(?:یک|دو|سه|چهار|پنج|شش|هفت|هشت|نه)"
_YEAR_00_RUN = re.compile(r"(سال(?:\u200c?های)?(?:\s+بین)?\s+)((?:(?:هزار و )?(?:شانزده|پانزده|هفده|هجده|نوزده) و " + _YEAR_UNIT
                          + r"(?![\u0600-\u06FF])(?:\s+(?:و|تا)\s+)?)+)")
_YEAR_00_ONE = re.compile(r"(?:هزار و )?(شانزده|پانزده|هفده|هجده|نوزده) و (" + _YEAR_UNIT + r")(?![\u0600-\u06FF])")


def _fix_year_zero(text):
    """«سال‌های شانزده و پنج و شانزده و شش» is 1605 and 1606 with the zero lost: «هزار و ششصد و پنج و …» (only after «سال»)."""
    return _YEAR_00_RUN.sub(lambda m: m.group(1) + _YEAR_00_ONE.sub(lambda n: _YEAR_WORDS[n.group(1)] + " و " + n.group(2), m.group(2)),
                            str(text or ""))


# old or bookish expressions that a listener does not understand -> everyday Persian
_PLAIN_FA = (
    (re.compile(r"در کند ?و ?(?:بند|زنجیر) (انداختند|انداخت|کردند|کرد)(?![\u0600-\u06FF])"),
     lambda m: "با بستن پاهایش به تخته‌ای چوبی زندانی " + ("کردند" if m.group(1).endswith("ند") else "کرد")),
    (re.compile(r"(?<![\u0600-\u06FF])کند ?و ?بند(?![\u0600-\u06FF])"), lambda m: "تختهٔ چوبیِ بستن پا"),
)


def _plain_words(text):
    for rx, fn in _PLAIN_FA:
        text = rx.sub(fn, text)
    return text


def fix_numbers(text):
    text = _plain_words(_fix_year_words(_fix_year_zero(text)))
    return _fix_numbers_core(text)


def _fix_numbers_core(text):
    """A number written as ONE glued word («هفتادوهفت», «بیست‌وپنج», «صدوبیست») is read wrongly by the voice («هفتید و هفت»):
    every part of a number becomes its own word with a separate «و»."""
    t = str(text or "")
    for _ in range(6):
        t2 = _GLUED_NUM.sub(r"\1 و \2", t)
        if t2 == t:
            break
        t = t2
    return t


def split_sentences(text):
    parts = [p.strip() for p in re.split(r"(?<=[.!?؟…])\s+", text.strip()) if p.strip()]
    return parts or [text.strip()]


_sub_font_path = None
_sub_bold = False


def find_sub_font_file():
    """The bold Persian subtitle font file: already in azim_work/azim_fonts, or installed, or downloaded (free).
    Returns a path or None (then the old tested DejaVu Sans is used)."""
    global _sub_font_path
    if _sub_font_path is not None:
        return _sub_font_path or None
    d = WORK / "azim_fonts"
    d.mkdir(parents=True, exist_ok=True)
    target = d / "Vazirmatn-Bold.ttf"
    if not (target.is_file() and target.stat().st_size > 50000):
        try:
            out = subprocess.check_output(["fc-list", "Vazirmatn:bold", "file"], text=True)
            for x in out.splitlines():
                x = x.strip().rstrip(":")
                if x.lower().endswith(".ttf") and Path(x).is_file():
                    shutil.copy(x, target)
                    break
        except Exception:  # noqa: BLE001
            pass
    if not (target.is_file() and target.stat().st_size > 50000):
        import urllib.request
        for url in SUB_FONT_URLS:
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "azim-bot"}),
                                            timeout=60) as r:
                    data = r.read()
                if len(data) > 50000 and data[:4] in (b"\x00\x01\x00\x00", b"true", b"OTTO"):
                    target.write_bytes(data)
                    print("Subtitle font downloaded:", url, flush=True)
                    break
            except Exception as e:  # noqa: BLE001
                print("Subtitle font download failed:", url, short_error(str(e)), flush=True)
    _sub_font_path = str(target) if (target.is_file() and target.stat().st_size > 50000) else ""
    return _sub_font_path or None


_font_cmap = None


def font_chars():
    """Code points of the subtitle font (to find characters that would be drawn as rectangles)."""
    global _font_cmap
    if _font_cmap is None:
        _font_cmap = set()
        try:
            from fontTools.ttLib import TTFont
            path = find_sub_font_file() or subprocess.check_output(["fc-match", "-f", "%{file}", "DejaVu Sans"],
                                                                   text=True).strip()
            _font_cmap = set(TTFont(path, fontNumber=0, lazy=True).getBestCmap().keys())
            print(f"Subtitle font file: {path} ({len(_font_cmap)} characters)", flush=True)
        except Exception as e:  # noqa: BLE001
            print("Subtitle font check unavailable:", e, flush=True)
    return _font_cmap


_dropped_chars = {}


_OK_CHARS = re.compile(r"[\u0621-\u063A\u0641-\u064A\u067E\u0686\u0698\u06A9\u06AF\u06CC\u06C0"
                       r"A-Za-z0-9\u06F0-\u06F9\s.,;:!?\u2026\u00AB\u00BB\u060C\u061B\u061F\"'()\-]")


def clean_subtitle(text):
    """Only Persian letters, names, digits and ordinary punctuation survive: every mark or invisible character that
    could be drawn as a rectangle is removed (the removed code points are listed in the voice report)."""
    cm = font_chars()
    out = []
    t = unicodedata.normalize("NFKC", text).replace("...", "\u2026")
    t = t.replace("ي", "ی").replace("ك", "ک")
    for ch in t:
        cp = ord(ch)
        if ch == "\u200c":                       # half-space: keep only if the font really has it
            if cm and cp in cm:
                out.append(ch)
            else:
                _dropped_chars[cp] = _dropped_chars.get(cp, 0) + 1
            continue
        if not _OK_CHARS.fullmatch(ch):
            _dropped_chars[cp] = _dropped_chars.get(cp, 0) + 1
            continue
        if cm and cp >= 0x250 and cp not in cm and not ch.isspace():
            _dropped_chars[cp] = _dropped_chars.get(cp, 0) + 1
            continue
        out.append(ch)
    return " ".join("".join(out).split())


def fa_typo(t):
    """Persian typing rules: Persian punctuation, no space before it and one space after it, «» quotes."""
    t = t.replace(",", "\u060c").replace(";", "\u061b").replace("?", "\u061f")
    t = re.sub(r'"([^"]+)"', "\u00ab\\1\u00bb", t)
    t = re.sub(r"\s+([\u060c\u061b\u061f!.:\u2026\u00bb)])", r"\1", t)
    t = re.sub(r"([\u060c\u061b\u061f!:])(?=\S)", r"\1 ", t)
    t = re.sub(r"([\u00ab(])\s+", r"\1", t)
    return " ".join(t.split())


JOBS_FOR_THUMB = []         # the finished pictures of the last video (thumbnail)
SCENE_STARTS = []           # start time (s) of every paragraph of the last video (YouTube chapters)


def camera_motion(k, frames):
    """Camera movement of picture number k, four kinds in turn: zoom in, pan to the left, zoom out, pan to the right."""
    mid = "y='ih/2-(ih/zoom/2)'"
    if ZOOM_MAX <= 1.0001:
        return f"z='1':x='iw/2-(iw/zoom/2)':{mid}"
    n = max(frames - 1, 1)
    inc = (ZOOM_MAX - 1) / max(frames, 1)
    centre = "x='iw/2-(iw/zoom/2)'"
    kind = k % 4
    if kind == 0:
        return f"z='min(zoom+{inc:.6f},{ZOOM_MAX:.4f})':{centre}:{mid}"
    if kind == 2:
        return f"z='if(eq(on,1),{ZOOM_MAX:.4f},max(zoom-{inc:.6f},1.0))':{centre}:{mid}"
    travel = f"(on/{n})" if kind == 3 else f"(1-on/{n})"
    return f"z='{ZOOM_MAX:.4f}':x='(iw-iw/zoom)*min(max({travel},0),1)':{mid}"


def image_aspect(path):
    """width / height of a picture (0 when it cannot be read)."""
    try:
        w, h = (int(x) for x in subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of",
             "csv=p=0:s=x", str(path)], text=True).strip().split("x"))
        return w / h if h else 0
    except Exception:  # noqa: BLE001
        return 0


def setup_sub_font():
    """Copies ONE tested font into azim_work/azim_fonts: the lam-alef «لا» ligature (U+FEFB) and all Persian letters
    must exist in it, otherwise another installed font that has them is chosen. Returns the font family name."""
    from fontTools.ttLib import TTFont
    need = [0xFEFB, 0x0644, 0x0627, 0x067E, 0x0686, 0x0698, 0x06A9, 0x06AF, 0x06CC, 0x200C]
    cands = []
    try:
        vz = find_sub_font_file()
        if vz:
            cands.append(vz)
        cands.append(subprocess.check_output(["fc-match", "-f", "%{file}", "DejaVu Sans"], text=True).strip())
        out = subprocess.check_output(["fc-list", ":charset=fefb 644 627 67e 686 698 6a9 6af 6cc", "file"], text=True)
        cands += [x.strip().rstrip(":") for x in out.splitlines() if x.strip()]
    except Exception as e:  # noqa: BLE001
        print("Font search failed:", e, flush=True)
    cands.append("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    pref = ("vazirmatn-bold", "dejavusans.ttf", "notonaskharabic", "notosansarabic")
    cands.sort(key=lambda f: next((k for k, x in enumerate(pref) if x in Path(f).name.lower()), 99))
    for path in cands:
        try:
            if not Path(path).is_file() or Path(path).suffix.lower() not in (".ttf", ".otf"):
                continue
            f = TTFont(path, fontNumber=0, lazy=True)
            cm = f.getBestCmap()
            if not all(c in cm for c in need[:-1]):
                continue
            fam = f["name"].getBestFamilyName()
            d = WORK / "azim_fonts"
            d.mkdir(parents=True, exist_ok=True)
            dst_ = d / Path(path).name
            if not (dst_.exists() and Path(path).resolve() == dst_.resolve()):     # the downloaded Vazirmatn already lives there
                shutil.copy(path, dst_)
            print(f"Subtitle font: {fam} ({path})", flush=True)
            global _sub_bold
            _sub_bold = "bold" in Path(path).name.lower()
            note(f"Subtitle font = {fam} ({path}); ZWNJ in font: {need[-1] in cm}")
            return fam
        except Exception as e:  # noqa: BLE001
            print("Font skipped:", path, e, flush=True)
    return "DejaVu Sans"


SUB_LEAD = float(os.environ.get("AZIM_SUB_LEAD") or 0.18)      # seconds: a subtitle is shown a little before its words


def subtitle_text(text, names=None):
    """Subtitle: no diacritics; English names stay in English (Latin) letters exactly as the voice says them.
    A line that starts with a Latin name gets a right-to-left mark so the Persian line keeps its direction."""
    return fa_typo(clean_subtitle(DIAC.sub("", text)))


_LATIN_RUN = re.compile(r"[A-Za-z](?:[A-Za-z0-9'\u2019\-]|\.(?=[A-Za-z]))*(?:\.? (?=[A-Za-z])[A-Za-z](?:[A-Za-z0-9'\u2019\-]|\.(?=[A-Za-z]))*)*")


def bidi_wrap(line):
    """A line with English names: the whole line is a right-to-left paragraph (RLI...PDI) and every English name is
    an isolated left-to-right run (LRI...PDI), so the order of the Persian sentence is never scrambled."""
    # EVERY line is a right-to-left paragraph: without this a purely Persian line showed its «.» or «:» on the wrong (right) end
    return "\u2067" + _LATIN_RUN.sub(lambda m: "\u2066" + m.group(0) + "\u2069", line) + "\u2069"


def ensure_names(data, book):
    """Persian spelling for EVERY English name in the narration (one cheap Gemini call only for the missing ones)."""
    names = dict(data.get("names") or {})
    found = set()
    for sc in data["scenes"]:
        for is_name, piece in split_names(sc["narration_fa"]):
            if is_name:
                found.add(piece.strip())
    missing = sorted(n for n in found if n and n not in names)
    if missing:
        prompt = f"""Write each English name below in Persian letters, as an Iranian reader would say it, WITHOUT vowel
marks, for subtitles of a video about the novel "{book['title_en']}". Return JSON {{"names": {{"English": "فارسی"}}}}.
Names: {json.dumps(missing, ensure_ascii=False)}"""
        try:
            got = gemini_json(prompt, minutes=4, models=CHEAP_MODELS).get("names") or {}
            for k, v in got.items():
                if str(k).strip() in missing and str(v).strip():
                    names[str(k).strip()] = str(v).strip()
        except (GeminiBlocked, GeminiQuotaExhausted):
            raise
        except Exception as e:  # noqa: BLE001
            print("Name spelling skipped:", e, flush=True)
    data["names"] = names
    return data


def stabilize_spans(spans, weights, d, max_dev=None):
    """Subtitle error (Dec 19, 2026): the text lagged behind the narrator and then rushed to catch up. Every cut between two phrases may differ from the
    character-proportional place by at most max_dev seconds, whatever pause the silence search chose; the cuts stay in order."""
    n = len(spans)
    if n < 2 or len(weights) != n or d <= 0:
        return spans
    tot = float(sum(weights)) or 1.0
    md = max_dev if max_dev is not None else max(1.0, 0.07 * d)
    cuts, acc, last = [], 0.0, spans[0][0]
    for k in range(n - 1):
        acc += weights[k]
        prop = d * acc / tot
        c = min(max(spans[k][1], prop - md), prop + md)
        c = max(c, last + 0.2)
        cuts.append(c)
        last = c
    edges = [spans[0][0]] + cuts + [max(spans[-1][1], last + 0.2)]
    return list(zip(edges[:-1], edges[1:]))


SENT_ENDS = []        # the time (seconds in the finished video) at which every spoken sentence ends: used to cut the Instagram version


def beat_ends(mp3, d, weights):
    """When each picture of a paragraph ends: measured on the SPEECH (pauses skipped), so a picture never lags behind the narrator."""
    if len(weights) > 1:
        try:
            real = probe_duration(mp3)
            spans = subtitle_spans(silences(mp3), real, weights)
            return [b * d / real for _, b in spans]
        except Exception as e:  # noqa: BLE001
            note(f"  Picture timing by pauses failed ({str(e)[:80]}): characters are used.")
    tot, acc, out = float(sum(weights)) or 1.0, 0.0, []
    for w in weights:
        acc += w
        out.append(d * acc / tot)
    return out


CAPTION_SECONDS = 4.0


def labels_ass(labels, font):
    """The labels of a video as a subtitle file: top right, one size smaller than the subtitle, soft fade."""
    def stamp(sec):
        cs = int(round(sec * 100))
        return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"
    rows = "".join(f"Dialogue: 0,{stamp(a)},{stamp(b)},L,,0,0,0,,{{\\fad(250,250)}}{bidi_wrap(DIAC.sub('', re.sub(r'[{}\\\\]', '', x)))}\n"
                   for a, b, x in labels)
    return ("[Script Info]\nScriptType: v4.00+\nPlayResX: 384\nPlayResY: 288\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
            f"Style: L,{font},{max(SUB_FONT_SIZE - 3, 10)},&H00FFFFFF,&H00FFFFFF,&H8C141414,&H8C141414,0,0,0,0,100,100,0,0,3,2,0,9,10,10,10,1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n" + rows)


DISSOLVE = float(os.environ.get("AZIM_DISSOLVE") or 0.4)         # seconds: the picture before melts into the next one (0 = hard cut)
CARD_SECONDS = float(os.environ.get("AZIM_CARD_SECONDS") or 7)    # the "who is who" card of the characters (0 = none)
CARD_MAX = 6


def cast_card_entries(characters, refs):
    """(Persian name, short relation, English name, portrait) of the main characters that have a Persian name and a portrait."""
    out = []
    for c in characters or []:
        if isinstance(c, dict) and c.get("fa") and c.get("name") in (refs or {}) and Path(refs[c["name"]]).exists():
            out.append((str(c["fa"]), str(c.get("role_fa") or ""), str(c["name"]), Path(refs[c["name"]])))
    return out[:CARD_MAX]


def make_cast_card(entries, out, font):
    """One white card with the portraits side by side (the first character on the right, as Persian is read), each with the Persian
    name, the English name of the subtitles and the relation to the others. The bottom stays free for the subtitle."""
    n = len(entries)
    col = 1840 // n
    pw = min(col - 24, 340)
    ph = int(pw * 1.25)
    top = 190
    inputs, chain, last = [], [], "0:v"
    ass = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\nWrapStyle: 0\n\n[V4+ Styles]\n"
           "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
           "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
           f"Style: T,{font},72,&H00202020,&H00202020,&H00FFFFFF,&H00FFFFFF,1,0,0,0,100,100,0,0,1,0,0,8,20,20,40,1\n"
           f"Style: N,{font},{52 if n <= 4 else 44},&H00101010,&H00101010,&H00FFFFFF,&H00FFFFFF,1,0,0,0,100,100,0,0,1,0,0,8,0,0,0,1\n"
           f"Style: R,{font},{38 if n <= 4 else 32},&H00505050,&H00505050,&H00FFFFFF,&H00FFFFFF,0,0,0,0,100,100,0,0,1,0,0,8,0,0,0,1\n\n"
           "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
           "Dialogue: 0,0:00:00.00,0:00:10.00,T,,0,0,0,,شخصیت‌های داستان\n")
    for k, (fa, role, name, path) in enumerate(entries):
        cx = 1920 - 40 - col * k - col // 2
        x = cx - pw // 2
        inputs += ["-i", str(path)]
        chain.append(f"[{k + 1}:v]scale={pw}:{ph}:flags=lanczos:force_original_aspect_ratio=increase,crop={pw}:{ph},hue=s=0,"
                     f"pad={pw + 8}:{ph + 8}:4:4:color=0x303030[p{k}]")
        chain.append(f"[{last}][p{k}]overlay={x - 4}:{top}[m{k}]")
        last = f"m{k}"
        left, right = cx - col // 2 + 8, 1920 - (cx + col // 2) + 8
        for style, y, text in (("N", top + ph + 28, fa), ("R", top + ph + 100, name), ("R", top + ph + 150, role)):
            text = re.sub(r"[{}\\]", "", text).strip()
            if text:
                ass += f"Dialogue: 1,0:00:00.00,0:00:10.00,{style},,{left},{right},{y},,{text}\n"
    (WORK / "azim_card.ass").write_text(ass, encoding="utf-8")
    chain.append(f"[{last}]subtitles=azim_card.ass:fontsdir=azim_fonts[out]")
    sh(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=0xF6F4EF:s=1920x1080", *inputs,
        "-filter_complex", ";".join(chain), "-map", "[out]", "-frames:v", "1", str(out)], cwd=WORK)


def build_video(scenes, durs, out_path, names=None, cast=None):
    scene_starts = []
    SENT_ENDS.clear()
    clips = []
    srt = []
    labels = []
    n = 0
    t = 0.0
    prev_clip = None
    card_at = None
    for i, (s, d) in enumerate(zip(scenes, durs)):
        scene_starts.append(t)
        if card_at is None and s.get("part") == "story":
            card_at = (t, t + min(CARD_SECONDS, d))
        length = d + PAD
        total_frames = math.ceil(length * FPS)
        beats = s.get("beats") or [s["narration_fa"]]
        bw = [max(len(x), 1) for x in beats]
        used, vparts = 0, []
        ends_ = beat_ends(WORK / f"voice_{i:02d}.mp3", d, bw)
        for j in range(len(beats)):
            frames = max(total_frames - used, 1) if j == len(beats) - 1 else max(round(ends_[j] * FPS) - used, 1)
            bvs_ = s.get("beat_visuals") or []
            label = str((bvs_[j] if j < len(bvs_) else {}).get("caption_fa") or "").strip()
            if label:
                at = t + used / FPS
                labels.append((at, at + min(CAPTION_SECONDS, frames / FPS), label))
            used += frames
            motion = camera_motion(i + j, frames)
            # The picture fills the 16:9 frame; a picture of a very different shape is fitted on a dark blurred copy of itself.
            # A lanczos upscale BEFORE zoompan (no shimmer) + light sharpening.
            bw_, bh_ = W * 3 // 2, H * 3 // 2
            asp = image_aspect(WORK / f"img_{i:02d}_{j}.jpg")
            if asp and abs(asp - W / H) / (W / H) <= 0.30:
                vf = (f"scale={bw_}:{bh_}:flags=lanczos:force_original_aspect_ratio=increase,crop={bw_}:{bh_},"
                      f"unsharp=5:5:0.6:5:5:0.0,zoompan={motion}:d={frames}:s={W}x{H}:fps={FPS},format=yuv420p")
            else:
                vf = (f"split[a][b];[a]scale=640:360:force_original_aspect_ratio=increase,crop=640:360,boxblur=12:4,"
                      f"eq=brightness=-0.45:saturation=0.8,scale={bw_}:{bh_}[bg];"
                      f"[b]scale={bw_}:{bh_}:flags=lanczos:force_original_aspect_ratio=decrease[fg];"
                      f"[bg][fg]overlay=(W-w)/2:(H-h)/2,unsharp=5:5:0.6:5:5:0.0,"
                      f"zoompan={motion}:d={frames}:s={W}x{H}:fps={FPS},format=yuv420p")
            vname = f"vclip_{i:02d}_{j}.mp4"
            picture = ["-i", f"img_{i:02d}_{j}.jpg"]
            encode = ["-frames:v", str(frames), "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", vname]
            fade = min(DISSOLVE, frames / FPS / 3)
            if prev_clip and fade >= 0.1:      # soft change: the last frame of the picture before melts away over the new one
                sh(["ffmpeg", "-y", "-loglevel", "error", "-sseof", "-0.5", "-i", prev_clip, "-update", "1", "-q:v", "2",
                    "azim_prev.jpg"], cwd=WORK)
                sh(["ffmpeg", "-y", "-loglevel", "error", *picture, "-loop", "1", "-framerate", str(FPS), "-t", f"{fade + 0.1:.2f}",
                    "-i", "azim_prev.jpg", "-filter_complex",
                    f"[0:v]{vf}[new];[1:v]format=yuva420p,fade=t=out:st=0:d={fade:.2f}:alpha=1[old];"
                    f"[new][old]overlay=eof_action=pass,format=yuv420p[out]", "-map", "[out]", *encode], cwd=WORK)
            else:
                sh(["ffmpeg", "-y", "-loglevel", "error", *picture, "-vf", vf, *encode], cwd=WORK)
            prev_clip = vname
            vparts.append(vname)
        (WORK / f"vl_{i:02d}.txt").write_text("".join(f"file '{v}'\n" for v in vparts), encoding="utf-8")
        sh(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", f"vl_{i:02d}.txt",
            "-c", "copy", f"vid_{i:02d}.mp4"], cwd=WORK)
        clip = WORK / f"clip_{i:02d}.mp4"
        sh(["ffmpeg", "-y", "-loglevel", "error", "-i", f"vid_{i:02d}.mp4", "-i", f"voice_{i:02d}.mp3",
            "-af", "apad", "-t", f"{length:.2f}", "-c:v", "copy",
            "-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-ac", "1", clip.name], cwd=WORK)
        clips.append(clip.name)

        # subtitles: always the clean text (no diacritics). EVERY phrase gets its own place on the real pauses of the voice
        # (one dynamic-programming cut for the whole paragraph), and is shown SUB_LEAD seconds early: the voice is never ahead.
        full_sents = split_sentences(subtitle_text(s["narration_fa"], names))
        phr_all = []
        for fs in full_sents:
            ph = chunk_phrases(fs)
            for k_, x in enumerate(ph):
                phr_all.append((x, k_ == len(ph) - 1))
        pspans = None
        if len(phr_all) >= 2:
            try:
                vmp3 = WORK / f"voice_{i:02d}.mp3"
                real = probe_duration(vmp3)
                cuts = subtitle_spans(silences(vmp3), real, [max(len(x), 1) for x, _ in phr_all])
                k_ = d / real if real > 0 else 1.0
                pspans = [(a * k_, b * k_) for a, b in cuts]
            except Exception as e:  # noqa: BLE001
                note(f"  Subtitle timing of paragraph {i} by pauses failed ({str(e)[:80]}): characters are used.")
        if not pspans or len(pspans) != len(phr_all):
            wts = [max(len(x), 1) for x, _ in phr_all] or [1]
            tot_w, acc = float(sum(wts)), 0.0
            pspans = []
            for w_ in wts:
                pspans.append((d * acc / tot_w, d * (acc + w_) / tot_w))
                acc += w_
        for idx_, ((x, end_), (sa, sb)) in enumerate(zip(phr_all, pspans)):
            if end_:
                SENT_ENDS.append(t + sb)
            start = max(t + sa - SUB_LEAD, 0.0)
            end = max(t + sb - SUB_LEAD, start + 0.25)
            if idx_ == len(phr_all) - 1:
                end += PAD * 0.5
            n += 1
            srt.append(f"{n}\n{srt_time(start)} --> {srt_time(end)}\n{bidi_wrap(x)}\n")
        t += total_frames / FPS          # the real length of the clip: no drift over 20 clips

    if _dropped_chars:
        note("Subtitle characters removed (would be rectangles): "
             + ", ".join(f"U+{c:04X} x{n}" for c, n in sorted(_dropped_chars.items())))
    SCENE_STARTS[:] = scene_starts
    (WORK / "list.txt").write_text("".join(f"file '{c}'\n" for c in clips), encoding="utf-8")
    (WORK / "subs.srt").write_text("\n".join(srt), encoding="utf-8")
    sh(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
        "-i", "list.txt", "-c", "copy", "joined.mp4"], cwd=WORK)

    font_family = setup_sub_font()
    # like the reference video: white bold text, centered, on a semi-transparent dark box (BorderStyle=3: the box is
    # drawn with OutlineColour; &H80 = about half see-through), no outline/shadow, placed in the lower part of the picture
    style = (f"FontName={font_family},FontSize={SUB_FONT_SIZE},Bold={1 if _sub_bold else 0},"
             "PrimaryColour=&H00FFFFFF,OutlineColour=&H8C141414,BackColour=&H8C141414,"
             "BorderStyle=3,Outline=2,Shadow=0,Alignment=2,MarginV=18,MarginL=12,MarginR=12")
    vf_final = f"subtitles=subs.srt:fontsdir=azim_fonts:force_style='{style}'"
    if WATERMARK:     # channel name in the bottom-left corner of every picture: same font, one size smaller than the subtitle
        wm = re.sub(r"[{}\\]", "", WATERMARK)
        (WORK / "wm.ass").write_text(
            "[Script Info]\nScriptType: v4.00+\nPlayResX: 384\nPlayResY: 288\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
            f"Style: WM,{font_family},{WM_FONT_SIZE},&H00FFFFFF,&H00FFFFFF,&H8C141414,&H8C141414,"
            f"{1 if _sub_bold else 0},0,0,0,100,100,0,0,3,2,0,1,10,10,10,1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            f"Dialogue: 0,0:00:00.00,9:59:59.00,WM,,0,0,0,,{wm}\n", encoding="utf-8")
        vf_final += ",subtitles=wm.ass:fontsdir=azim_fonts"
    if cast and CARD_SECONDS > 0 and card_at and len(cast) >= 2:
        try:
            make_cast_card(cast, "azim_card.png", font_family)
            a_, b_ = card_at
            vf_final = (f"movie=azim_card.png,format=yuv420p[card];[in][card]overlay=enable='between(t,{a_:.2f},{b_:.2f})',"
                        + vf_final)
            labels = [x for x in labels if x[1] <= a_ or x[0] >= b_]
            print(f"Character card: {len(cast)} characters.", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"Character card skipped ({str(e)[:100]}).", flush=True)
    if labels:
        (WORK / "labels.ass").write_text(labels_ass(labels, font_family), encoding="utf-8")
        vf_final += ",subtitles=labels.ass:fontsdir=azim_fonts"
    # the YouTube master: full HD, high quality (saved as a GitHub artifact; Telegram gets a smaller copy)
    sh(["ffmpeg", "-y", "-loglevel", "error", "-i", "joined.mp4",
        "-vf", vf_final,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-maxrate", "2500k", "-bufsize", "5000k", "-c:a", "copy",
        "-movflags", "+faststart", out_path.name], cwd=WORK)
    return t


def telegram_copy(master, seconds):
    """A 960x540 copy of the video that fits under Telegram's 50 MB limit (the bitrate follows from the length)."""
    out = WORK / "azim_telegram.mp4"
    total_k = int(46 * 8192 / max(seconds, 1))                       # kbit/s of the whole file
    for share in (1.0, 0.8, 0.6):
        v = max(int(min(total_k - 80, 900) * share), 150)
        sh(["ffmpeg", "-y", "-loglevel", "error", "-i", Path(master).name, "-vf", "scale=960:540",
            "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{v}k", "-maxrate", f"{v}k", "-bufsize", f"{v * 2}k",
            "-c:a", "copy", "-movflags", "+faststart", out.name], cwd=WORK)
        if out.stat().st_size < 48 * 1024 * 1024:
            return out
    raise RuntimeError(f"Video is still {out.stat().st_size / 1e6:.1f} MB: too big for Telegram")


# ---------------------------------------------------------------- telegram
IRAN_TZ = timezone(timedelta(hours=3, minutes=30))        # Iran has no daylight saving time any more
PUBLISH_HOURS = (os.environ.get("AZIM_PUBLISH_HOURS") or "off").strip()     # Iran hours; "off" = post at once
PUBLISH_MAX_WAIT = int(os.environ.get("AZIM_PUBLISH_MAX_WAIT") or 75) * 60   # never wait longer than this


POST_MIN_GAP_H = float(os.environ.get("AZIM_MIN_GAP_H") or 4)      # two videos are at least this many hours apart
POSTS_PER_DAY = int(os.environ.get("AZIM_POSTS_PER_DAY") or 1)     # at most this many videos per Iran calendar day
# 3 videos a week: Saturday, Monday, Wednesday (Python weekday: Monday = 0). Manual runs are never blocked.
PUBLISH_DAYS = (5, 0, 2)                 # = FINAL_DAYS: Saturday, Monday, Wednesday (kept for the self-test)


# Every video uses the free quotas of SEVERAL days (user's plan, Dec 18, 2026): Monday's video = Sunday (prep) + Monday (final),
# Wednesday's = Tuesday + Wednesday, Saturday's = Thursday + Friday + Saturday. A "prep" run writes the script (strong Gemini models) and
# draws the pictures (Cloudflare) and stops; the "final" run finishes the pictures, checks them, makes the voice, renders and publishes.
FINAL_DAYS = (0, 2, 5)          # Python weekday: Monday, Wednesday, Saturday


def stage_for(now=None, manual=False):
    """"final" on video days and for every manual run (a manual run makes the whole video at once, as before), else "prep"."""
    forced = (os.environ.get("AZIM_STAGE") or "").strip().lower()
    if forced in ("prep", "final"):
        return forced
    if manual:
        return "final"
    now = now or datetime.now(IRAN_TZ)
    return "final" if now.weekday() in FINAL_DAYS else "prep"


def too_many_posts(posted, now=None):
    """Backup schedules may start a run although the video of this slot is already posted. Returns a reason (text) when a new video
    must NOT be made now, else None. Only entries with posted_at (Iran time) count; older entries are ignored."""
    now = now or datetime.now(IRAN_TZ)
    times = []
    for p in posted:
        try:
            if p.get("posted_at"):
                times.append(datetime.fromisoformat(p["posted_at"]).astimezone(IRAN_TZ))
        except Exception:  # noqa: BLE001
            continue
    if stage_for(now) != "final":
        return None                                  # a preparation day: it posts nothing, so nothing can be "too many"
    if sum(1 for t in times if t.date() == now.date()) >= POSTS_PER_DAY:
        return f"{POSTS_PER_DAY} videos were already posted today (Iran date {now.date()})"
    for t in times:
        if 0 <= (now - t).total_seconds() < POST_MIN_GAP_H * 3600:
            return f"the last video was posted at {t:%H:%M}, less than {POST_MIN_GAP_H:g} hours ago"
    return None


def wait_for_publish_time():
    """The finished video waits until the next publishing hour (Iran time, default 08:00 and 15:00) if that hour
    is at most PUBLISH_MAX_WAIT seconds away. A video that is already late, or a manual run far from a publishing
    hour, is posted at once. The wait never goes beyond the job's time budget."""
    if PUBLISH_HOURS.lower() in ("off", "0", "no"):
        return
    try:
        hours = sorted({int(x) for x in PUBLISH_HOURS.split(",") if x.strip()})
    except ValueError:
        print(f"AZIM_PUBLISH_HOURS={PUBLISH_HOURS!r} is not understood: posting at once.", flush=True)
        return
    now = datetime.now(IRAN_TZ)
    slots = [datetime(d.year, d.month, d.day, h, 0, tzinfo=IRAN_TZ)
             for d in (now.date(), now.date() + timedelta(days=1)) for h in hours]
    nxt = [t for t in slots if t > now]
    if not nxt:
        return
    wait = (min(nxt) - now).total_seconds()
    left = JOB_BUDGET - (time.time() - START_TIME) - 600
    if wait > PUBLISH_MAX_WAIT or wait > left:
        print(f"Iran time is {now:%H:%M}: the next publishing hour is {min(nxt):%H:%M} ({wait / 60:.0f} min away): "
              f"posting now.", flush=True)
        return
    print(f"Video is ready at {now:%H:%M} Iran time: waiting {wait / 60:.0f} min and posting at "
          f"{min(nxt):%H:%M}.", flush=True)
    end = time.time() + wait
    while time.time() < end:
        time.sleep(min(60, max(end - time.time(), 0)))


def _hms(t):
    return f"{int(t // 60)}:{int(t % 60):02d}"


def youtube_titles(tfa, afa, title_q, hook, minutes, kind="رمان"):
    """Three titles, never cut in the middle (YouTube allows 100 characters). The first one (the default) is the name of the book
    plus a SHORT curiosity question; without a short question it is the plain title."""
    plain = f"خلاصه و تحلیل {kind} «{tfa}» | {afa}"
    about = f"{kind} «{tfa}» درباره چیست؟ | داستان کامل و تحلیل"
    full = f"داستان کامل «{tfa}» در {minutes} دقیقه | {afa}"
    asked = next((t for q in [title_q] + split_sentences(str(hook or ""))[::-1]
                  if q and str(q).strip().endswith(("؟", "?"))
                  for t in [f"{kind} «{tfa}» | {str(q).strip()}"] if len(t) <= 100), "")
    return [t[:100] for t in ([asked, plain, about] if asked else [plain, about, full])]


def make_thumbnail(img, out, main_text, small_text, font):
    """A 1280x720 YouTube thumbnail (rules of the YouTube guides): ONE clear picture, a dark band at the bottom for contrast, 1 to 4 big bold words
    (the Persian title of the book) and one small line above. Readable at 160 px wide."""
    def esc(t):
        return re.sub(r"[{}\\]", "", str(t or "")).replace("\n", " ").strip()
    words = esc(main_text).split()
    big = " ".join(words[:4])
    ass = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1280\nPlayResY: 720\nWrapStyle: 2\n\n[V4+ Styles]\n"
           "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
           "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
           f"Style: Big,{font},118,&H0000F0FF,&H0000F0FF,&H00000000,&H00000000,1,0,0,0,100,100,0,0,1,8,0,2,40,40,58,1\n"
           f"Style: Small,{font},54,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,1,0,0,0,100,100,0,0,1,5,0,2,40,40,205,1\n\n"
           "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
           f"Dialogue: 0,0:00:00.00,0:00:10.00,Big,,0,0,0,,{big}\n"
           f"Dialogue: 1,0:00:00.00,0:00:10.00,Small,,0,0,0,,{esc(small_text)}\n")
    (WORK / "azim_thumb.ass").write_text(ass, encoding="utf-8")
    tmp = "azim_thumb_src.jpg"
    shutil.copy(img, WORK / tmp)
    sh(["ffmpeg", "-y", "-loglevel", "error", "-i", tmp, "-vf",
        "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,eq=contrast=1.08:saturation=1.1,"
        "drawbox=x=0:y=ih*0.52:w=iw:h=ih*0.48:color=black@0.6:t=fill,subtitles=azim_thumb.ass:fontsdir=azim_fonts",
        "-frames:v", "1", "-q:v", "2", str(out)], cwd=WORK)


def _srt_seconds(t):
    h, m, rest = t.strip().split(":")
    sec, ms = rest.replace(".", ",").split(",")
    return int(h) * 3600 + int(m) * 60 + int(sec) + int(ms) / 1000


def short_moments(scenes, starts, total):
    """Start times of the 2nd and 3rd Short: two important moments of the story, one from its first half and one from the second,
    never from its last quarter (no spoiler of the ending). A paragraph marked as a key event wins; otherwise the middle one."""
    story = [(sc, st) for sc, st in zip(scenes, starts) if sc.get("part") in (None, "", "story") and 55 <= st <= total - 45]
    n = len(story)
    picks = []
    for lo, hi in ((0.15, 0.45), (0.50, 0.75)):
        window = story[int(n * lo):max(int(n * hi), int(n * lo) + 1)]
        if not window:
            continue
        key = [w for w in window if any(v.get("heart_event") for v in (w[0].get("beat_visuals") or []) if isinstance(v, dict))]
        best = (key or window)[len(key or window) // 2]
        if all(abs(best[1] - st) >= 60 for _, st in picks):
            picks.append(best)
    return picks


def make_short(out_path, total, start=0.0):
    """A vertical YouTube Short (1080x1920, about 40-55 s) made from the START of the finished video (the curiosity question, the title and the first scene;
    no spoiler): the 16:9 picture in the middle of a blurred copy of itself, big subtitles under it, a closing line that points to the full video.
    It costs no Gemini call and no Cloudflare neuron. The link 'Related video' is added by hand in YouTube Studio."""
    ends = [t - start for t in SCENE_STARTS if 38 <= t - start <= 58]
    cut = ends[0] if ends else min(48.0, max(total - start - 1, 10.0))
    srt = (WORK / "subs.srt").read_text(encoding="utf-8").replace("\r", "").strip().split("\n\n")
    keep, n = [], 0
    for blk in srt:
        lines = blk.split("\n")
        if len(lines) < 3 or "-->" not in lines[1]:
            continue
        a_, b_ = (_srt_seconds(x) - start for x in lines[1].split("-->"))
        if a_ >= -0.3 and b_ <= cut - 4:
            n += 1
            keep.append(f"{n}\n{srt_time(max(a_, 0.0))} --> {srt_time(b_)}\n" + "\n".join(lines[2:]))
    n += 1
    keep.append(f"{n}\n{srt_time(cut - 4)} --> {srt_time(cut)}\nادامهٔ داستان در ویدیوی کامل کانال")
    (WORK / "short.srt").write_text("\n\n".join(keep) + "\n", encoding="utf-8")
    font = setup_sub_font()
    style = (f"FontName={font},FontSize=16,Bold={1 if _sub_bold else 0},PrimaryColour=&H00FFFFFF,OutlineColour=&H8C141414,BackColour=&H8C141414,"
             "BorderStyle=3,Outline=2,Shadow=0,Alignment=2,MarginV=78,MarginL=14,MarginR=14")
    vf = ("split[a][b];[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=24:6,eq=brightness=-0.35[bg];"
          "[b]scale=1080:-2[fg];[bg][fg]overlay=0:(H-h)/2,"
          f"subtitles=short.srt:fontsdir=azim_fonts:force_style='{style}',fade=t=out:st={cut - 0.6:.2f}:d=0.6,format=yuv420p")
    sh(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-i", "joined.mp4", "-t", f"{cut:.2f}", "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "23", "-maxrate", "6000k", "-bufsize", "12000k", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out_path)], cwd=WORK)
    return cut


def write_youtube_files(book, src, script, final, total):
    """Everything for uploading by hand to YouTube (private first, then publish after checking), made by the rules and guides of YouTube (Dec 2026):
    the full-HD master, THREE thumbnails and THREE titles (for YouTube's own Test and Compare), the Persian captions made from our subtitles,
    and one text file with the description (hook first, chapters, source credit, 3 hashtags), the tags and an upload checklist."""
    out = ROOT / "azim_youtube"
    try:
        out.mkdir(exist_ok=True)
        for old in out.glob("*"):
            old.unlink()
        shutil.copy(final, out / "azim_youtube_video.mp4")
        if (WORK / "subs.srt").exists():
            shutil.copy(WORK / "subs.srt", out / "azim_youtube_captions_fa.srt")
        tfa = str(book.get("title_fa") or book["title_en"]).strip()
        afa = str(book.get("author_fa") or book["author_en"]).strip()
        hook = str(script.get("hook") or "").strip()
        pics = [j for j in JOBS_FOR_THUMB if Path(j["img"]).exists()]
        if pics:
            font = setup_sub_font()
            n = len(pics)
            for k, frac in enumerate((0.25, 0.5, 0.75), 1):
                try:
                    make_thumbnail(pics[min(n - 1, int(n * frac))]["img"], out / f"azim_youtube_thumbnail_{k}.jpg", tfa, str(script.get("yt_thumb") or f"خلاصه و تحلیل {kind_fa(book)}"), font)
                except Exception as e:  # noqa: BLE001
                    print(f"Thumbnail {k} failed: {str(e)[:100]}", flush=True)
        short_note = ""
        try:
            cut_ = make_short(out / "azim_youtube_short.mp4", total)
            short_note = (f"\n\nویدیوی کوتاه (Shorts، {int(cut_)} ثانیه، عمودی):\nعنوان: {(hook or f'داستان {kind_fa(book)} «{tfa}»')[:90]} #Shorts\n"
                          "توضیح: ادامهٔ داستان در ویدیوی کامل. بعد از آپلود، در Studio ← Content ← این Short ← «Related video» را روی ویدیوی کامل بگذار. "
                          "زمان انتشار: یک تا دو روز بعد از ویدیوی بلند.")
        except Exception as e:  # noqa: BLE001
            print(f"Short skipped: {str(e)[:120]}", flush=True)
        for k, (sc_, st_) in enumerate(short_moments(script["scenes"], SCENE_STARTS, total), 2):
            try:
                cut_ = make_short(out / f"azim_youtube_short_{k}.mp4", total, st_)
                line_ = re.split(r"(?<=[.!؟])\s+", str(sc_.get("narration_fa") or "").strip())[0]
                short_note += (f"\n\nShort شمارهٔ {k} (فایل azim_youtube_short_{k}.mp4، {int(cut_)} ثانیه):\n"
                               f"عنوان: {(line_ or f'داستان {kind_fa(book)} «{tfa}»')[:90]} #Shorts\n"
                               f"زمان انتشار: {'سه تا چهار' if k == 2 else 'پنج تا شش'} روز بعد از ویدیوی بلند؛ «Related video» را روی ویدیوی کامل بگذار.")
            except Exception as e:  # noqa: BLE001
                print(f"Short {k} skipped: {str(e)[:120]}", flush=True)
        titles = youtube_titles(tfa, afa, script.get("title_q"), hook, int(total // 60), kind_fa(book))
        names = {"open": "معرفی", "story": "داستان", "analysis": "تحلیل و درس‌ها", "wrap": "جمع‌بندی", "personal": "نظر من"}
        chap, seen = [], set()
        for sc, st in zip(script["scenes"], SCENE_STARTS):
            part = sc.get("part")
            if part in names and part not in seen:
                seen.add(part)
                chap.append(f"{_hms(0 if part == 'open' else st)} {names[part]}")
        first = hook or f"داستان کامل {kind_fa(book)} «{tfa}» نوشتهٔ {afa} و تحلیل آن در {int(total // 60)} دقیقه."
        tag_ = lambda t: "#" + re.sub(r"[^\w]+", "_", t).strip("_")
        hashtags = " ".join(["#خلاصه_کتاب", "#رمان", tag_(tfa)])
        mine = str(script.get("personal_text") or "").strip()
        mine_block = f"\n\nنظر من دربارهٔ این کتاب:\n{mine}" if mine else ""
        first = str(script.get("yt_desc") or first).strip()
        desc = (f"{first}\nخلاصهٔ کامل داستان و تحلیل {kind_fa(book)} «{tfa}» ({book['title_en']}) نوشتهٔ {afa} ({book['author_en']}).\n"
                f"کانال «{CHANNEL_THEME}».\n\n"
                + "\n".join(chap) + mine_block + f"\n\n{attribution_text(src)}\n\nتصاویر و صدا با هوش مصنوعی ساخته شده‌اند (طراحی مدادی غیرواقعی).\n\n{hashtags}")
        tags = [t for t in ["خلاصه کتاب", "خلاصه رمان", tfa, afa, book["title_en"], book["author_en"], "تحلیل کتاب", "کتاب صوتی", "رمان کلاسیک",
                            f"{book['title_en']} summary"] if t]
        tags_s = ", ".join(tags)[:480]
        check = ("فهرست آپلود (قوانین یوتیوب، آذر ۱۴۰۵):\n"
                 "۱. ویدیو را اول «خصوصی» آپلود کن، ببین، بعد منتشر کن.\n"
                 "۲. بخش «برای کودکان»: «نه، برای کودکان ساخته نشده» (مخاطب عمومی). اگر کتاب کودکانه است و یوتیوب آن را برای کودکان بداند، نظرها بسته می‌شود.\n"
                 "۳. بخش «استفاده از هوش مصنوعی»: پاسخ «بله» بده. تصاویر غیرواقعی‌اند و برچسب اجباری نیست، ولی بله گفتن طبق گفتهٔ یوتیوب روی بازدید و درآمد اثر ندارد و ایمن‌تر است.\n"
                 "۴. زبان ویدیو: فارسی. دسته‌بندی: آموزش. زیرنویس: فایل azim_youtube_captions_fa.srt را در بخش «زیرنویس» بارگذاری کن.\n"
                 "۵. تصویر بندانگشتی: اولی را بگذار؛ در «Test and Compare» (فقط دسکتاپ) هر سه تصویر و هر سه عنوان را آزمایش کن (حداکثر ۳ مورد).\n"
                 "۶. ویدیو را در فهرست پخش «خلاصه رمان‌ها» بگذار و در ۲۰ ثانیهٔ آخر «صفحهٔ پایانی» اضافه کن (ویدیوی بعدی + دکمهٔ اشتراک).\n"
                 "۷. یک نظر سنجاق‌شده بنویس: «کدام کتاب را بعد مرور کنیم؟»\n"
                 "۸. سه فایل Short (azim_youtube_short.mp4 و _2 و _3) را در روزهای جدا آپلود کن و هرکدام را با «Related video» به ویدیوی کامل وصل کن.\n"
                 "۹. هویت ثابت کانال: همیشه یک نام، یک عکس پروفایل و یک بنر؛ توضیح کانال: «" + CHANNEL_THEME + "». ویدیوها را در ساعت‌های متفاوت منتشر کن، نه همه را پشت‌سر هم.\n"
                 "۱۰. اگر پیام صوتی یا متن خودت را فرستاده باشی، در انتهای ویدیو آمده و در توضیحات هم هست؛ این مهم‌ترین نشانهٔ «محتوای اصیل» است.\n")
        (out / "azim_youtube_info.txt").write_text(
            "عنوان ۱ (پیش‌فرض):\n" + titles[0] + "\n\nعنوان ۲ (آزمایشی):\n" + titles[1] + "\n\nعنوان ۳ (آزمایشی):\n" + titles[2]
            + "\n\nتوضیحات:\n" + desc + "\n\nبرچسب‌ها:\n" + tags_s + short_note + "\n\n" + check, encoding="utf-8")
        print(f"YouTube files written to {out.name}/", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"YouTube files skipped: {e}", flush=True)


def send_video(path, caption):
    """Posts the video; returns the message id (the full credit is sent as a reply under it)."""
    with open(path, "rb") as f:
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendVideo",
            data={"chat_id": CHANNEL_ID, "caption": caption,
                  "supports_streaming": "true", "width": 960, "height": 540},
            files={"video": f}, timeout=1200)
    if r.status_code != 200:
        raise RuntimeError(f"Telegram error: {r.status_code} {r.text[:300]}")
    try:
        return r.json()["result"]["message_id"]
    except Exception:  # noqa: BLE001
        return None


def send_credit_reply(message_id, text):
    """The full credit (source link, authors, licence, changes) as a reply under the video: the video caption stays short, because
    Telegram lays a long caption over the lower part of the picture, on top of the subtitles. Never raises."""
    try:
        data = {"chat_id": CHANNEL_ID, "text": text[:4000], "disable_web_page_preview": "true"}
        if message_id:
            data["reply_to_message_id"] = message_id
            data["allow_sending_without_reply"] = "true"
        r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage", data=data, timeout=120)
        if r.status_code != 200:
            print(f"Credit reply not sent: {r.status_code} {r.text[:200]}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"Credit reply not sent ({e}).", flush=True)


# ---------------------------------------------------------------- Instagram (official Graph API, free)
# After the video is posted in the Telegram channel it is also published as a Reel on Instagram. Needs an Instagram Business or
# Creator account linked to a Facebook Page and two secrets: IG_USER_ID (the Instagram account id) and IG_ACCESS_TOKEN (a long-lived
# Page access token). Without both secrets nothing happens. A failure here NEVER stops a video or the Telegram post.
IG_USER_ID = os.environ.get("IG_USER_ID", "").strip()
IG_TOKEN = os.environ.get("IG_ACCESS_TOKEN", "").strip()
IG_API = "https://graph.facebook.com/" + (os.environ.get("IG_API_VERSION") or "v25.0").strip()
IG_WAIT = int(os.environ.get("AZIM_IG_WAIT") or 15) * 60        # minutes Instagram may need to process the video


IG_MAX_SECONDS = float(os.environ.get("AZIM_IG_MAX") or 177)      # the whole Instagram Reel stays under 3 minutes
IG_END_TEXT = os.environ.get("AZIM_IG_END_TEXT") or "ادامه کتاب در کانال یوتیوب"   # said AND shown at the end of the Reel ("" = none)


def instagram_outro_voice(kind):
    """The closing sentence read by the SAME voice (same engine, same speaker) as the video: (mp3 path, seconds) or None.
    Gemini voice: one extra request (only if the free quota still has one); Pocket voice: free and offline. Never raises."""
    text = IG_END_TEXT.strip()
    if not text or kind not in ("female", "male"):
        return None
    try:
        wav = WORK / "azim_ig_end.wav"
        mp3 = WORK / "azim_ig_end.mp3"
        if VOICE_USED.get("engine") == "gemini":
            mdl = _gtts.get("model") or GEMINI_TTS_MODEL
            if tts_left(mdl) < 1:
                print("Instagram closing sentence: no free Gemini voice request left, so it is only shown, not said.", flush=True)
                return None
            _gtts["model"] = mdl
            gemini_tts(gemini_voice_text(text), kind, wav, GEMINI_TTS_STYLE)
        else:
            tts_text(text, kind, wav)
        trimmed = WORK / "azim_ig_end_trim.wav"
        sh(["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav), "-af", TRIM, str(trimmed)])
        src = trimmed if trimmed.exists() and probe_duration(trimmed) > 0.4 else wav
        sh(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-af", CLEAN_AF, "-ac", "1", "-ar", "44100",
            "-c:a", "libmp3lame", "-q:a", "4", str(mp3)])
        return mp3, probe_duration(mp3)
    except Exception as e:  # noqa: BLE001
        print(f"Instagram closing sentence not spoken ({str(e)[:120]}).", flush=True)
        return None


def instagram_cut(final, kind=None):
    """The channel keeps the full video. For Instagram a copy that ends at the last spoken SENTENCE (never in the middle of a
    word); then the same voice says the closing sentence (IG_END_TEXT) while the last picture stays and the sentence is shown in
    the subtitle style. The whole Reel is under IG_MAX_SECONDS. A video already under 3 minutes is used as it is."""
    total = probe_duration(final)
    if total and total < 180:
        return final
    outro = instagram_outro_voice(kind) if IG_END_TEXT.strip() else None
    gap = 0.15
    tail = (outro[1] + gap + 0.7) if outro else (3.5 if IG_END_TEXT.strip() else 0.0)
    ends = [e for e in SENT_ENDS if 30 <= e <= IG_MAX_SECONDS - tail - 0.8]
    cut = (max(ends) + 0.35) if ends else (IG_MAX_SECONDS - tail)
    out = Path(final).with_name("azim_instagram.mp4")
    fade = f"afade=t=out:st={max(cut - 0.5, 0):.2f}:d=0.5"
    if tail:
        try:
            fam = setup_sub_font()
            bold = 1 if _sub_bold else 0
            txt = re.sub(r"[{}\\]", "", IG_END_TEXT.strip())
            (WORK / "azim_ig_end.ass").write_text(
                "[Script Info]\nScriptType: v4.00+\nPlayResX: 384\nPlayResY: 288\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
                "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
                "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
                "Alignment, MarginL, MarginR, MarginV, Encoding\n"
                f"Style: END,{fam},{SUB_FONT_SIZE},&H00FFFFFF,&H00FFFFFF,&H8C141414,&H8C141414,{bold},0,0,0,100,100,0,0,3,2,0,2,12,12,62,1\n\n"
                "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                f"Dialogue: 0,{_ass_time(cut + gap * 0.5)},{_ass_time(cut + tail)},END,,0,0,0,,{txt}\n", encoding="utf-8")
            vchain = (f"[0:v]trim=0:{cut:.2f},setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={tail:.2f},"
                      "subtitles=azim_ig_end.ass:fontsdir=azim_fonts[v]")
            if outro:
                achain = (f"[0:a]atrim=0:{cut:.2f},asetpts=PTS-STARTPTS,{fade},aresample=44100,aformat=channel_layouts=mono[a0];"
                          f"[1:a]aresample=44100,aformat=channel_layouts=mono,adelay={int(gap * 1000)}:all=1,apad=pad_dur=0.7[a1];"
                          "[a0][a1]concat=n=2:v=0:a=1[a]")
                inputs = ["-i", str(final), "-i", str(outro[0])]
            else:
                achain = (f"[0:a]atrim=0:{cut:.2f},asetpts=PTS-STARTPTS,{fade},apad=pad_dur={tail:.2f},"
                          "aresample=44100,aformat=channel_layouts=mono[a]")
                inputs = ["-i", str(final)]
            sh(["ffmpeg", "-y", "-loglevel", "error"] + inputs +
               ["-filter_complex", vchain + ";" + achain, "-map", "[v]", "-map", "[a]", "-t", f"{cut + tail:.2f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-maxrate", "1500k", "-bufsize", "3000k",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-ac", "1",
                "-movflags", "+faststart", str(out)], cwd=WORK)
            print(f"Instagram version: {probe_duration(out):.1f} s of {total:.1f} s (cut after a finished sentence + closing "
                  f"sentence{' said' if outro else ' shown'}).", flush=True)
            return out
        except Exception as e:  # noqa: BLE001
            print(f"Closing sentence not added ({str(e)[:120]}): the Reel is cut without it.", flush=True)
            cut = (max(ends) + 0.35) if ends else (IG_MAX_SECONDS - 0.4)
    sh(["ffmpeg", "-y", "-loglevel", "error", "-i", str(final), "-t", f"{cut:.2f}", "-c:v", "copy",
        "-af", fade, "-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-ac", "1", "-movflags", "+faststart", str(out)])
    print(f"Instagram version: {probe_duration(out):.1f} s of {total:.1f} s (cut after a finished sentence).", flush=True)
    return out


def _ass_time(t):
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02}:{t % 60:05.2f}"


def _ig_json(r, what):
    try:
        d = r.json()
    except ValueError:
        d = {}
    if r.status_code != 200 or d.get("error"):
        err = d.get("error") if isinstance(d.get("error"), dict) else d
        raise RuntimeError(f"Instagram {what}: {r.status_code} {str(err)[:300]}".replace(IG_TOKEN, "***"))
    return d


def post_instagram(path, caption):
    """The finished video as an Instagram Reel: container (resumable) -> upload the file -> wait for FINISHED -> publish."""
    if not (IG_USER_ID and IG_TOKEN):
        return False
    size = os.path.getsize(path)
    d = _ig_json(requests.post(f"{IG_API}/{IG_USER_ID}/media", timeout=120,
                               data={"media_type": "REELS", "upload_type": "resumable", "share_to_feed": "true",
                                     "caption": caption[:2200], "access_token": IG_TOKEN}), "container")
    cid = d["id"]
    uri = d.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{IG_API.rsplit('/', 1)[-1]}/{cid}"
    for attempt in (1, 2):
        try:
            with open(path, "rb") as f:
                r = requests.post(uri, timeout=1800, data=f,
                                  headers={"Authorization": f"OAuth {IG_TOKEN}", "offset": "0", "file_size": str(size)})
            up = _ig_json(r, "upload")
            if up.get("success") is False:
                raise RuntimeError(f"Instagram upload: {str(up)[:300]}")
            break
        except Exception as e:  # noqa: BLE001
            if attempt == 2:
                raise
            print(f"Instagram upload failed once ({e}); trying again.", flush=True)
            time.sleep(20)
    end = time.time() + IG_WAIT
    status = ""
    while time.time() < end:
        st = _ig_json(requests.get(f"{IG_API}/{cid}", timeout=60,
                                   params={"fields": "status_code,status", "access_token": IG_TOKEN}), "status")
        status = str(st.get("status_code") or "")
        if status == "FINISHED":
            break
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram could not process the video: {str(st)[:300]}")
        time.sleep(30)
    if status != "FINISHED":
        raise RuntimeError("Instagram did not finish processing the video in time.")
    m = _ig_json(requests.post(f"{IG_API}/{IG_USER_ID}/media_publish", timeout=120,
                               data={"creation_id": cid, "access_token": IG_TOKEN}), "publish")
    print(f"Instagram: Reel published (media id {m.get('id')}).", flush=True)
    return True


# ---------------------------------------------------------------- the website (GitHub Pages, free)
# After every posted video the bot also writes ONE clean web page about the novel (the same summary that was spoken) into the
# folder docs/, plus the home page, sitemap.xml and robots.txt. GitHub Pages publishes the folder; Google finds the pages and
# learns the name of the channel. Everything is static text (no tracking, no cost). A failure here NEVER stops a video.
SITE_NAME = os.environ.get("AZIM_SITE_NAME") or "Samurai Reader"
SITE_DIR = ROOT / "docs"
SITE_META = SITE_DIR / "azim_site_pages.json"
_SITE_PARTS = (("open", "معرفی کتاب"), ("heroes", "شخصیت‌های اصلی"), ("story", "خلاصهٔ داستان"), ("analysis", "تحلیل"), ("wrap", "جمع‌بندی"))
_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

_SITE_CSS = """
:root{--bg:#f6f4ef;--card:#ffffff;--ink:#1b1b1f;--muted:#6a6a73;--line:#e4e0d6;--accent:#b3261e;--accent-ink:#ffffff}
@media (prefers-color-scheme:dark){:root{--bg:#141416;--card:#1c1c20;--ink:#ececf0;--muted:#a0a0aa;--line:#2c2c33;--accent:#e0584f;--accent-ink:#141416}}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--ink);font-family:"Vazirmatn","Noto Sans Arabic",Tahoma,system-ui,sans-serif;line-height:2;font-size:17px}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.top{background:var(--card);border-bottom:1px solid var(--line)}
.top .in{max-width:820px;margin:0 auto;padding:14px 20px;display:flex;align-items:center;justify-content:space-between;gap:12px}
.brand{font-weight:800;font-size:19px;color:var(--ink);letter-spacing:.2px;direction:ltr}
.brand b{color:var(--accent)}
.btn{display:inline-block;background:var(--accent);color:var(--accent-ink);padding:8px 18px;border-radius:999px;font-weight:700;font-size:15px;line-height:1.8}
.btn:hover{text-decoration:none;opacity:.9}
main{max-width:820px;margin:0 auto;padding:28px 20px 56px}
.hero{background:var(--card);border:1px solid var(--line);border-radius:18px;overflow:hidden}
.hero img{display:block;width:100%;height:auto;max-height:560px;object-fit:cover;object-position:center 22%;background:#ddd}
.hero .t{padding:22px 24px 26px}
h1{margin:0 0 6px;font-size:28px;line-height:1.7}
.sub{color:var(--muted);font-size:15px;margin:0}
.sub bdi{direction:ltr}
article{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:8px 26px 20px;margin-top:20px}
h2{font-size:21px;margin:26px 0 4px;padding-right:12px;border-right:4px solid var(--accent);line-height:1.8}
p{margin:10px 0;text-align:justify}
.cta{margin-top:22px;background:var(--card);border:1px solid var(--line);border-radius:18px;padding:22px 24px;text-align:center}
.cta p{text-align:center;margin:0 0 12px}
.more{margin-top:34px}.more h3{font-size:18px;margin:0 0 10px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:14px}
.card{display:block;background:var(--card);border:1px solid var(--line);border-radius:14px;overflow:hidden;color:var(--ink)}
.card:hover{text-decoration:none;border-color:var(--accent)}
.card img{display:block;width:100%;aspect-ratio:3/4;object-fit:cover;object-position:center 22%;background:#ddd}
.card .c{padding:10px 14px 12px}.card .c b{display:block;font-size:16px;line-height:1.7}.card .c span{font-size:13px;color:var(--muted)}
.card.noimg .c{padding:16px 14px}
footer{max-width:820px;margin:0 auto;padding:0 20px 40px;color:var(--muted);font-size:13.5px;line-height:1.9;text-align:center}
footer a{color:var(--muted);text-decoration:underline}
.lead{font-size:18px;color:var(--muted);margin:6px 0 22px}
@media (max-width:560px){body{font-size:16px}h1{font-size:23px}article{padding:4px 18px 14px}.hero .t{padding:18px}}
"""


def _site_slug(title_en):
    sl = re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKD", title_en).encode("ascii", "ignore").decode().lower()).strip("-")
    return sl or "book"


def _site_base():
    u = (os.environ.get("AZIM_SITE_URL") or "").strip().rstrip("/")
    if u:
        return u
    repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name}"
    return ""


def _site_channel_url():
    u = (os.environ.get("AZIM_CHANNEL_URL") or "").strip()
    if u:
        return u
    cid = str(CHANNEL_ID).strip()
    if cid.startswith("@"):
        return "https://t.me/" + cid[1:]
    try:
        r = requests.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getChat", params={"chat_id": cid}, timeout=30)
        un = ((r.json() or {}).get("result") or {}).get("username")
        if un:
            return "https://t.me/" + un
    except Exception:  # noqa: BLE001
        pass
    return ""


def _fa_html(text):
    """Escaped text; every English name/word is wrapped in <bdi> so that the right-to-left sentence never scrambles."""
    import html as _h
    t = _h.escape(str(text), quote=False)
    return re.sub(r"[A-Za-z][A-Za-z0-9'’\-]*(?: [A-Z][A-Za-z0-9'’\-]*)*", lambda m: f"<bdi>{m.group(0)}</bdi>", t)


def _attr(text):
    import html as _h
    return _h.escape(str(text), quote=True)


def _site_head(title, desc, canonical, base, image=None, extra_ld=None, kind="article"):
    gsc = (os.environ.get("AZIM_GSC_TOKEN") or "").strip()
    og_img = f'<meta property="og:image" content="{_attr(image)}">\n<meta name="twitter:card" content="summary_large_image">' if image \
        else '<meta name="twitter:card" content="summary">'
    can = f'<link rel="canonical" href="{_attr(canonical)}">\n<meta property="og:url" content="{_attr(canonical)}">' if canonical else ""
    ver = f'<meta name="google-site-verification" content="{_attr(gsc)}">' if gsc else ""
    ld = f'<script type="application/ld+json">{json.dumps(extra_ld, ensure_ascii=False)}</script>' if extra_ld else ""
    return f"""<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_attr(title)}</title>
<meta name="description" content="{_attr(desc)}">
<meta name="robots" content="index, follow, max-image-preview:large">
{ver}
{can}
<meta property="og:type" content="{kind}">
<meta property="og:site_name" content="{_attr(SITE_NAME)}">
<meta property="og:locale" content="fa_IR">
<meta property="og:title" content="{_attr(title)}">
<meta property="og:description" content="{_attr(desc)}">
{og_img}
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Vazirmatn:wght@400;700;800&display=swap" rel="stylesheet">
<style>{_SITE_CSS}</style>
{ld}
</head>
"""


def _site_top(home_href, channel):
    btn = f'<a class="btn" href="{_attr(channel)}" rel="noopener" target="_blank">عضویت در کانال</a>' if channel else ""
    return (f'<body>\n<header class="top"><div class="in"><a class="brand" href="{_attr(home_href)}">'
            f'{_fa_html(SITE_NAME.split(" ", 1)[0])}<b> {_fa_html(SITE_NAME.split(" ", 1)[1]) if " " in SITE_NAME else ""}</b></a>{btn}</div></header>\n')


def _site_footer(extra=""):
    return (f'<footer>{extra}<p>© {date.today().year} {_fa_html(SITE_NAME)}</p></footer>\n</body>\n</html>\n')


def _site_card(p, prefix):
    img = f'<img src="{_attr(prefix + p["slug"] + "/cover.jpg")}" alt="{_attr(p["title_fa"])}" loading="lazy">' if p.get("cover") else ""
    cls = "card" if p.get("cover") else "card noimg"
    return (f'<a class="{cls}" href="{_attr(prefix + p["slug"] + "/")}">{img}<div class="c"><b>{_fa_html(p["title_fa"])}</b>'
            f'<span>{_fa_html(p["author_fa"])}</span></div></a>')


def _site_write_index(pages, base, channel):
    pages = sorted(pages, key=lambda p: (p.get("date", ""), p["slug"]), reverse=True)
    n = len(pages)
    title = f"{SITE_NAME} | خلاصهٔ رمان‌های معروف جهان"
    desc = (f"{SITE_NAME}: خلاصهٔ روان و دقیق رمان‌های معروف جهان به فارسی، همراه با ویدیو در کانال تلگرام. "
            f"تا امروز {str(n).translate(_PERSIAN_DIGITS)} رمان.")
    ld = {"@context": "https://schema.org", "@type": "WebSite", "name": SITE_NAME, "alternateName": ["SamuraiReader", "Samurai Reader fa"],
          "inLanguage": "fa", "description": desc}
    if base:
        ld["url"] = base + "/"
    cards = "\n".join(_site_card(p, "") for p in pages)
    cta = (f'<div class="cta"><p>ویدیوی تصویری هر خلاصه را در کانال تلگرام {_fa_html(SITE_NAME)} ببین.</p>'
           f'<a class="btn" href="{_attr(channel)}" rel="noopener" target="_blank">رفتن به کانال</a></div>') if channel else ""
    html_ = (_site_head(title, desc, (base + "/") if base else "", base, extra_ld=ld, kind="website") + _site_top("./", channel)
             + f'<main>\n<h1>{_fa_html(SITE_NAME)}</h1>\n<p class="lead">خلاصهٔ رمان‌های معروف جهان، روان و فشرده، با ویدیو در تلگرام.</p>\n'
               f'<div class="grid">\n{cards}\n</div>\n{cta}\n</main>\n'
             + _site_footer())
    (SITE_DIR / "index.html").write_text(html_, encoding="utf-8")


def publish_site_page(book, src, scenes, cover_img=None, site_dir=None):
    """Writes docs/<slug>/index.html (+ cover.jpg), the home page, sitemap.xml, robots.txt, 404.html, .nojekyll."""
    global SITE_DIR, SITE_META
    if site_dir is not None:
        SITE_DIR, SITE_META = Path(site_dir), Path(site_dir) / "azim_site_pages.json"
    title_en = str(book.get("title_en") or "").strip()
    title_fa = str(book.get("title_fa") or title_en).strip()
    author_en = str(book.get("author_en") or "").strip()
    author_fa = str(book.get("author_fa") or author_en).strip()
    base, channel = _site_base(), _site_channel_url()
    slug = _site_slug(title_en)
    pdir = SITE_DIR / slug
    pdir.mkdir(parents=True, exist_ok=True)

    sections = []
    for part, head in _SITE_PARTS:
        paras = [" ".join(str(sc.get("narration_fa") or "").split()) for sc in scenes if sc.get("part") == part]
        paras = [x for x in paras if x]
        if paras:
            sections.append((part, head, paras))
    if not sections:
        raise RuntimeError("no narration text for the page")
    first = sections[0][2][0]
    desc = (f"خلاصهٔ رمان «{title_fa}» نوشتهٔ {author_fa}: " + first)[:300]
    if len(desc) >= 300:
        desc = desc[:desc.rfind(" ", 0, 297)] + "…"

    cover = False
    if cover_img and Path(cover_img).exists():
        try:
            sh(["ffmpeg", "-y", "-loglevel", "error", "-i", str(cover_img), "-vf", "scale='min(720,iw)':-2", "-q:v", "4", str(pdir / "cover.jpg")])
            cover = (pdir / "cover.jpg").exists() and (pdir / "cover.jpg").stat().st_size > 2000
        except Exception as e:  # noqa: BLE001
            print(f"Site cover skipped ({str(e)[:80]}).", flush=True)

    meta = load_json(SITE_META, [])
    meta = [m for m in meta if m.get("slug") != slug]
    rec = {"slug": slug, "title_fa": title_fa, "title_en": title_en, "author_fa": author_fa, "author_en": author_en,
           "date": date.today().isoformat(), "cover": cover}
    meta.append(rec)
    save_json(SITE_META, meta)

    url = f"{base}/{slug}/" if base else ""
    ld = {"@context": "https://schema.org", "@type": "Article", "headline": f"خلاصهٔ رمان {title_fa}", "inLanguage": "fa",
          "datePublished": rec["date"], "dateModified": rec["date"], "description": desc,
          "about": {"@type": "Book", "name": title_en, "alternateName": title_fa,
                    "author": {"@type": "Person", "name": author_en, "alternateName": author_fa}},
          "author": {"@type": "Organization", "name": SITE_NAME}, "publisher": {"@type": "Organization", "name": SITE_NAME}}
    if base:
        ld["mainEntityOfPage"] = url
        ld["publisher"]["url"] = base + "/"
        if cover:
            ld["image"] = f"{base}/{slug}/cover.jpg"
    page_title = f"خلاصهٔ رمان {title_fa} | {SITE_NAME}"
    img_abs = f"{base}/{slug}/cover.jpg" if (base and cover) else None
    hero_img = (f'<img src="cover.jpg" alt="{_attr("طراحی مدادی برای رمان " + title_fa)}" width="1024" height="576">' if cover else "")
    body = []
    for part, head, paras in sections:
        body.append(f"<h2>{_fa_html(head)}</h2>")
        body.extend(f"<p>{_fa_html(x)}</p>" for x in paras)
    others = [m for m in sorted(meta, key=lambda m: (m.get("date", ""), m["slug"]), reverse=True) if m["slug"] != slug][:6]
    more = (f'<section class="more"><h3>رمان‌های دیگر</h3><div class="grid">' + "".join(_site_card(m, "../") for m in others)
            + "</div></section>") if others else ""
    cta = (f'<div class="cta"><p>ویدیوی تصویری این خلاصه را در کانال تلگرام {_fa_html(SITE_NAME)} ببین.</p>'
           f'<a class="btn" href="{_attr(channel)}" rel="noopener" target="_blank">دیدن ویدیو در تلگرام</a></div>') if channel else ""
    wiki = _attr(src.get("url") or "")
    credit = (f'<p>این متن بازنویسی و خلاصه‌ای از بخش داستان مقالهٔ <a href="{wiki}" rel="noopener" target="_blank">ویکی‌پدیا دربارهٔ '
              f'<bdi>{_fa_html(title_en)}</bdi></a> است و مانند آن با مجوز '
              '<a href="https://creativecommons.org/licenses/by-sa/4.0/deed.fa" rel="license noopener" target="_blank">CC BY-SA 4.0</a> '
              'منتشر می‌شود. فهرست نویسندگان مقاله در <a href="' + wiki.replace("/wiki/", "/w/index.php?title=", 1) + '&amp;action=history" rel="noopener" target="_blank">تاریخچهٔ صفحه</a> است.</p>') if wiki else ""
    html_ = (_site_head(page_title, desc, url, base, image=img_abs, extra_ld=ld)
             + _site_top("../", channel)
             + f'<main>\n<div class="hero">{hero_img}<div class="t"><h1>خلاصهٔ رمان «{_fa_html(title_fa)}»</h1>'
               f'<p class="sub">{_fa_html(author_fa)} · <bdi>{_fa_html(title_en)}</bdi> · <bdi>{_fa_html(author_en)}</bdi></p></div></div>\n'
               f'<article>\n' + "\n".join(body) + f'\n</article>\n{cta}\n{more}\n</main>\n'
             + _site_footer(credit))
    (pdir / "index.html").write_text(html_, encoding="utf-8")

    _site_write_index(meta, base, channel)
    # sitemap + robots + 404 + .nojekyll
    urls = ([(base + "/", max(m["date"] for m in meta))] if base else []) + [(f"{base}/{m['slug']}/", m["date"]) for m in meta] if base else []
    if base:
        sm = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
        sm += [f"<url><loc>{_attr(u)}</loc><lastmod>{d}</lastmod></url>" for u, d in urls]
        sm.append("</urlset>")
        (SITE_DIR / "sitemap.xml").write_text("\n".join(sm) + "\n", encoding="utf-8")
        (SITE_DIR / "robots.txt").write_text(f"User-agent: *\nAllow: /\n\nSitemap: {base}/sitemap.xml\n", encoding="utf-8")
    else:
        (SITE_DIR / "robots.txt").write_text("User-agent: *\nAllow: /\n", encoding="utf-8")
    (SITE_DIR / "404.html").write_text(
        _site_head(f"صفحه پیدا نشد | {SITE_NAME}", "این صفحه وجود ندارد.", "", base, kind="website") + _site_top("./", channel)
        + '<main><h1>صفحه پیدا نشد</h1><p class="lead">آدرس را بررسی کن یا به صفحهٔ اصلی برگرد.</p>'
          '<p><a class="btn" href="./">صفحهٔ اصلی</a></p></main>\n' + _site_footer(), encoding="utf-8")
    (SITE_DIR / ".nojekyll").write_text("", encoding="utf-8")
    print(f"Website page written: docs/{slug}/ ({len(meta)} page(s) in total).", flush=True)
    return slug



# ---------------------------------------------------------------- the owner's own note (YouTube: a real person behind the channel)
PERSONAL_FILE = ROOT / "azim_personal.json"
PERSONAL_ON = os.environ.get("AZIM_PERSONAL", "1") != "0"
PERSONAL_MAX_SECONDS = 90


def tg_call(method, **data):
    r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", data=data, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"Telegram {method}: HTTP {r.status_code} {r.text[:120]}")
    return r.json().get("result")


def personal_state():
    st = load_json(PERSONAL_FILE, None)
    if not isinstance(st, dict):
        st = {}
    st.setdefault("offset", 0)
    st.setdefault("asked_book", "")
    st.setdefault("private_chat", None)
    st.setdefault("notes", [])
    return st


def parse_personal_updates(updates, state, channel_id):
    """Pure function (tested): which updates are the owner's note. Accepted: a voice message / audio (up to 2 minutes) or a text of at least
    12 characters, sent in the PRIVATE chat with the bot or in the channel itself (an admin post). /start only remembers the private chat.
    Returns (new_notes, replies) where replies = [(chat_id, text)]."""
    notes, replies = [], []
    cid = str(channel_id).strip()
    for u in updates or []:
        state["offset"] = max(int(state.get("offset", 0)), int(u.get("update_id", 0)) + 1)
        m = u.get("message") or u.get("channel_post")
        if not m:
            continue
        chat = m.get("chat") or {}
        ctype, chat_id = chat.get("type"), chat.get("id")
        is_private = ctype == "private"
        is_channel = ctype == "channel" and (str(chat_id) == cid or ("@" + str(chat.get("username") or "")).lower() == cid.lower())
        if not (is_private or is_channel):
            continue
        txt = str(m.get("text") or "").strip()
        if is_private and txt.startswith("/start"):
            state["private_chat"] = chat_id
            replies.append((chat_id, "سلام! هر وقت بات از تو نظر شخصی دربارهٔ کتاب خواست، همین‌جا یک پیام صوتی کوتاه (۲۰ تا ۳۰ ثانیه) یا چند جمله متن بفرست."))
            continue
        if txt.startswith("/"):
            continue
        if is_private:
            state["private_chat"] = chat_id
        voice = m.get("voice") or m.get("audio")
        note = None
        if voice and voice.get("file_id") and int(voice.get("duration") or 0) <= 120:
            note = {"kind": "voice", "file_id": voice["file_id"], "text": "", "duration": int(voice.get("duration") or 0)}
        elif len(txt) >= 12 and not txt.startswith("http"):
            note = {"kind": "text", "file_id": "", "text": txt[:700], "duration": 0}
        if not note:
            continue
        note.update({"book": state.get("asked_book") or "", "date": datetime.now(IRAN_TZ).isoformat(timespec="minutes"), "used": False, "chat": chat_id})
        if not note["book"]:
            replies.append((chat_id, "پیامت را گرفتم، ولی الان برای هیچ کتابی نظر نخواسته بودم؛ هر وقت سؤال بعدی آمد، دوباره بفرست."))
            continue
        # one note per book: the newest replaces the older unused one
        state["notes"] = [n for n in state.get("notes", []) if not (n.get("book") == note["book"] and not n.get("used"))]
        state["notes"].append(note)
        notes.append(note)
        replies.append((chat_id, f"✅ نظرت برای کتاب «{note['book']}» گرفته شد و در انتهای ویدئو می‌آید."))
    return notes, replies


def collect_personal_notes():
    """Reads the new messages of the bot (free, no quota): called at the start of every run. Any problem only prints a line."""
    if not PERSONAL_ON:
        return
    try:
        st = personal_state()
        r = requests.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
                         params={"offset": st["offset"], "timeout": 0, "limit": 100, "allowed_updates": json.dumps(["message", "channel_post"])}, timeout=40)
        if r.status_code != 200:
            print(f"Personal notes: getUpdates HTTP {r.status_code} (a webhook may be set): skipped.", flush=True)
            return
        ups = r.json().get("result") or []
        notes, replies = parse_personal_updates(ups, st, CHANNEL_ID)
        save_json(PERSONAL_FILE, st)
        for chat_id, text in replies:
            try:
                tg_call("sendMessage", chat_id=chat_id, text=text)
            except Exception as e:  # noqa: BLE001
                print(f"Personal notes: reply failed ({str(e)[:80]}).", flush=True)
        if ups:
            print(f"Personal notes: {len(ups)} new message(s), {len(notes)} note(s) accepted.", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"Personal notes skipped: {str(e)[:120]}", flush=True)


def summary_for_owner(script, book):
    """The Persian text of the video (story, analysis, wrap-up) as readable messages of at most 3800 characters: the owner reads it BEFORE he answers."""
    heads = {"open": "", "story": "", "analysis": "\n— تحلیل —\n", "wrap": "\n— جمع‌بندی —\n"}
    paras, last = [], None
    for sc in (script or {}).get("scenes", []):
        part = sc.get("part") or "story"
        t = " ".join(str(sc.get("narration_fa") or "").split())
        if not t:
            continue
        if part != last and heads.get(part):
            paras.append(heads[part].strip())
        last = part
        paras.append(t)
    msgs, cur = [], f"📖 چکیدهٔ کتاب «{book.get('title_fa') or book['title_en']}» (متن همین ویدئو):\n"
    for para in paras:
        if len(cur) + len(para) + 2 > 3800 and cur.strip():
            msgs.append(cur.strip())
            cur = ""
        cur += para + "\n\n"
    if cur.strip():
        msgs.append(cur.strip())
    return msgs


def ask_personal_note(book, script=None):
    """On the preparation day, once per book: ONE Persian question to the owner (channel + private chat when known)."""
    if not PERSONAL_ON:
        return
    try:
        st = personal_state()
        if st.get("asked_book") == book["title_en"]:
            return
        tfa = str(book.get("title_fa") or book["title_en"]).strip()
        text = (f"✍️ سؤال برای ویدئوی بعدی: «{tfa}»\n\n"
                "بعد از خواندن چکیدهٔ بالا: نظر شخصی خودت دربارهٔ این کتاب چیست؟ (مثلاً: کدام بخش بیشتر به دلت نشست و چرا؟)\n\n"
                "یک پیام صوتی ۲۰ تا ۳۰ ثانیه‌ای یا چند جمله متن بفرست؛ همین‌جا در کانال یا در چت خصوصی با بات. "
                "همان در انتهای ویدئو می‌آید و نشان می‌دهد پشت این کانال یک آدم واقعی است.\n"
                "اگر چیزی نفرستی، ویدئو بدون آن ساخته می‌شود.")
        st["asked_book"] = book["title_en"]
        st["notes"] = [n for n in st.get("notes", []) if n.get("used")]
        save_json(PERSONAL_FILE, st)
        digest = summary_for_owner(script, book) if script else []
        priv = str(st.get("private_chat") or "")
        if not priv:       # the private chat is not known yet: the channel gets it, with the way to make it private
            text += "\n\n(برای اینکه دفعهٔ بعد این پیام‌ها فقط به خودت برسد: در تلگرام به همین بات پیام /start بفرست.)"
        for cid in ({priv} if priv else {str(CHANNEL_ID)}):
            try:
                for part_ in digest:              # first the summary, then the question
                    tg_call("sendMessage", chat_id=cid, text=part_)
                    time.sleep(1)
                tg_call("sendMessage", chat_id=cid, text=text)
            except Exception as e:  # noqa: BLE001
                print(f"Personal question not sent to {cid}: {str(e)[:80]}", flush=True)
        print(f"Personal note asked for '{book['title_en']}'.", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"Personal question skipped: {str(e)[:120]}", flush=True)


def text_note(book):
    """The owner's unused TEXT note for this book: it is read together with the story, by the SAME voice, word for word."""
    if not PERSONAL_ON:
        return ""
    collect_personal_notes()
    st = personal_state()
    note = next((n for n in st["notes"] if n.get("book") == book["title_en"] and not n.get("used")), None)
    t = " ".join(str((note or {}).get("text") or "").split()) if (note or {}).get("kind") == "text" else ""
    return t if len(t.split()) >= 4 else ""


def add_personal_scene(scenes, durs, book, kind, script, ready=None):
    """The owner's note becomes the LAST scene of the video (same picture as the last scene): his own voice (cleaned a little), subtitles from a
    Gemini transcription; a text note is read by the free local voice. Any problem leaves the video as it is."""
    if not PERSONAL_ON or durs is None:
        return False
    collect_personal_notes()
    try:
        st = personal_state()
        note = next((n for n in st["notes"] if n.get("book") == book["title_en"] and not n.get("used")), None)
        if not note or not scenes:
            print("Personal note: none for this book; the video is made without it.", flush=True)
            return False
        i = len(scenes)
        raw = WORK / "personal_raw.wav"
        mp3 = WORK / f"voice_{i:02d}.mp3"
        text = ""
        if ready and note["kind"] == "text":          # already read with the story (same voice)
            text = ready[0]
        elif note["kind"] == "voice":
            info = tg_call("getFile", file_id=note["file_id"])
            fp = (info or {}).get("file_path")
            dl = requests.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{fp}", timeout=90)
            if dl.status_code != 200 or len(dl.content) < 2000:
                raise RuntimeError("the voice file could not be downloaded")
            (WORK / "personal_in.bin").write_bytes(dl.content)
            sh(["ffmpeg", "-y", "-loglevel", "error", "-i", str(WORK / "personal_in.bin"), "-t", str(PERSONAL_MAX_SECONDS),
                "-af", "highpass=f=70,loudnorm=I=-16:TP=-1.5:LRA=11", "-ac", "1", "-c:a", "libmp3lame", "-q:a", "4", str(mp3)])
            d = gemini_json("Transcribe this Persian (Farsi) speech word for word in Persian script. No translation, no comments, no added words. "
                            "Write numbers as words. Return JSON {\"text\": \"...\"}", minutes=4, models=CHEAP_MODELS, audio=mp3.read_bytes())
            text = " ".join(str((d or {}).get("text") or "").split())
        else:
            text = " ".join(str(note["text"]).split())
            tts_text(text, kind, raw)
            sh(["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw), "-t", str(PERSONAL_MAX_SECONDS), "-af", CLEAN_AF, "-ac", "1",
                "-c:a", "libmp3lame", "-q:a", "4", str(mp3)])
        if len(text.split()) < 4 or not mp3.exists():
            raise RuntimeError("the note has no usable words")
        dur = ready[1] if (ready and note["kind"] == "text") else probe_duration(mp3)
        if dur < 2.0:
            raise RuntimeError("the note is too short")
        last_imgs = sorted(WORK.glob(f"img_{i - 1:02d}_*.jpg"))
        if not last_imgs:
            raise RuntimeError("no picture to show with the note")
        shutil.copy(last_imgs[-1], WORK / f"img_{i:02d}_0.jpg")
        scenes.append({"part": "personal", "narration_fa": text, "spoken_fa": text, "source_en": "", "characters_present": [],
                       "beats": [text]})
        durs.append(dur)
        script["personal_text"] = text
        print(f"Personal note added as the last scene: {note['kind']}, {dur:.0f} s, {len(text.split())} words.", flush=True)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"Personal note skipped: {str(e)[:140]}", flush=True)
        return False


def mark_personal_used(book):
    try:
        st = personal_state()
        for n in st["notes"]:
            if n.get("book") == book["title_en"]:
                n["used"] = True
        save_json(PERSONAL_FILE, st)
    except Exception as e:  # noqa: BLE001
        print(f"Personal note not marked: {str(e)[:80]}", flush=True)


# ---------------------------------------------------------------- main
PUBLIC_DOMAIN_ONLY = os.environ.get("AZIM_PD_ONLY", "1") != "0"      # YouTube: only books whose copyright has expired
PD_LAST_YEAR = int(os.environ.get("AZIM_PD_YEAR") or 1930)           # published in this year or earlier = public domain in the USA (2026)


def first_publication_year(src):
    """The year the book first appeared, read from the Wikipedia text (free, no Gemini call): the first year near the words published /
    serialized / written in the first lines. None when the text does not say."""
    head = str(src.get("text") or "")[:2500]
    m = re.search(r"(?:published|serialized|serialised|released|first appeared|written)[^.]{0,80}?\b(1[0-9]{3}|20[0-2][0-9])\b", head, re.I)
    return int(m.group(1)) if m else None


KIDS_TITLES = ("pinocchio", "peter pan", "peter and wendy", "alice's adventures", "through the looking", "wizard of oz", "winnie", "little prince",
               "jungle book", "heidi", "chronicles of narnia", "lion, the witch", "charlotte's web", "black beauty", "secret garden",
               "little princess", "wind in the willows", "the borrowers", "swiss family", "pippi", "little house", "just so stories", "five children", "railway children",
               "water-babies", "water babies", "tale of peter rabbit", "struwwelpeter", "andersen", "grimm", "aesop")
KIDS_FILTER = os.environ.get("AZIM_KIDS_FILTER", "1") != "0"


def is_for_children(book, src=None):
    """YouTube made-for-kids: a book written for children can be treated as 'for kids' (comments off, no personalised ads).
    By title list, and by the first lines of the Wikipedia article (children's novel / children's book / for children)."""
    t = str(book.get("title_en") or "").lower()
    if any(k in t for k in KIDS_TITLES):
        return True
    head = str((src or {}).get("text") or "")[:900].lower()
    return bool(re.search(r"children'?s (novel|book|literature|story|classic|fantasy|fairy)|novel for children|book for children|for young readers|"
                          r"written for children", head))


AZIM_TEXTS_DIR = ROOT / "azim_texts"      # hand-written scripts: used BEFORE Gemini writes anything


def regroup_sentences(text, n):
    """The paragraph cut into n parts of whole sentences with about the same number of words, or None (fewer sentences than parts)."""
    sents = split_sentences(DIAC.sub("", text))
    if n < 1 or len(sents) < n:
        return None
    out, left = [], sum(len(x.split()) for x in sents)
    for k in range(n, 0, -1):
        take, size = [sents.pop(0)], 0
        size = len(take[0].split())
        while len(sents) >= k and size + len(sents[0].split()) / 2 <= left / k:
            x = sents.pop(0)
            take.append(x)
            size += len(x.split())
        if k == 1:
            take += sents
            sents = []
        out.append(" ".join(take))
        left -= size
    return out


def manual_pictures(script, t):
    """Hand-written pictures ("open_pics" and "pics" of each paragraph): used only when every paragraph has exactly one
    picture for each of its parts; otherwise the bot plans all pictures itself."""
    chars = script["characters"]
    plans = [t.get("open_pics")] + [p_.get("pics") for p_ in t["paras"]]
    scenes = script["scenes"]
    if not all(plans) or len(plans) != len(scenes):
        return script
    beats = [split_beats_by_names(make_beats(sc["narration_fa"]), chars) for sc in scenes]
    # an important event may have more pictures than usual: its sentences are shared out among them
    beats = [regroup_sentences(sc["narration_fa"], len(p)) or b if len(p) > len(b) else b for sc, b, p in zip(scenes, beats, plans)]
    if any(len(b) != len(p) for b, p in zip(beats, plans)):
        print("Hand-written pictures do not fit the sentences: the bot plans the pictures.", flush=True)
        return script
    for sc, b, plan in zip(scenes, beats, plans):
        sc["beats"] = b
        sc["beat_visuals"] = []
        for v in plan:
            v = dict(v)
            v["hand"] = True            # written by hand: the word-guessing guards must not rewrite it
            v.setdefault("visual_en", f"Medium shot. {v['event_en']}. Place: {v['location']}.")
            v.setdefault("kind", "event")
            v.setdefault("characters_present", [])
            for k, empty in (("roles", {}), ("must_show", []), ("others", []), ("creatures_en", []), ("event_card", {}),
                             ("people_en", ""), ("emotion_en", ""), ("gentle_en", ""), ("time_en", ""), ("heart_event", False)):
                v.setdefault(k, empty)
            sc["beat_visuals"].append(v)
    script["visual_version"] = VISUAL_VERSION
    print(f"Hand-written pictures used: {sum(map(len, beats))}.", flush=True)
    return script


def manual_next(posted, rejected):
    """(book, src, script) of the first hand-written text whose book is not posted or rejected yet, else None."""
    listed = load_json(BOOKS_FILE, [])
    listed = listed.get("books", []) if isinstance(listed, dict) else listed
    used = {norm(p["title_en"]) for p in posted} | {norm(x) for x in rejected_titles(rejected)}
    texts = {}
    for f in sorted(AZIM_TEXTS_DIR.glob("azim_*.json")):
        t = load_json(f, None)
        if t and t.get("title_en"):
            texts[norm(t["title_en"])] = t
    for b in listed:                                  # the order of the book list (fame)
        t = texts.get(norm(b.get("title_en", "")))
        if not t or norm(b["title_en"]) in used:
            continue
        book = {"title_en": b["title_en"], "title_fa": b.get("title_fa") or t.get("title_fa", ""), "author_en": b["author_en"],
                "author_fa": b.get("author_fa", ""), "wikipedia_title_en": b.get("wiki_en", ""),
                "wikipedia_title_fa": b.get("wiki_fa", ""), "book_type": b.get("book_type") or "novel"}
        scenes = [{"part": "open", "narration_fa": make_open(t["question"], open_line(book))}]
        for p_ in t["paras"]:
            scenes.append({"part": p_["part"], "narration_fa": p_["fa"], "setting_en": p_.get("setting", ""),
                           "action_en": p_.get("action", ""), "mood_en": p_.get("mood", ""),
                           "source_en": p_.get("action", ""), "characters_present": p_.get("who", [])})
        for sc in scenes:
            sc["spoken_fa"] = sc["narration_fa"]
            for k in ("characters_present", "setting_en", "action_en", "mood_en", "source_en"):
                sc.setdefault(k, [] if k == "characters_present" else "")
        text = "\n".join(p_.get("action", "") for p_ in t["paras"])
        src = {"text": text, "text_write": text, "en_words": len(text.split()), "title": b["title_en"],
               "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote((b.get("wiki_en") or b["title_en"]).replace(" ", "_")),
               "credit": "", "extra_urls": [], "gutenberg": False, "quotes": [], "angle": ""}
        print(f"Hand-written text used: {b['title_en']} (no Gemini writing).", flush=True)
        script = {"scenes": scenes, "characters": t["characters"], "era_en": t.get("era", ""), "polished": True,
                  "manual": True, "second_opinion": True, "analysis_done": True, "proofread": True, "hook": t["question"]}
        said = load_json(ROOT / "azim_names.json", {})            # how the voice says each English name
        latin = " ".join(sc["narration_fa"] for sc in scenes)
        script["names"] = {k: v for k, v in said.items() if re.search(rf"(?<![A-Za-z]){re.escape(k)}(?![A-Za-z])", latin)}
        yt = t.get("yt") or {}                                    # hand-written YouTube texts
        for key, name in (("title_q", "title_q"), ("desc", "yt_desc"), ("thumb", "yt_thumb")):
            if yt.get(key):
                script[name] = str(yt[key]).strip()
        trim_closing(script)                         # before the pictures are attached: they follow the final sentences
        manual_pictures(script, t)
        return book, src, script
    return None


def get_book_and_source(posted, rejected):
    """Next novel that has a usable Plot section on Wikipedia. A novel without one is rejected (never summarized from memory) and
    NEVER offered again in this run. When Wikipedia itself does not answer (rate limit, network) the book is NOT rejected: the
    run waits and tries the same book again, and stops without rejecting anything if Wikipedia stays silent."""
    tries = 60 if BOOKS_FILE.exists() else 6
    skip, silent = set(), 0
    for _ in range(tries):
        book = fix_author_fa(fix_title_fa(pick_book(posted, rejected, skip)))
        print("Book candidate:", book["title_en"], "|", book["book_type"], flush=True)
        if KIDS_FILTER and is_for_children(book):
            skip.add(book["title_en"])
            reject_book(rejected, book, "a children's book: YouTube may treat the video as made for kids (no comments, no personalised ads)")
            continue
        errors_before = WIKI_ERRORS["n"]
        src = fetch_source(book)
        if src and KIDS_FILTER and is_for_children(book, src):
            skip.add(book["title_en"])
            reject_book(rejected, book, "a children's book (by its Wikipedia introduction): YouTube may treat the video as made for kids")
            continue
        if src and PUBLIC_DOMAIN_ONLY:
            yr = first_publication_year(src)
            if yr and yr > PD_LAST_YEAR:
                skip.add(book["title_en"])
                reject_book(rejected, book, f"not public domain (published {yr}): the channel uses only books whose copyright has expired")
                continue
        if src:
            return book, src
        if WIKI_ERRORS["n"] > errors_before:
            silent += 1
            if silent >= 4:
                raise RuntimeError("Wikipedia does not answer now (too many requests). No book was rejected: the next run tries again.")
            print(f"Wikipedia did not answer (rate limit or network): '{book['title_en']}' is NOT rejected; waiting {90 * silent} s.", flush=True)
            time.sleep(90 * silent)
            continue
        skip.add(book["title_en"])
        reject_book(rejected, book, f"no usable Plot section on Wikipedia [{PLOT_MIN_WORDS}-{PLOT_MAX_WORDS}]")
    raise RuntimeError("Could not find a novel with a usable Plot section on Wikipedia")


CF_STATE_FILE = SAVE_DIR / "azim_cf_state.json"      # committed with azim_saved_pics: no code needed in the workflow


def cf_quota_finished_today():
    """Cloudflare's free quota resets at 00:00 UTC. When a run found it finished, the next runs of the SAME UTC day stop
    at once: they cannot draw anything, and they would only burn Gemini quota (script, voice) for nothing."""
    if os.environ.get("AZIM_IGNORE_CF_STATE"):
        return False
    st = load_json(CF_STATE_FILE, {})
    return isinstance(st, dict) and st.get("exhausted_utc_date") == datetime.now(timezone.utc).date().isoformat()


# ---- Daily neuron ledger (free, no request): the bot counts the Cloudflare neurons it spends in the current UTC day, so
# a run that starts when the free 10,000 neurons are (almost) finished stops at once - before it wastes any Gemini
# quota. The pictures already drawn stay saved, so a video can continue the next day. The real answer of Cloudflare
# (error 4006) stays the final truth; the ledger only avoids useless runs.
CF_LEDGER_FILE = SAVE_DIR / "azim_cf_ledger.json"
CF_DAILY_NEURONS = float(os.environ.get("AZIM_CF_DAILY") or 10000)
CF_MIN_START = float(os.environ.get("AZIM_CF_MIN_START") or 300)      # below this many neurons left, a run does not start


def _utc_today():
    return datetime.now(timezone.utc).date().isoformat()


def cf_ledger_used():
    st = load_json(CF_LEDGER_FILE, {})
    if isinstance(st, dict) and st.get("utc_date") == _utc_today():
        try:
            return float(st.get("neurons", 0))
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def cf_ledger_set(neurons):
    try:
        SAVE_DIR.mkdir(parents=True, exist_ok=True)
        save_json(CF_LEDGER_FILE, {"utc_date": _utc_today(), "neurons": round(float(neurons), 1)})
    except Exception as e:  # noqa: BLE001
        print(f"Neuron ledger not saved ({e}).", flush=True)


def cf_ledger_add(n):
    cf_ledger_set(cf_ledger_used() + n)


def cf_ledger_remaining():
    return CF_DAILY_NEURONS - cf_ledger_used()


_SHOT_LEAD = re.compile(r"^\s*((?:(?:low|high)[- ]angle|over[- ]the[- ]shoulder|side[- ]view|eye[- ]level)?[^.]*?\bshot\b[^.]*\.)", re.I)
_SHOT_FEET = re.compile(r"knees|full[- ]body|medium[- ]wide|\bwide\b|long shot|feet|head to", re.I)
WAIST_SHOT = "medium shot from the waist up with the place clearly visible behind"


def frame_guard(sc, chars=None):
    """Free fix in code: EVERY picture with a person (user decision, Dec 14, 2026: feet attached to the head, a tiny or missing body, legs shorter
    than the body and a huge head kept coming back in full-body pictures) is ALWAYS drawn from the waist up: the legs, the feet, the shoes and the
    crossed legs (the source of toes out of shoes, a hand in a shoe, a third leg, six legs for two bodies) are simply not in the picture.
    A picture whose main subject is a creature (it must be whole) keeps its own framing."""
    present = [n for n in (sc.get("characters_present") or []) if n]
    byname = {c.get("name"): c for c in (chars or []) if isinstance(c, dict)}
    humans = [n for n in present if not (byname.get(n) or {}).get("nonhuman")]
    others = [o for o in (sc.get("others") or []) if str(o).strip()]
    vis = str(sc.get("visual_en") or "")
    fight = bool(FIGHT_RX.search(vis + " " + str(sc.get("event_en") or "")))
    if sc.get("kind") in ("author", "book", "theme") or not vis:
        return sc
    if not (len(present) >= 2 or (fight and present) or ((humans or others) and not sc.get("creatures_en"))):
        return sc
    m = _SHOT_LEAD.match(vis)
    if m:
        lead = m.group(1)
        if not _SHOT_FEET.search(lead):
            return sc
        angle = re.match(r"\s*((?:low|high)[- ]angle|over[- ]the[- ]shoulder|side[- ]view)", lead, re.I)
        new = ((angle.group(1).capitalize() + " " if angle else "") + WAIST_SHOT + ". ").capitalize()
        sc["visual_en"] = new + vis[m.end():].lstrip()
    else:
        sc["visual_en"] = (WAIST_SHOT.capitalize() + ". " + vis).strip()
    sc["shot"] = WAIST_SHOT
    return sc


# Every error the user reported, with the guard that stops it and the automatic test of that guard (None = only the prompt / the picture judge
# guard it, no test is possible without a picture). A new error from the user is added HERE (and gets a test) before the bot is delivered.
KNOWN_ERRORS = (
    ("E01", "سبک تصاویر عوض می‌شود / تصویر شبیه عکس می‌شود", "تشخیص عکس‌گونه در کد + اثر انگشت سبک + داور + بازکشی", "سبک مداد"),
    ("E02", "در جملهٔ فرار از شکست عشقی شخصیت می‌دوید", "اصلاح فرار درونی در کد", None),
    ("E03", "شخصیت ناگهان کودک شد", "سن ثابت در برگهٔ شخصیت + داور", None),
    ("E04", "اسم فردریش یک جا فردریخ خوانده شد", "فهرست املای صدا برای اسم‌ها", None),
    ("E05", "تصویر چند شخصیت ایستاده بی‌ربط به داستان", "سقف دو نفر + تقسیم صحنه + داور", None),
    ("E06", "چکیده مبهم و نادقیق است", "قانون دقت در دستور نوشتن + بازبینی داستان", "قانون دقت"),
    ("E07", "قانون نخ تسبیح کم رعایت می‌شود", "آستانهٔ سخت‌گیرانه‌تر پیوند جمله‌ها", None),
    ("E08", "چند جمله پشت‌سرهم تکرار شد", "بازبینی تکرار", None),
    ("E09", "تصویر اتفاقات جزئیات کم دارد", "دستور جزئیات پیش‌زمینه / میانه / پس‌زمینه", None),
    ("E10", "تصویر شخصیت یا هیولایی که به داستان ربطی ندارد", "دروازهٔ هیولا در کد", "هیولای بی‌ربط"),
    ("E11", "چهرهٔ کاراکتر در چند جا عوض می‌شود", "تصویر مرجع هر شخصیت + داور", None),
    ("E12", "مدل مو یک بار صاف و یک بار فرفری", "مدل مو در برگهٔ شخصیت + مرجع", None),
    ("E13", "دو شخصیت چهره و لباس یکسان", "تمایز اجباری چهره و لباس در کد", None),
    ("E14", "چند شخصیت جای زخم یکسان روی صورت", "زخم فقط برای یک نفر", "زخم یکسان"),
    ("E15", "اسم‌ها بلند و چندتکه است", "کوتاه‌کردن اسم در متن و صدا", "اسم کوتاه"),
    ("E16", "سوزن در دست شخصیت برای «آزمایش و درد»", "دروازهٔ ابزار بی‌ربط در کد", "سوزن بی‌ربط"),
    ("E17", "سر شخصیت بزرگ‌تر از بدن است", "دستور اندام + داور", None),
    ("E18", "انگشت پا از کفش بیرون زده / دست داخل کفش", "قاب از کمر به بالا برای دو نفر + کفش بسته", "قاب کمر به بالا"),
    ("E19", "«نیروی امنیتی امپریال» به شکل هیولا کشیده شد", "دروازهٔ هیولا + یادداشت نیرو", "هیولای بی‌ربط"),
    ("E20", "در نبرد تن‌به‌تن سلاح‌ها درهم و نامتقارن است", "یادداشت نبرد ساده + قاب کمر به بالا", "نبرد ساده و طول دستور"),
    ("E21", "بسیاری از شخصیت‌ها بدون دست‌اند", "دستور دست + داور اندام", None),
    ("E22", "عنوان رمان Dune در توضیح ویدئو «تلماسه» ترجمه شده", "عنوان فارسی با اصل انگلیسی کنارش", None),
    ("E23", "«سایهٔ تعقیب‌کنندگان» به شکل هیولا کشیده شد", "دروازهٔ هیولا + یادداشت نیرو", "هیولای بی‌ربط"),
    ("E24", "بدن بدشکل / دو بدن کنار هم با ۶ پا", "قاب کمر به بالا + داور شمارش اندام + تصویر امن", "قاب کمر به بالا"),
    ("E25", "در جملهٔ رودخانه و قایق کوسه و ماهی در آسمان", "اصلاح رودخانه در کد", "رودخانه: بدون کوسه و ماهی"),
    ("E26", "سبک عکس‌گونه دوباره برگشت", "آستانهٔ سخت‌گیرانهٔ تشخیص عکس", "سبک مداد"),
    ("E27", "سبک تصاویر عوض می‌شود و نقاشی کم‌کیفیت/سطح پایین است", "واژه‌های سبک «نقاشی تمام‌شده، خط تمیز، هاشور ریز» + داور + بازکشی", "سبک نهایی‌شده"),
    ("E28", "تصویر اتاق خالی / منظرهٔ خالی / میز وسط اتاق در حالی که اتفاقی در جریان است", "دروازهٔ تصویر خالی + قانون برنامه + داور + تصویر امنِ همان رویداد (نه مکان خالی)", "تصویر خالی"),
    ("E29", "چکیده مبهم است و مخاطب سردرگم می‌شود", "قانون «نخ تسبیح و وضوح» در دستور نوشتن + آستانهٔ سخت‌گیرانهٔ ۸۰٪ پیوند جمله‌ها", "قانون نخ تسبیح"),
    ("E30", "اختاپوس غول‌پیکر به شکل کوسه کشیده شد", "فهرست موجودات + دروازهٔ گونه (کوسه→اختاپوس) + داور", "اختاپوس نه کوسه"),
    ("E31", "حیوان خطرناکِ داستان (سگ) به شکل هیولا کشیده شد", "دروازهٔ حیوان واقعی داستان + فهرست موجودات + داور", "سگ نه هیولا"),
    ("E32", "تصویر بچه‌ها به اشتباه بزرگسال کشیده شد", "یادداشت «بچهٔ کوچک» در پرامپت + داور سن", "بچه کوچک"),
    ("E33", "تصویری فقط شامل اسم شخص روی یک تکه چوب", "حذف تابلو/چوب نوشته‌دار در کد + قانون برنامه + داور", "اسم روی چوب"),
    ("E34", "کاراکتر با لباس نظامی و کلاه غواصی", "حذف تجهیزات غواصی جز در جملهٔ غواصی + داور", "کلاه غواصی"),
    ("E35", "بدن شخصی در آغوش کسی دو پای اضافه روی زمین داشت", "یادداشت «بدن در آغوش» + داور اندام", "بدن در آغوش"),
    ("E36", "ابعاد کاراکتر از کشتی بزرگ‌تر بود", "یادداشت مقیاس کشتی + داور تناسب", "مقیاس کشتی"),
    ("E37", "بدن شخص داخل سکان کشتی کشیده شد", "یادداشت سکان + داور اندام", "سکان کشتی"),
    ("E38", "شخص روی مبل یک پا داشت", "یادداشت «نشسته دو پا دارد» + داور اندام", "نشسته دو پا"),
    ("E39", "در هر جملهٔ دریا/قایق کوسهٔ حمله‌کننده و ماهی در آسمان", "ریشه: رویدادهای «پیرمرد و دریا» فقط در داستان ماهیگیری و کوسه فقط وقتی جمله کوسه دارد", "ریشهٔ کوسه"),
    ("E40", "کاراکتر روی دریا ایستاده بود", "اصلاح دریا در کد (روی قایق/عرشه)", "ایستادن روی دریا"),
    ("E41", "«خدمتکار» خدمکار و «هند» با فتحه خوانده شد", "فهرست اجباری اعراب صدا", "تلفظ خدمتکار و هند"),
    ("E42", "رویدادهای مهم با تصویر بی‌ربط و کم‌کیفیت", "رویداد مهم اول + داور «نقطهٔ اوج» + بازکشی (۴۰٪) + تصویر امن ساده", None),
    ("E43", "جذابیت شخصیت‌ها پایین است", "قانون «شخصیت جذاب» در برگهٔ شخصیت + واژه‌های سبک", "سبک نهایی‌شده"),
    ("E44", "انتهای دستور تصویر (سبک و محیط) با تصویر مرجع بریده می‌شد و سبک عوض می‌شد", "کوتاه‌کردن قانون‌های کم‌اهمیت تا ۱۸۸۰ نویسه؛ سبک و محیط هرگز بریده نمی‌شود", "پایان دستور تصویر"),
    # ---- Dec 6, 2026 (second message)
    ("E45", "نام کتاب در ابتدای ویدئو ترجمه نشده بود", "جملهٔ افتتاحیه با عنوان فارسی + عنوان اصلی + عنوان فارسی روی جلد (حتی برای فیلمنامهٔ ذخیره‌شده)", "ترجمهٔ عنوان در ابتدا"),
    ("E46", "«آذرخش» اذرخش خوانده شد", "فهرست اجباری اعراب صدا (آذَرَخْش)", "تلفظ آذرخش"),
    ("E47", "چهرهٔ شخصیت از پیرمرد به پیرزن تغییر کرد (جنسیت/سن عوض شد)", "کلمات ثابت جنسیت و سن در برگهٔ شخصیت و برچسب چهره در هر دستور تصویر", "قفل جنسیت و سن"),
    ("E48", "هیولا مثل انسان لباس داشت", "حذف لباس از برگهٔ هیولا و از فهرست موجودات + یادداشت «هیولا برهنه و با پوست خودش»", "هیولا بدون لباس"),
    ("E49", "شکارچی بومی به‌صورت کودک کشیده شد و شبیه شکارچی نبود", "یادداشت «شکارچی مرد بزرگسال قوی با تیر و کمان یا نیزه» + حذف واژهٔ کودک", "شکارچی بزرگسال"),
    ("E50", "جوان به اشتباه کودک کشیده شد", "یادداشت «جوان = بزرگسال با قد و صورت بزرگسال» برای سنین ۱۷ تا ۳۲", "جوان بزرگسال"),
    ("E51", "چند جمله دربارهٔ سه نفر بود ولی فقط دو نفر در تصویر بود", "اگر جمله «سه نفر / هر سه» بگوید یا سه نام بیاید، سقف چهره‌ها سه می‌شود وگرنه دو + نوبتی‌شدن تصویرها", "سه نفر در تصویر"),
    ("E52", "یک تصویر برای چند جملهٔ پشت‌سرهم و جایی یک تصویر برای یک جمله", "تعداد جمله در هر تصویر از اهمیت رویداد: اوج حداکثر ۲ جمله، معمولی ۳، سبک ۴", "جمله به‌ازای تصویر"),
    ("E53", "مسیر رود ادامه یافت و حرفی از قایق نبود ولی قایق کشیده شد", "حذف قایق/کشتی/کرجی از تصویر وقتی جمله و بند آن اسمی از قایق نمی‌آورند", "قایق بی‌ذکر"),
    ("E54", "میز بدون پایه کشیده شد", "یادداشت «هر میز، صندلی و تخت روی پایهٔ دیدنی»", "پایهٔ میز"),
    ("E55", "نفر سوم ابتدای داستان بدون تصویر بود و چهره‌های مختلف گرفت", "تصویر مرجع هر شخصیت؛ اگر نشد یک بار دیگر با بذر دیگر", "مرجع دوباره"),
    ("E56", "از سه نفر داخل تصویر دو نفر دقیقاً شبیه هم بودند", "تمایز اجباری چهره/مو/لباس در کد + داور (همان E13)", None),
    ("E57", "تصاویر بی‌ربط (منظرهٔ خالی، میز وسط اتاق) در حالی که اتفاقی در جریان است", "همان E28 + تصویر امنِ همان رویداد", "تصویر خالی"),
    ("E58", "کیفیت نقاشی پایین و کاراکترها جذاب نیستند", "همان E27/E43 (سبک نهایی‌شده، داور، بازکشی)؛ مدل ۹B کلودفلر در سهمیهٔ رایگان جا نمی‌شود", "سبک نهایی‌شده"),
    ("E59", "«بگریزد» به‌اشتباه «بگزیرد» خوانده شد", "فهرست تلفظ اجباری: بِگْریز", "تلفظ بگریزد"),
    ("E60", "«ویرانگر» به‌اشتباه «ویرنگار» خوانده شد", "فهرست تلفظ اجباری: ویرانْگَر", "تلفظ ویرانگر"),
    ("E61", "«کلنل» با ل ساکن خوانده شد (باید ل با ضمه: کُلُنِل)", "فهرست تلفظ اجباری: کُلُنِل", "تلفظ کلنل"),
    ("E62", "صدا جلوتر از متن رفت، بعد برگشت و متن عقب‌مانده را دوباره خواند", "بررسی گوش‌دادن به صدای هر بند: جملهٔ تکراری، اضافه یا جابه‌جا شمرده می‌شود و بند دوباره خوانده می‌شود", "بررسی صدای تکراری"),
    ("E63", "تصاویر جمع‌بندی به داستان ربطی نداشت", "هر تصویر جمع‌بندی یک اتفاق واقعی از قلب داستان است (wrap_must_draw_event_en)", "رویداد جمع‌بندی"),
    ("E64", "پاها کوتاه‌تر از بدن کشیده شد", "دستور پای بلند در پرامپت + داور (سقف نمره) + حافظهٔ خطا", "پای بلند"),
    ("E65", "اتفاقات مهم با تصویر کم‌جزئیات و بی‌ربط", "heart_event: شرح ۱۴۰ تا ۱۷۰ کلمه‌ای برای اتفاق مهم + نمرهٔ سخت داور برای تصویر بی‌ربط", "جزئیات اتفاق مهم"),
    ("E66", "چهرهٔ کاراکتر در چند جا عوض شد", "تصویر مرجع هر کاراکتر + سقف نمرهٔ ۴ در داور برای چهرهٔ متفاوت از مرجع", "تغییر چهره در داور"),
    ("E67", "چند شخصیت ایستاده بی‌ربط به اتفاق", "همان E05 + سقف نمرهٔ ۳ در داور", None),
    ("E68", "کیفیت نقاشی پایین و کاراکترها جذاب نیستند (دوباره)", "همان E58 + سقف نمرهٔ ۴ در داور برای نقاشی خام یا بی‌جذابیت", "کیفیت در داور"),
    ("E69", "خلاصهٔ داستان کیفیت پایین دارد", "هر اتفاق: چه کسی، چه شد، چرا، چه نتیجه‌ای؛ زنجیرهٔ بی‌شکاف (دستور نوشتن)", "زنجیرهٔ خلاصه"),
    # ---- Dec 14, 2026 (Peter Pan video: huge head, tiny body, legs attached to the head)
    ("E70", "اتفاقات مهم با تصویر کم‌جزئیات، بی‌ربط و کم‌کیفیت (دوباره)", "همان E65 + داور سخت‌گیر برای تصویر بی‌ربط و کم‌جزئیات", "جزئیات اتفاق مهم"),
    ("E71", "چهرهٔ کاراکتر در چند جا عوض شد (دوباره)", "همان E66: تصویر مرجع + سقف نمرهٔ ۴ برای چهرهٔ متفاوت", "تغییر چهره در داور"),
    ("E72", "«برانگیزد»: ز باید فتحه داشته باشد ولی ساکن خوانده شد", "فهرست تلفظ اجباری: بَرانگیزَد", "تلفظ برانگیزد"),
    ("E73", "کیفیت نقاشی پایین و کاراکترها جذاب نیستند (دوباره)", "سبک نیمه‌واقع‌گرای ظریف با نسبت‌های طبیعی و بدون کاریکاتور + داور", "سبک بدون کاریکاتور"),
    ("E74", "تمساح در آب دو بدن و یک سر داشت", "یادداشت «هر موجود یک بار، کامل: یک سر، یک بدن، یک دم» + داور آناتومی موجود", "بدن موجود"),
    ("E75", "شخصیت‌ها روی امواج راه می‌رفتند", "در هر تصویر آبی (نه فقط دریا): یادداشت + جایگزینی جمله + داور", "راه رفتن روی آب"),
    ("E76", "پا به سر چسبیده بود، بدن خیلی کوتاه یا بدون بدن، سر بزرگ‌تر از بدن، پاها کوتاه‌تر از بدن (خیلی تکرار می‌شود)", "ریشه‌ای: همهٔ تصاویر دارای آدم کمر به بالا کشیده می‌شوند (پا و کفش اصلاً کشیده نمی‌شود) + آناتومی کمر به بالا + داور سر بزرگ/کاریکاتور", "قاب کمر به بالا برای یک نفر"),
    ("E77", "جملهٔ «این کتاب را … نوشت» سه بار در ویدئو آمد", "نام نویسنده فقط یک بار در جملهٔ عنوان؛ کد جملهٔ نویسنده را در جاهای دیگر حذف می‌کند + دستور نوشتن", "جملهٔ نویسنده"),
    ("E78", "سرعت راوی جایی خیلی تند و جایی خیلی کند است", "اصلاح کم سرعت (۰٫۹۳ تا ۱٫۰۷) بر پایهٔ زمان گفتار", "یکنواختی سرعت"),
    ("E79", "ویزارد (جادوگر شهر اوز) در ابتدا معرفی نشد و بیننده تا آخر سردرگم ماند", "قانون «چه کسی کیست» برای همهٔ شخصیت‌ها (حتی اگر فقط از او حرف زده شود) + کلید unexplained در آزمون بیننده + فهرست نقش‌ها گسترده شد", "معرفی شخصیت"),
    ("E80", "یک شخصیت دو بار در کنار خودش کشیده شد", "نام تکراری در فهرست حاضران حذف می‌شود + داور «همان شخص دو بار»", "شخصیت یک بار"),
    ("E81", "تصاویر جمع‌بندی به داستان ربطی نداشت (دوباره)", "همان E63 (رویداد واقعی داستان) + داور: آدم ایستاده رو به بیننده نمرهٔ پایین", "رویداد جمع‌بندی"),
    ("E82", "خلاصهٔ داستان کیفیت پایین دارد (دوباره)", "همان E69 + بررسی شخصیت‌های توضیح‌داده‌نشده در آزمون بیننده", "زنجیرهٔ خلاصه"),
    ("E83", "فونت وزیرمتن (زیرنویس) دانلود می‌شد ولی به‌خاطر خطای «همان فایل» کنار گذاشته می‌شد و زیرنویس با DejaVu ساخته می‌شد", "کپی فونت وقتی مبدأ و مقصد یکی است انجام نمی‌شود؛ لاگ باید «Subtitle font: Vazirmatn» بنویسد", "فونت زیرنویس"),
    ("E84", "کتاب مشهور (پینوکیو) به‌خاطر یک بار کوتاه‌شدن صدا برای همیشه رد شد", "رد «خیلی کوتاه» فقط بعد از دو بار شکست دائمی است؛ بار اول دوباره امتحان می‌شود", "رد نرم کتاب"),
    ("E85", "اجرای زمان‌بندی‌شدهٔ گیت‌هاب روزی یک بار و دیر می‌آید و ویدئو ساعت ۸ و ۱۵ منتشر نمی‌شود", "ساعت‌های پشتیبان در workflow + نگهبان: هفته‌ای ۳ ویدئو (شنبه، دوشنبه، چهارشنبه)، روزی حداکثر یکی (اجرای دستی هیچ‌وقت مسدود نمی‌شود)", "نگهبان زمان‌بندی"),
    ("E86", "سهمیهٔ روزانهٔ مدل‌های قوی Gemini در ویدیوی اول (حتی با کارهای طراحی انگلیسی) تمام می‌شد و ویدیوی دوم متن فارسی را با مدل سبک می‌نوشت", "طراحی مکان‌ها/نویسنده/تنوع و برنامهٔ تصاویر اول به مدل سبک می‌رود؛ مدل قوی برای متن فارسی، ستون فقرات و درگاه داستان می‌ماند؛ مصرف هر مرحله در خلاصهٔ اجرا ثبت می‌شود", "سهمیهٔ مدل قوی"),
    ("E87", "شخصیت سه پا داشت (کنار اسب/حیوان)", "شخصیت کنار حیوان هم از کمر به بالا کشیده می‌شود + قانون دو پا + داور", "سه پا و حیوان"),
    ("E88", "چهرهٔ شخصیت با چهرهٔ اسبِ کنارش درهم می‌رفت", "آدم و حیوان دو پیکر جدا با فاصله، هرکدام سر خودش + داور", "چهرهٔ اسب جدا"),
    ("E89", "چهرهٔ شخصیت در طول داستان عوض می‌شود (دوباره)", "همان E11/E12: تصویر مرجع + داور چهره", None),
    ("E90", "اتفاق‌های مهم و نقطه‌عطف‌ها تصویر درست ندارند (شخصیت اصلی کنار آدمی بی‌ربط به اتفاق)", "پرچم heart_event تا دستور نقاشی می‌رود + یادداشت «لحظهٔ کلیدی» + قانون ۲۵ بازبینی طرح + داور", "اتفاق مهم تا نقاشی"),
    ("E91", "فونت زیرنویس و نوشتهٔ Samurai Reader گوشهٔ ویدئو یک شماره بزرگ‌تر شود", "زیرنویس ۱۳→۱۴ و نوشتهٔ گوشه ۹→۱۰", "اندازهٔ زیرنویس"),
    ("E92", "سوال اول داستان: جملهٔ «می‌خواهیم به چرایی این سوال برسیم که:» + مکث + سوال + مکث", "سوال اولِ ویدیو است (قبل از نام کتاب)؛ جملهٔ ثابت HOOK_INTRO + مکث وسط و آخر در صدا", "سوال اول با مکث"),
    ("E93", "سه جادوگر در تصویر عیناً شبیه هم بودند", "هر عضو گروه هم‌نوع سن، چهره، مو و لباس جدا می‌گیرد + قانون ۲۶ + داور", "گروه متمایز"),
    ("E94", "متن زیرنویس از راوی عقب می‌ماند و ناگهان تند می‌رود تا برسد", "زمان زیرنویس روی زمان گفتار (بدون مکث‌ها)", "هم‌زمانی زیرنویس"),
    ("E95", "در صحنهٔ مبارزه و جنگ سلاح‌ها درهم و دفرمه‌اند", "دو جنگجوی بزرگ جدا از هم با یک سلاح سالم که هرگز هم را قطع نمی‌کنند، بقیه سایه‌های ریز + واژه‌های جنگ بیشتر", "نبرد بدون سلاح درهم"),
    ("E96", "تصویر اتفاق مهم دقیقاً خودِ اتفاق را نشان نمی‌داد", "کارت اتفاق (چه کسی، چه کاری، با چه کسی/چیزی، شیء، مکان، نتیجهٔ دیدنی) در همان تماس طراحی ساخته و عیناً به دستور نقاشی می‌رود", "کارت اتفاق"),
    ("E97", "اتفاق مهم فقط یک یا دو بار کشیده می‌شد و نسخهٔ بد می‌ماند", "تا سه نسخه (تا وقتی دفتر Cloudflare اجازه دهد) و یک تماس داور با کارت", "سه نسخهٔ اتفاق مهم"),
    ("E98", "عنصری از اتفاق در بهترین تصویر کم بود", "بازکشی هدفمند با همان عنصر در ابتدای دستور (حداکثر ۳ بار در هر ویدیو، نگه‌داشتن فقط اگر بهتر باشد)", "بازکشی هدفمند"),
    ("E99", "علت و نتیجهٔ اتفاق در یک تصویر چپانده می‌شد", "تصویر لحظهٔ تعیین‌کننده است و نتیجه به تصویر بعدی می‌رود (قانون در دستور طراحی)", "علت و نتیجه جدا"),
    ("E100", "اتفاق مهم با سهمیهٔ کم همان روز فقط یک نسخهٔ ضعیف می‌گرفت", "اگر نورون رایگان امروز کم بود، ربات منتظر سهمیهٔ روز بعد می‌ماند (تصاویر ذخیره‌شده می‌مانند) تا اتفاق مهم نسخهٔ کامل بگیرد", "انتظار سهمیه برای اتفاق مهم"),
    ("E101", "همان ضعف تصویر اتفاق مهم برای یک نوع اتفاق (مرگ، نبرد، کشف...) پشت‌سرهم تکرار می‌شد", "حافظهٔ موفقیت: نوع اتفاق و عنصر کم‌شده ثبت و یادآور مثبت به دستور بعدی همان نوع داده می‌شود (بدون تماس اضافه)", "حافظهٔ اتفاق مهم"),
    ("E116", "سال ۱۶۰۵ «شانزده و پنج» گفته و نوشته شد", "کد عدد سال را «هزار و ششصد و پنج» می‌کند", "سال با صفر"),
    ("E117", "صدا در ثانیهٔ ۱۲ تا ۱۵ قطع شد", "برش مکثِ سوال فقط داخل سکوت واقعی و مکث حدود ۱ ثانیه", "مکث یک ثانیه"),
    ("E118", "یکی از دختران چهرهٔ مردانه داشت", "واژه‌های مردانه (clean-shaven و ریش) از شخصیت زن حذف می‌شود", "چهرهٔ زنانه"),
    ("E119", "دو خواهر کاملاً شبیه هم بودند", "یادداشت «دو زن کاملاً متفاوت» در دستور تصویر", None),
    ("E120", "عبارت نامفهوم «در کند و بند انداخت»", "جایگزینی با عبارت ساده + قانون واژهٔ روزمره", "واژهٔ ساده"),
    ("E121", "صحنهٔ نبرد: سلاح‌های درهم و چهار دست", "فقط یک سلاح در تصویر، دو نفر دور از هم", "یک سلاح"),
    ("E122", "«ادگار» «ادگر» خوانده شد", "املای ثابت اِدگار و اِدموند", "نام ادگار"),
    ("E123", "تصویر شخصیت دیگری به‌جای شخصیتِ جمله (ادموند و ادگار هنگام داستان دختران)", "شخصیت فرعی با شخصیت اصلی عوض نمی‌شود + فهرست ۸ شخصیت", "بدون جانشین"),
    ("E124", "تصویر از راوی عقب می‌ماند و تصویر لبخند رو به بیننده", "زمان تعویض تصویر روی زمان گفتار + تصویر جایگزین مشغول رویداد", "زمان تصویر"),
    ("E125", "صدا واقعاً وسط ویدئو قطع شد", "سکوت بلند داخل پاراگراف کشف و همان پاراگراف دوباره خوانده می‌شود", "سوراخ صدا"),
    ("E126", "از سهمیهٔ رایگان Gemini و Cloudflare بیشترین استفاده شود", "سهمیهٔ باقی‌مانده صرف نسخهٔ بهتر تصویرهای ضعیف و بازخوانی صدا می‌شود", "سهمیهٔ مانده"),
    ("E102", "زیرنویس و «Samurai Reader» هنوز کوچک بود", "زیرنویس ۱۷ و گوشه ۱۲", "اندازهٔ زیرنویس"),
    ("E103", "متن از راوی عقب می‌افتاد (دوباره)", "زمان زیرنویس از روی زمان گفتار بدون مکث‌ها", "هم‌زمانی زیرنویس"),
    ("E104", "فرماندهٔ سیاه‌پوست سفیدپوست کشیده شد", "رنگ پوست از متن منبع", "پوست فرمانده"),
    ("E105", "نگارش فارسی ضعیف و جای نادرست کلمهٔ انگلیسی", "ویراستاری آخر؛ نام مکان فارسی", "ویراستاری فارسی"),
    ("E106", "قاتل هنگام کشتن لبخند داشت", "حذف لبخند در صحنهٔ تلخ", "قاتل بدون لبخند"),
    ("E107", "سرعت راوی تغییر می‌کرد", "اصلاح سرعت فقط کم و بر پایهٔ زمان گفتار", None),
    ("E108", "گردنبند و زنجیر ساعت تغییر و جابه‌جا می‌شد", "حذف، مگر در داستان باشد", "بدون گردنبند و ساعت"),
    ("E109", "اتفاقات مهم دقیق گفته نمی‌شد", "۳ تا ۶ جمله برای اتفاق مهم", "رویداد مهم دقیق"),
    ("E110", "سوال اول کوتاه و مکث کم", "سوال دست‌کم دو جمله و مکث دو ثانیه", "سوال دو جمله‌ای و مکث"),
    ("E111", "بخش پایانی حدود ۳۰ درصد ویدئو بود", "حداکثر ۱۰ درصد", "پایان کوتاه"),
    ("E112", "متن شخصی کاربر با صدای دیگر و خراب خوانده شد", "با همان صدای ویدئو و کلمه‌به‌کلمه", "متن شخصی با همان صدا"),
    ("E113", "نقطه و دونقطهٔ زیرنویس سمت اشتباه می‌افتاد", "هر خط زیرنویس راست‌به‌چپ", "نقطه سمت درست"),
    ("E114", "کتاب مشهور (شاه لیر) به‌خاطر کوتاه بودن صدا همان بار اول برای همیشه رد شد", "بار اول دوباره امتحان می‌شود؛ با صدای پشتیبان متن نگه داشته می‌شود تا صدای Gemini بخواند", "صدای کوتاه کتاب را رد نمی‌کند"),
    ("E115", "خلاصه مبهم و بی‌ربط ماند چون اصلاح خودکار آن هر بار رد می‌شد", "اگر کلمهٔ «جمع‌بندی» حذف شده باشد، پیش از اصلاح برگردانده می‌شود", "اصلاح خلاصه رد نمی‌شود"),
    ("E127", "دستور تصویر از ۱۹۰۰ حرف بلندتر بود و آخرش بریده می‌شد", "دستور کوتاه و مرتب: اتفاق، آدم‌ها، مکان، قاب، سبک", "دستور تصویر کوتاه"),
    ("E128", "کتاب رد شد چون بلندکردن متن کوتاه همهٔ جمله‌ها را به خاطر اسم‌های انگلیسیِ خود متن دور می‌ریخت", "فقط کلمهٔ انگلیسی یا عدد تازه رد می‌شود؛ کف طول متن ۱۰۸۰ کلمه", "بلندکردن متن با اسم انگلیسی"),
    ("E129", "متنِ بدون تغییر چند بار دوباره خوانده شد و سهمیهٔ صدای Gemini تمام شد", "اگر متن عوض نشد، دوباره خوانده نمی‌شود", "صدای تکراری"),
    ("E130", "با تمام‌شدن سهمیهٔ صدای اصلی، ویدیو با صدای پشتیبان ساخته شد و اسم‌های انگلیسی با تلفظ فارسی خوانده شد", "ربات تا تازه‌شدن سهمیه صبر می‌کند", "صبر برای صدای اصلی"),
    ("E131", "صدا قطع و وصل و رباتی بود و تلفظ و مکث‌ها غلط بود (صدای پشتیبان)", "هیچ ویدیویی با صدای پشتیبان منتشر نمی‌شود؛ تا صدای اصلی آماده شود صبر می‌کند", "بدون صدای پشتیبان"),
    ("E132", "نگارش متن اشتباه بود: کلمهٔ چسبیده به اسم انگلیسی، دو املای یک اسم، جمله‌های ضعیف و تکراری، نبودن نام فارسی کتاب", "ویرایش نهایی کل متن فقط با مدل قوی + اصلاح فاصله با کد + نام فارسی کتاب؛ بدون ویرایش منتشر نمی‌شود", "ویرایش نهایی قوی"),
    ("E133", "نمایشنامه یا حماسه «رمان» نامیده شد", "نوع اثر (نمایشنامه، حماسه، منظومه) درست نوشته می‌شود", "نام نوع اثر"),
    ("E134", "مکث سوال اول ۲ ثانیه بود؛ باید ۱ ثانیه باشد (همهٔ ویدیوها)", "HOOK_PAUSE_MID و HOOK_PAUSE_END = ۰٫۸ (حدود ۱ ثانیه با مکث طبیعی)", "مکث یک ثانیه"),
    ("E135", "جمله‌ای دو بار خوانده شد، جمله‌ای جا افتاد و راوی از متن عقب یا جلو شد", "مرز هر بند با گوش‌دادن تأیید و جابه‌جا می‌شود؛ اگر تأیید نشد هر دو بند جدا خوانده می‌شوند یا ویدیو صبر می‌کند", "مرز بندها"),
    ("E136", "سرعت راوی متغیر و جایی خیلی کند بود", "هیچ بندی کندتر نمی‌شود؛ فقط بند کند تا ۱٫۱ تند می‌شود", "یکنواختی سرعت"),
    ("E137", "تلفظ غلط: خِرَد، تِروا، اَشک‌هایش، دُم، زِه، بِه دَر", "اعراب این واژه‌ها در azim_pronunciation.json (فقط متنِ صدا)", "تلفظ ۲۹ دسامبر"),
    ("E138", "تصویر: جوان به شکل کودک، عمل روی عضو اشتباه، ۳ دست یا ۴ پا، تغییر چهره پیش از رسیدن داستان", "معیارهای تازهٔ داور تصویر", "داور تصویر ۲۹ دسامبر"),
)


def run_self_tests():
    """Free guard against REPEATED errors (no network, no quota): at the start of every run the fixes for the known recurring mistakes are tried on
    small samples. If a later edit of this file breaks one of them, the run summary says so at once (the run itself continues)."""
    bad, n, res = [], [0], {}

    def check(name, ok):
        n[0] += 1
        res[name] = bool(ok)
        if not ok:
            bad.append(name)

    try:
        txt = lambda sc, ks=("visual_en", "event_en"): " ".join(str(sc.get(k_) or "") for k_ in ks) + " " + " ".join(map(str, sc.get("creatures_en") or []))
        beat = "آنها با قایق از رودخانه گذشتند"
        sc = river_fix({"visual_en": "Medium-wide shot. A shark attacks the boat on the sea. Two men row a boat while fish fly in the sky.",
                        "event_en": "a shark lunges at the boat", "creatures_en": ["a gray shark"], "must_show": ["boat"]}, beat)
        check("رودخانه: بدون کوسه و ماهی", not re.search(r"shark|fish", txt(sc), re.I) and not at_sea(beat))
        sc = monster_gate({"visual_en": "Soldiers chase him. A shadowy monster looms behind them.", "event_en": "a monster chases him",
                           "creatures_en": ["a huge monster"], "must_show": [], "characters_present": []}, "سایه تعقیب‌کنندگان او را دنبال کرد", [])
        check("هیولای بی‌ربط", not re.search(r"monster", txt(sc), re.I))
        sc = prop_fix({"visual_en": "A man holds a needle over a table in the lab.", "event_en": "an experiment with a needle"}, "آزمایش و درد سوزناک")
        check("سوزن بی‌ربط", "needle" not in txt(sc).lower())
        d = shorten_names({"characters": [{"name": "Paul Atreides"}, {"name": "Lady Jessica"}],
                           "scenes": [{"narration_fa": "Paul Atreides با Lady Jessica فرار کرد.", "spoken_fa": ""}]}, {"title_en": "Dune", "author_en": "Frank Herbert"})
        check("اسم کوتاه", d["scenes"][0]["narration_fa"] == "Paul با Jessica فرار کرد.")
        ch = unique_scars([{"name": "A", "look_en": "a man with a thin scar on his cheek"}, {"name": "B", "look_en": "a man with a scar on his cheek, blond"}])
        check("زخم یکسان", "scar" not in ch[1]["look_en"].lower() and "scar" in ch[0]["look_en"].lower())
        check("کفش بسته و دست", "closed shoe" in ANATOMY and "end of the arms" in ANATOMY)
        chars = [{"name": "Paul", "look_en": "tall boy with black hair", "tag_en": "tall boy", "age": 16, "key_en": "tall boy with black hair"},
                 {"name": "Duncan", "look_en": "strong man blond", "tag_en": "strong blond man", "age": 40, "key_en": "strong blond man"}]
        out = build_prompt(FIXED_STYLE, chars, {"visual_en": "Medium-wide shot. Two men fight with swords in a stone hall.", "event_en": "Paul fights Duncan",
                                                "characters_present": ["Paul", "Duncan"], "era_en": "far future desert planet", "kind": "event", "must_show": []})
        check("نبرد ساده و طول دستور", len(out) <= 1850 and "Fight drawn simply" in out or "Two fighters apart" in out)
        check("سبک مداد", "never a photograph" in CLEAN)
        check("قانون دقت", "ACCURACY RULE" in TONE_RULES)
        fg = frame_guard({"visual_en": "Medium-wide shot from head to knees. Two men stand close and talk.", "characters_present": ["A", "B"], "kind": "event"})
        check("قاب کمر به بالا", fg["visual_en"].lower().startswith("medium shot from the waist up") and "knees" not in fg["visual_en"].split(".")[0].lower())
        check("حافظهٔ خطا", "invented" in classify_errors("a needle that the narration does not name") and "bodies" in classify_errors("six legs"))
        sp = safe_place_prompt({"setting_en": "A man stands in a stone hall with tall windows and a long table.", "visual_en": "x", "must_show": ["a man", "an old iron key"], "era_en": "medieval Europe"})
        check("تصویر امن بدون آدم", not re.search(r"\b(?:man|woman|people|person)\b", sp.split("Setting:")[0].split("without any person or animal")[1], re.I) and "iron key" in sp)
        check("حافظهٔ خطا", classify_errors("a third hand and a big head") == ["hands", "head"] and error_hints_text({"hands": 5, "head": 1}).startswith("Take extra care: every hand"))
        # ---- Dec 6, 2026: the new recurring errors
        _cp = compact_prompt(chars, {"event_en": "Paul hands Duncan a letter " * 3, "location": "stone_hall", "characters_present": ["Paul", "Duncan"],
                                     "roles": {"Paul": "very long words " * 60}, "sea_en": "sea " * 300, "emotion_en": "sad " * 200}, ["Paul", "Duncan"], "the letter " * 200)
        check("دستور تصویر کوتاه", len(_cp) + len(PLACE_NOTE) + 1 <= 1900 and "stone_hall" not in _cp and "graphite pencil" in _cp)
        import inspect
        _old_src = SRC_LOWER.get("t", "")
        try:
            SRC_LOWER["t"] = "a story about a boy, a dog and a ship"
            sc = new_guards({"visual_en": "A giant shark rises from the sea and wraps a ship.", "event_en": "a shark attacks the ship", "kind": "event",
                             "characters_present": [], "others": [], "creatures_en": ["a giant shark"], "must_show": ["a shark"]},
                            "اختاپوس غول‌پیکر به کشتی حمله کرد", [])
            check("اختاپوس نه کوسه", "shark" not in txt(sc).lower() and "octopus" in txt(sc).lower() and "OCTOPUS" in sc.get("guard_en", ""))
            dog = [{"name": "Rex", "nonhuman": True, "species_en": "dog", "look_en": "a large black dog", "key_en": "black dog"}]
            sc = new_guards({"visual_en": "A dangerous monster growls at the boy in the yard.", "event_en": "a monster growls", "kind": "event",
                             "characters_present": ["Rex"], "others": [], "creatures_en": ["a huge monster"], "must_show": ["a monster"]},
                            "حیوان خطرناک به پسر نزدیک شد", dog)
            check("سگ نه هیولا", "monster" not in txt(sc).lower() and "real dog" in txt(sc).lower() and "never a monster" in sc.get("guard_en", ""))
            sc = new_guards({"visual_en": "Children play in a yard.", "event_en": "play", "kind": "event", "characters_present": [], "others": ["two children"]},
                            "بچه‌ها در حیاط بازی می‌کردند", [])
            check("بچه کوچک", "small kids" in sc.get("guard_en", ""))
            sc = new_guards({"visual_en": "The captain stands on the ship.", "event_en": "x", "kind": "event", "characters_present": ["Cap"], "others": []},
                            "ناخدا پشت سکان کشتی ایستاد", [])
            check("مقیاس کشتی", "far bigger than the people" in sc.get("guard_en", ""))
            check("سکان کشتی", "never inside it" in sc.get("guard_en", ""))
            sc = new_guards({"visual_en": "A man sits on a sofa.", "event_en": "x", "kind": "event", "characters_present": ["A"], "others": []}, "او روی مبل نشست", [])
            check("نشسته دو پا", "two legs" in sc.get("guard_en", ""))
            sc = new_guards({"visual_en": "A man carries a woman in his arms.", "event_en": "x", "kind": "event", "characters_present": ["A", "B"], "others": []}, "او را در آغوش گرفت", [])
            check("بدن در آغوش", "no other legs" in sc.get("guard_en", ""))
            sc = new_guards({"visual_en": "A soldier in a gray uniform with a diving helmet stands guard.", "event_en": "a soldier stands", "kind": "event",
                             "characters_present": ["S"], "others": [], "must_show": ["a brass helmet"]}, "سرباز نگهبانی می‌داد", [])
            check("کلاه غواصی", "helmet" not in txt(sc).lower() or "diving" not in txt(sc).lower())
            sc = new_guards({"visual_en": "A wooden sign with the name Marta written on it hangs on a post.", "event_en": "x", "kind": "event",
                             "characters_present": [], "others": [], "must_show": ["a piece of wood with the name written on it"]}, "نام او روی تخته بود", [])
            check("اسم روی چوب", "written" not in txt(sc).lower() and not sc.get("must_show"))
            sc = new_guards({"visual_en": "An empty room with a table in the middle.", "event_en": "x", "kind": "event", "characters_present": ["A"], "others": []}, "او وارد شد", [])
            check("تصویر خالی", "never an empty room" in sc.get("guard_en", ""))
            SRC_LOWER["t"] = "a story about a boy and a ship"
            sc = inject_event({"event_en": "", "visual_en": "Medium-wide shot. Men on a ship."}, "جنگ دریایی با قایق آغاز شد")
            check("ریشهٔ کوسه", not re.search(r"shark|fisherman|harpoon", str(sc.get("event_en") or ""), re.I))
            SRC_LOWER["t"] = "the old man was a fisherman with a harpoon"
            sc = inject_event({"event_en": "", "visual_en": "Medium-wide shot. A man in a skiff."}, "کوسه در دریا حمله کرد")
            check("ریشهٔ کوسه", "shark" in str(sc.get("event_en") or "").lower())
        finally:
            SRC_LOWER["t"] = _old_src
        sc = sea_fix({"visual_en": "A man stands on the crashing waves of the sea.", "event_en": "a man walks on the waves", "kind": "event",
                      "characters_present": ["A"], "others": [], "must_show": []}, "او در دریا قایق می‌راند")
        check("ایستادن روی دریا", not re.search(r"(?:stands|walks) on the (?:crashing )?waves", txt(sc), re.I))
        fm = force_marks("خدمتکار و خدمتکاران، هند و هندی و هندوستان، هندسه و هندوانه")
        check("تلفظ خدمتکار و هند", "خِدمَتْ\u200cکار" in fm and "هِند " in fm + " " and "هِندی" in fm and "هِندوستان" in fm and "هندسه" in fm and "هندوانه" in fm)
        check("سبک نهایی‌شده", "finished hand-drawn pencil" in FIXED_STYLE and "never a photograph" in FIXED_STYLE and "no color at all" in FIXED_STYLE)
        check("قانون نخ تسبیح", "ROSARY-THREAD AND CLARITY RULE" in TONE_RULES)
        s2 = _simple_event_scene({"characters_present": ["A", "B", "C"], "others": ["x"], "must_show": ["1", "2", "3"]})
        check("تصویر امن همان رویداد", len(s2["characters_present"]) == 2 and s2["others"] == [] and len(s2["must_show"]) == 2)
        _ch2 = [{"name": "Mara", "look_en": "a graceful young woman with long dark hair, green dress, tall, slim", "tag_en": "young woman", "age": 24, "key_en": "young woman dark hair green dress"},
                {"name": "Tim", "look_en": "a small boy with curly brown hair, blue shirt", "tag_en": "small boy", "age": 7, "key_en": "small boy curly hair blue shirt"}]
        _sc2 = {"visual_en": "Medium-wide shot. A woman holds a boy in her arms on a sofa in a warm room full of small objects and soft light from a window.", "event_en": "she holds him",
                "kind": "event", "characters_present": ["Mara", "Tim"], "others": [], "must_show": [], "era_en": "19th century", "people_en": "", "emotion_en": "fear"}
        new_guards(_sc2, "تیم را در آغوش گرفت و روی مبل نشست", _ch2)
        _o2 = build_prompt(FIXED_STYLE, _ch2, _sc2, ref_names=["Mara", "Tim"], limit=KLEIN_WORDS)
        check("پایان دستور تصویر", len(_o2) <= 1890 and "natural head size" in _o2[-90:])
        check("داور: تصویر خالی و گونه", "EMPTY PICTURE" in inspect.getsource(check_images) and "WRONG KIND OF CREATURE" in inspect.getsource(check_images))
        check("حافظهٔ خطا ۲", "species" in classify_errors("an octopus drawn as a shark") and "empty" in classify_errors("an empty room instead of the event"))
        # ---- Dec 6, 2026 (second message)
        ol = open_line({"title_en": "Dune", "title_fa": "تلماسه", "author_en": "Frank Herbert"})
        check("ترجمهٔ عنوان در ابتدا", "«تلماسه»" in ol and "Dune" in ol and ol.index("تلماسه") < ol.index("Dune") and "title_fa" in inspect.getsource(cover_ass))
        check("تلفظ آذرخش", "آذَرَخْش" in force_marks("آذرخش در آسمان درخشید") and "آذَرَخْش" in force_marks("اذرخش"))
        _cc = lock_identity([{"name": "Anna", "look_en": "a weathered face with white hair and a long gray shawl", "tag_en": "white-haired grandmother", "age": 72, "key_en": "white-haired woman"},
                             {"name": "Karl", "look_en": "a man with brown hair", "tag_en": "tall man", "age": 25}])
        check("قفل جنسیت و سن", identity_word(_cc[0]) == "elderly woman" and identity_word(_cc[1]) == "young man" and "elderly woman" in char_tag(_cc[0]))
        check("هیولا بدون لباس", not re.search(r"coat|trousers", _strip_creature_clothes("a huge monster in a torn coat and trousers")))
        _g = dec6_guards({"visual_en": "Medium shot. A hunter draws a bow in the forest.", "event_en": "a hunter aims", "kind": "event", "characters_present": [], "others": ["a native boy"], "must_show": []},
                         "شکارچی بومی کمان را کشید", [], "")
        check("شکارچی بزرگسال", "never a child" in _g.get("guard_en", "") and not re.search(r"\bboy\b", " ".join(_g.get("others") or []), re.I))
        _yc = [{"name": "Lena", "look_en": "a young woman with red hair", "age": 21}]
        _g = dec6_guards({"visual_en": "A woman reads.", "event_en": "reads", "kind": "event", "characters_present": ["Lena"], "others": [], "must_show": []}, "لنا کتاب می‌خواند", _yc, "")
        check("جوان بزرگسال", "grown adults" in _g.get("guard_en", ""))
        _tc = [{"name": n_, "look_en": "a man", "age": 30} for n_ in ("A", "B", "C")]
        _g3 = dec6_guards({"visual_en": "Three men enter.", "event_en": "enter", "kind": "event", "characters_present": ["A", "B", "C"], "others": [], "must_show": []}, "هر سه مرد وارد شدند", _tc, "")
        _g2 = dec6_guards({"visual_en": "Three men enter.", "event_en": "enter", "kind": "event", "characters_present": ["A", "B", "C"], "others": [], "must_show": []}, "آنها وارد شدند", _tc, "")
        check("سه نفر در تصویر", _g3.get("people_cap") == 3 and len(_g3["characters_present"]) == 3 and len(_g2["characters_present"]) == 2 and not _g2.get("people_cap"))
        _bt = make_beats("جملهٔ یکم است. جملهٔ دوم است. جملهٔ سوم است. جملهٔ چهارم است. جملهٔ پنجم است. جملهٔ ششم است.", BEAT_HEART)
        check("جمله به‌ازای تصویر", all(len(split_sentences(b_)) <= 2 for b_ in _bt) and len(_bt) >= 3)
        _was = SEA_STORY["on"]
        SEA_STORY["on"] = False
        _g = dec6_guards({"visual_en": "Medium shot. Two men sit in a small wooden boat on the river. They talk.", "event_en": "they row the boat", "kind": "event", "characters_present": [],
                          "others": [], "must_show": ["a wooden boat", "two men"], "creatures_en": []}, "آنها مسیر رود را ادامه دادند", [], "آنها مسیر رود را ادامه دادند")
        SEA_STORY["on"] = _was
        check("قایق بی‌ذکر", not _VESSEL_ANY_EN.search(" ".join([_g["visual_en"], _g["event_en"]] + _g["must_show"])))
        _g = dec6_guards({"visual_en": "A man writes at a wooden table.", "event_en": "writes", "kind": "event", "characters_present": [], "others": [], "must_show": []}, "او نوشت", [], "")
        check("پایهٔ میز", "visible legs" in _g.get("guard_en", ""))
        check("مرجع دوباره", "drawn once more" in inspect.getsource(make_cast_refs))
        check("تلفظ بگریزد", "بِگْریزَد".replace("َ", "") in force_marks("تا بگریزد") .replace("َ", ""))
        check("تلفظ ویرانگر", "ویرانْ\u200cگَر" in force_marks("ویرانگر") and "ویرانْ\u200cگَر" in force_marks("ویران‌گر"))
        check("تلفظ کلنل", "کُلُنِل" in force_marks("کلنل"))
        check("بررسی صدای تکراری", "repeated_or_extra" in inspect.getsource(voice_missing_words))
        check("رویداد جمع‌بندی", "wrap_must_draw_event_en" in inspect.getsource(align_visuals)
              and wrap_event_choices({"events": [{"id": 1, "what_en": "the hero dies", "weight": 5}, {"id": 2, "what_en": "a walk", "weight": 2}, {"id": 3, "what_en": "he leaves", "weight": 5}]}) == ["the hero dies", "he leaves"])
        check("پای بلند", "LONG legs" in ANATOMY and "SHORT LEGS" in inspect.getsource(check_images))
        check("جزئیات اتفاق مهم", "heart_event" in inspect.getsource(align_visuals))
        check("تغییر چهره در داور", "FACE CHANGE" in inspect.getsource(check_images))
        check("کیفیت در داور", "LOW DRAWING QUALITY" in inspect.getsource(check_images))
        check("زنجیرهٔ خلاصه", "no gap" in inspect.getsource(write_scenes_chunked))
        # ---- Dec 14, 2026
        check("تلفظ برانگیزد", "بَرانگیزَد" in force_marks("تا او را برانگیزد") and "بَرانگیزَند" in force_marks("برانگیزند"))
        _w = dec14_guards({"visual_en": "A girl walks on the waves of the lake.", "event_en": "she walks", "kind": "event", "characters_present": ["A", "A"], "others": [], "must_show": []},
                          "دختر کنار دریاچه ایستاده بود")
        check("راه رفتن روی آب", not re.search(r"walks on the waves", _w["visual_en"]) and "Nobody stands or walks on water" in _w.get("guard_en", ""))
        check("شخصیت یک بار", _w["characters_present"] == ["A"] and pick_present([{"name": "A"}, {"name": "B"}], ["A", "A", "B"]) == ["A", "B"])
        _cr = dec14_guards({"visual_en": "A crocodile in the river.", "event_en": "x", "kind": "event", "characters_present": [], "others": [], "must_show": [], "creatures_en": ["a crocodile"]}, "تمساح در رود بود")
        check("بدن موجود", "ONCE and whole" in _cr.get("guard_en", "") and "CREATURE ANATOMY" in inspect.getsource(check_images))
        _fg1 = frame_guard({"visual_en": "Wide shot. A girl walks on a road with a basket.", "characters_present": ["A"], "kind": "event"})
        _o3 = build_prompt(FIXED_STYLE, [{"name": "A", "look_en": "a young woman with red hair", "tag_en": "young woman", "age": 24, "key_en": "young woman red hair"}],
                           dict(_fg1, event_en="she walks", others=[], must_show=[], era_en="19th century", people_en="", emotion_en=""), ref_names=[], limit=KLEIN_WORDS)
        check("قاب کمر به بالا برای یک نفر", _fg1["visual_en"].lower().startswith("medium shot from the waist up") and "picture ends at the waist" in _o3
              and "BIG HEAD" in inspect.getsource(check_images))
        check("سبک بدون کاریکاتور", "never a caricature" in ", ".join(FIXED_STYLE.split(", ")[:4]) and "semi-realistic" in FIXED_STYLE)
        _bk = {"title_en": "The Wonderful Wizard of Oz", "author_en": "L. Frank Baum", "author_fa": "ال. فرانک بام"}
        _ad = {"scenes": [{"part": "open", "narration_fa": "در این ویدیو، رمان «جادوگر شهر اوز»، نوشتهٔ L. Frank Baum، را مرور می‌کنیم."},
                          {"part": "story", "narration_fa": "این کتاب را ال فرانک بام نوشت. دوروتی در کانزاس زندگی می‌کرد."},
                          {"part": "story", "narration_fa": "دوروتی با توتو بازی می‌کرد. این کتاب را ال. فرانک بام نوشت."}]}
        drop_repeated_sentences(_ad, book=_bk)
        check("جملهٔ نویسنده", sum(1 for sc_ in _ad["scenes"] for x_ in split_sentences(sc_["narration_fa"]) if is_author_sentence(x_, _bk)) == 1 and "THE AUTHOR IS NAMED ONLY ONCE" in TONE_RULES)
        _lv = level_tempos([{"narration_fa": " ".join(["کلمه"] * 20)}] * 5, [10, 10, 10, 5, 10])
        check("یکنواختی سرعت", _lv[3] == 1.0 and _lv[0] == 1.0 and all(1.0 <= t_ <= 1.10 for t_ in _lv))
        check("معرفی شخصیت", "WHO IS WHO" in TONE_RULES and "unexplained" in inspect.getsource(story_gate) and "جادوگر" in _ROLE_FA.pattern)
        check("فونت زیرنویس", "resolve()" in inspect.getsource(setup_sub_font))
        _rj = [{"title_en": "Pinocchio", "reason": "too short for a 3-minute video: x"}]
        _r2 = _rj + [{"title_en": "Pinocchio", "reason": "too short for a 3-minute video: y"}]
        _r3 = [{"title_en": "Old Book", "reason": "Gemini blocked the prompt: z"}]
        _w8 = [{"title_en": "King Lear", "reason": "too short for an 8-minute video: x"}]
        _pn = {}
        check("صدای کوتاه کتاب را رد نمی‌کند", "King Lear" not in rejected_titles(_w8) and "King Lear" in rejected_titles(_w8 * 2)
              and [wait_for_main_voice(_pn, "pocket") for _ in range(4)] == [True, True, True, False]
              and not wait_for_main_voice(None, "pocket") and not wait_for_main_voice({"a": 1}, "gemini")
              and scene_pause(500, 18) == 0.25 and scene_pause(300, 18) == 0.25
              and 431 - 4.5 + scene_pause(431 - 4.5, 18) * 18 >= MIN_SECONDS * MIN_SLOW * 1.03)
        check("رد نرم کتاب", "Pinocchio" not in rejected_titles(_rj) and "Pinocchio" in rejected_titles(_r2) and "Old Book" in rejected_titles(_r3))
        check("فقط کتاب بدون حق نشر", first_publication_year({"text": "It was first published in 1950 by Geoffrey Bles."}) == 1950
              and first_publication_year({"text": "A novel published in 1847 under a pen name."}) == 1847
              and first_publication_year({"text": "A famous novel."}) is None)
        check("آزمون دوم بیننده و تصویر بزرگ", "GATE_MODELS" in inspect.getsource(story_gate) and "second_opinion(script" in inspect.getsource(main)
              and HI_SIZE == (1280, 720) and HI_MAX <= 8 and "HIRES" in inspect.getsource(cf_image) and "HIRES[\"bad\"] = True" in inspect.getsource(make_image))
        check("دو چهره و دو تصویر", "pick_attractive_refs(" in inspect.getsource(make_cast_refs) and "pick_better_picture(" in inspect.getsource(key_picture_rounds)
              and REF_PAIRS <= 4 and "relations_unclear" in inspect.getsource(story_gate) and "SIGNPOSTS" in inspect.getsource(write_scenes_chunked))
        check("فایل‌های یوتیوب", "make_thumbnail(" in inspect.getsource(write_youtube_files) and "azim_youtube_captions_fa.srt" in inspect.getsource(write_youtube_files)
              and "hashtags" in inspect.getsource(write_youtube_files) and "Test and Compare" in inspect.getsource(write_youtube_files))
        _sm = short_moments([{"part": "story", "beat_visuals": [{"heart_event": k in (4, 11)}]} for k in range(16)], [60.0 + 30 * k for k in range(16)], 700)
        check("سه شورت از لحظه‌های مهم", [st for _, st in _sm] == [180.0, 390.0])
        check("ویدیوی کوتاه", "make_short(" in inspect.getsource(write_youtube_files) and "1080:1920" in inspect.getsource(make_short)
              and "azim_youtube_short.mp4" in inspect.getsource(write_youtube_files))
        check("کتاب کودکان و منبع اصیل", is_for_children({"title_en": "The Adventures of Pinocchio"}) and not is_for_children({"title_en": "Crime and Punishment"})
              and is_for_children({"title_en": "X"}, {"text": "X is a children's novel by Y."})
              and verified_quotes(["It was the best of times, it was the worst of times", "Totally invented sentence about nothing at all"],
                                  "It was the best of times,\nit was the worst of times, it was the age of wisdom") == ["It was the best of times, it was the worst of times"]
              and analysis_shape("A") != analysis_shape("B") and len({analysis_shape(t)[0] for t in "ABCDEFGH"}) == 4)
        _st = {"offset": 0, "asked_book": "Dracula", "private_chat": None, "notes": []}
        _ups = [{"update_id": 5, "message": {"chat": {"type": "private", "id": 77}, "voice": {"file_id": "F1", "duration": 25}}},
                {"update_id": 6, "channel_post": {"chat": {"type": "channel", "id": -100123}, "text": "نظر من این است که این کتاب خیلی تاریک است"}},
                {"update_id": 7, "message": {"chat": {"type": "group", "id": 9}, "text": "یک پیام گروهی که نباید پذیرفته شود"}},
                {"update_id": 8, "message": {"chat": {"type": "private", "id": 77}, "text": "/start"}}]
        _nn, _rr = parse_personal_updates(_ups, _st, "-100123")
        check("پیام شخصی صاحب کانال", "is_for_children(pending" in inspect.getsource(main) and len(_nn) == 2 and _st["offset"] == 9 and len([n for n in _st["notes"] if n["book"] == "Dracula"]) == 1
              and _st["notes"][0]["kind"] == "text" and _st["private_chat"] == 77 and "add_personal_scene(" in inspect.getsource(main)
              and "ask_personal_note(book, script)" in inspect.getsource(main) and summary_for_owner({"scenes": [{"part": "open", "narration_fa": "الف ب"}, {"part": "analysis", "narration_fa": "ج د"}]}, {"title_en": "X"})[0].count("تحلیل") == 1 and "mark_personal_used(" in inspect.getsource(main)
              and "نظر من" in inspect.getsource(write_youtube_files))
        check("حالت یوتیوب", (W, H) == (1920, 1080) and MIN_SECONDS >= 480 and MAX_SECONDS <= 720 and POSTS_PER_DAY == 1
              and set(PUBLISH_DAYS) == {5, 0, 2} and (IMG_W, IMG_H) == (1024, 576))
        _n = datetime(2026, 12, 16, 10, 0, tzinfo=IRAN_TZ)       # a Wednesday = a video day
        _ps = lambda *hh: [{"posted_at": datetime(2026, 12, 16, h, 0, tzinfo=IRAN_TZ).isoformat()} for h in hh]
        check("نگهبان زمان‌بندی", too_many_posts(_ps(8), _n) is not None and too_many_posts(_ps(), _n) is None
              and too_many_posts([{"title_en": "old"}], _n) is None
              and too_many_posts(_ps(8), datetime(2026, 12, 16, 15, 0, tzinfo=IRAN_TZ)) is not None)     # Wednesday: one video a day
        check("مرحلهٔ هر روز", [stage_for(datetime(2026, 12, 13 + k, 10, 0, tzinfo=IRAN_TZ)) for k in range(7)]
              == ["prep", "final", "prep", "final", "prep", "prep", "final"]          # Sun Mon Tue Wed Thu Fri Sat
              and stage_for(datetime(2026, 12, 17, 10, 0, tzinfo=IRAN_TZ), manual=True) == "final")
        check("سهمیهٔ مدل قوی", all("CHEAP_MODELS" in inspect.getsource(f_) for f_ in (design_places, diversify_visuals, plan_in_parts, design_author))
              and all("WRITE_MODELS" in inspect.getsource(f_) for f_ in (write_scenes, story_gate, review_script, build_spine, design_cast))
              and "sys._getframe(1)" in inspect.getsource(gemini_json))
        _cs = {"visual_en": "Medium shot from the waist up. A man strokes a horse beside a fence.", "event_en": "a man strokes his horse", "kind": "event",
               "characters_present": ["Paul"], "creatures_en": ["a brown horse with a long face"], "era_en": "old farm", "must_show": [], "shot": WAIST_SHOT}
        _o = build_prompt(FIXED_STYLE, chars, _cs)
        check("سه پا و حیوان", "ends at the waist" in _o and "never overlapping" in _o)
        check("چهرهٔ اسب جدا", "clear gap" in _o and "animal head" in _o)
        _o2 = build_prompt(FIXED_STYLE, chars, dict(_cs, creatures_en=[], visual_en="Medium shot from the waist up. Two men argue at a table.", event_en="Paul argues", heart_event=True))
        check("اتفاق مهم تا نقاشی", "Key moment" in _o2 and 'v["heart_event"]' in inspect.getsource(align_visuals) and '"heart_event": bool(v.get("heart_event"))' in inspect.getsource(align_visuals))
        check("اندازهٔ زیرنویس", SUB_FONT_SIZE == 17 and WM_FONT_SIZE == 12 and "{WM_FONT_SIZE}" in inspect.getsource(build_video))
        check("سوال اول با مکث", hook_parts("الف ب. " + HOOK_INTRO + " چرا؟") == (HOOK_INTRO, "چرا؟", "الف ب.") and hook_parts("بدون سوال") is None
              and hook_parts(make_open("اگر چنین شود. چه می‌کنی؟", "الف ب.")) == (HOOK_INTRO, "اگر چنین شود. چه می‌کنی؟", "الف ب.")
              and "حماسهٔ «ب»" in open_line({"title_en": "A", "title_fa": "ب", "author_en": "C", "book_type": "epic"})
              and youtube_titles("الف", "ب", "چرا؟", "", 9)[0] == "رمان «الف» | چرا؟"
              and all(len(t) <= 100 and "«الف»" in t for t in youtube_titles("الف", "ب", "", "کلمه " * 30 + "چرا؟", 9))
              and "make_open" in inspect.getsource(add_analysis) and "add_hook_pause" in inspect.getsource(_make_voice) and "apad=pad_dur" in inspect.getsource(_make_voice))
        _gn = group_distinct_note("Three wizards stand in a hall")
        check("گروه متمایز", "clearly different" in _gn and _gn.count("one ") == 3 and group_distinct_note("one man walks") == ""
              and "clearly different" in build_prompt(FIXED_STYLE, chars, dict(_cs, creatures_en=[], visual_en="Medium shot from the waist up. Three wizards stand in a hall.")))
        _sp = subtitle_spans([(3.0, 5.0)], 10.0, [10, 10, 10, 10])
        check("هم‌زمانی زیرنویس", len(_sp) == 4 and abs(_sp[0][1] - 2.0) < 0.1 and abs(_sp[1][1] - 6.0) < 0.1 and abs(_sp[2][1] - 8.0) < 0.1
              and "subtitle_spans" in inspect.getsource(build_video))
        _o3 = build_prompt(FIXED_STYLE, chars, dict(_cs, creatures_en=[], visual_en="Medium shot from the waist up. Two men struggle over a letter.", event_en="Paul takes the letter", heart_event=True,
                                                     event_card={"doers": "Paul", "action": "snatches", "receiver": "Duncan", "object": "a sealed letter", "place": "a stone hall", "result": "the letter torn in two"}))
        check("کارت اتفاق", "snatches" in _o3 and "visible result: the letter torn in two" in _o3 and key_card_text({}) == "" and '"event_card": v.get("event_card") or {}' in inspect.getsource(align_visuals))
        check("سه نسخهٔ اتفاق مهم", HI_TRIES >= 3 and "pick_best_picture" in inspect.getsource(key_picture_rounds) and "key_picture_rounds" in inspect.getsource(main)
              and "cf_ledger_remaining() <= HI_MIN_LEFT" in inspect.getsource(key_picture_rounds))
        check("بازکشی هدفمند", "fix=missing" in inspect.getsource(key_picture_rounds) and "HI_FIX_MAX" in inspect.getsource(key_picture_rounds) and "pick_better_picture(sc, img, fixed)" in inspect.getsource(key_picture_rounds))
        check("انتظار سهمیه برای اتفاق مهم", KEY_WAIT and "ImageServiceUnavailable(\"the free neurons left today are kept" in inspect.getsource(main))
        _km = {"death": {"ok": 0, "miss": {"result": 3.0}}, "fight": {"ok": 4, "miss": {"object": 1.0}}}
        _kh = key_memory_hints(_km)
        check("حافظهٔ اتفاق مهم", key_kind("he is killed in the hall") == "death" and key_kind("a calm walk") == "other" and key_missing_elem("the visible result is missing") == "result"
              and "visible result" in _kh.get("death", "") and "fight" not in _kh and "key_memory_add(" in inspect.getsource(key_picture_rounds)
              and "KEY_HINT.get(" in inspect.getsource(build_prompt))
        check("علت و نتیجه جدا", "DECISIVE ACTION" in inspect.getsource(align_visuals))
        check("نبرد بدون سلاح درهم", "never cross" in FIGHT_NOTE and "Fight drawn simply" in FIGHT_NOTE and bool(FIGHT_RX.search("a war between two armies")))
        _ch = apply_skin(strip_jewelry([{"name": "Othello", "look_en": "man, 40, with a pocket watch chain", "tag_en": "", "key_en": "", "signature_en": ""},
                                        {"name": "Iago", "look_en": "man, 28, wearing a necklace with a pendant", "tag_en": "", "key_en": "", "signature_en": ""}], "a ring"),
                        "Othello, a Moorish general, marries Desdemona. Iago hates him.")
        check("پوست فرمانده", "very dark brown skin" in _ch[0]["look_en"] and "dark" not in _ch[1]["look_en"])
        check("بدون گردنبند و ساعت", "watch" not in _ch[0]["look_en"] and "necklace" not in _ch[1]["look_en"] and "pendant" not in _ch[1]["look_en"]
              and "necklace" in strip_jewelry_text("a necklace", "she lost her necklace") and not any("necklace" in x or "watch" in x for x in _ACCESSORIES_F + _ACCESSORIES_M))
        _g = grim_guard({"visual_en": "A man smiling strangles a woman.", "event_en": "", "emotion_en": ""}, "او را خفه کرد")
        check("قاتل بدون لبخند", "smil" not in _g["visual_en"] and "mouth closed" in _g["emotion_en"]
              and grim_guard({"visual_en": "Friends smile."}, "آنها شاد بودند")["visual_en"] == "Friends smile.")
        _sc = [{"part": "story", "narration_fa": "کلمه " * 900}, {"part": "analysis", "narration_fa": " ".join(["یک دو سه چهار پنج شش هفت هشت نه ده."] * 30)},
               {"part": "wrap", "narration_fa": "در جمع‌بندی، خوب. پایان است."}]
        trim_closing({"scenes": _sc})
        check("پایان کوتاه", closing_words(_sc) <= 105 and ANALYSIS_WORDS <= 90)
        check("سوال دو جمله‌ای و مکث", hook_question(HOOK_INTRO + " اگر چنین شود. چه می‌کنی؟")[1] == 2 and HOOK_PAUSE_MID <= 1.0 and HOOK_PAUSE_END <= 1.0
              and "ensure_hook(" in inspect.getsource(main))
        check("ویراستاری فارسی", accept_edit("او به Venice رفت.", "او به ونیز رفت.") and not accept_edit("او رفت.", "Tom رفت.") and "persian_edit(" in inspect.getsource(main))
        _rb = rebeat([{"narration_fa": "الف ب پ. ت ث ج چ.", "beats": ["الف ب.", "پ ت ث."]}])[0]["beats"]
        check("تصویرها پس از ویرایش", len(_rb) == 2 and " ".join(_rb) == "الف ب پ. ت ث ج چ.")
        check("متن شخصی با همان صدا", "scenes + extra_" in inspect.getsource(main) and 's.get("part") == "personal"' in inspect.getsource(_make_voice))
        check("رویداد مهم دقیق", "IMPORTANT EVENTS IN DETAIL" in TONE_RULES)
        _w = [{"part": "story", "narration_fa": "الف."}, {"part": "wrap", "narration_fa": "این کتاب درباره عشق است."}]
        check("اصلاح خلاصه رد نمی‌شود", not has_wrapup(_w) and has_wrapup(ensure_wrap_marker(_w)) and has_wrapup(ensure_wrap_marker(_w))
              and _w[1]["narration_fa"].count("جمع‌بندی") == 1 and "ensure_wrap_marker(" in inspect.getsource(story_gate))
        _fc, _un = fix_cuts(Path("x.wav"), [(0, 14), (14, 30)], ["الف", "مرد دل به دریا می‌زند و روزها پیش می‌رود"],
                            listen=lambda w, t: "مرد دل به دریا می‌زند و روزها" if abs(t - 10) < 0.3 else "پری هم توشه راه و آب",
                            pauses=[(9.8, 10.2), (13.8, 14.2)])
        check("مرز بندها", abs(_fc[0][1] - 10) < 0.3 and abs(_fc[1][0] - 10) < 0.3 and not _un)
        _pv = [("الهه خرد آمد", "خِرَد"), ("جنگ تروا", "تِرُوا"), ("اشک‌هایش را", "اَشک"), ("دم تکان می‌دهد", "دُم"),
               ("کمان را زه می‌کند", "زِه"), ("جان به در نمی‌برد", "بِه دَر")]
        check("تلفظ ۲۹ دسامبر", all(m_ in gemini_voice_text(x_) for x_, m_ in _pv))
        check("داور تصویر ۲۹ دسامبر", all(k_ in inspect.getsource(check_images) for k_ in ("AGE:", "BODY PART", "HANDS AND LEGS", "TOO EARLY")))
        check("سال با صفر", fix_numbers("در سال‌های شانزده و پنج و شانزده و شش میلادی") == "در سال‌های هزار و ششصد و پنج و هزار و ششصد و شش میلادی"
              and fix_numbers("او شانزده و پنج سکه داشت") == "او شانزده و پنج سکه داشت")
        check("مکث یک ثانیه", HOOK_PAUSE_MID <= 1.0 and "silences(wav" in inspect.getsource(add_hook_pause))
        _fw = feminine_face({"tag_en": "A 30-year-old woman", "look_en": "A woman; clean-shaven; long hair", "key_en": "gray hair"})
        check("چهرهٔ زنانه", "shaven" not in _fw["look_en"] and "feminine" in _fw["key_en"])
        check("واژهٔ ساده", "کند و بند" not in fix_numbers("او را در کند و بند انداختند."))
        check("یک سلاح", "only ONE weapon" in FIGHT_NOTE)
        check("نام ادگار", apply_fixed_names({"Edgar": "ادگر"})["Edgar"] == "اِدگار")
        _cc8 = [{"name": "Lear"}, {"name": "Regan"}]
        check("بدون جانشین", drop_substitutes(["Lear", "Regan"], "Regan و Cornwall او را بستند.", _cc8) == ["Regan"]
              and drop_substitutes(["Lear"], "او رفت.", _cc8) == ["Lear"])
        check("زمان تصویر", "beat_ends(" in inspect.getsource(build_video))
        _hw = Path(tempfile.gettempdir()) / "azim_hole_test.wav"
        sh(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=300:d=2", "-f", "lavfi", "-t", "3", "-i", "anullsrc=r=44100:cl=mono",
            "-f", "lavfi", "-i", "sine=f=300:d=2", "-filter_complex", "[0][1][2]concat=n=3:v=0:a=1", str(_hw)])
        check("سوراخ صدا", voice_hole(_hw) > 2.5 and "voice_hole(" in inspect.getsource(verify_gemini_voice))
        check("سهمیهٔ مانده", "polish_pictures(" in inspect.getsource(check_and_fix_images) and VOICE_FIX_MAX >= 6)
        check("نقطه سمت درست", bidi_wrap("او رفت.").startswith("\u2067") and bidi_wrap("او رفت.").endswith("\u2069"))
        check("بلندکردن متن با اسم انگلیسی", not adds_latin_or_digit("Helena رفت.", "Helena آرام رفت و Puck را دید.", {"Helena", "Puck"})
              and adds_latin_or_digit("او رفت.", "او با Bob رفت.", {"Helena"}) and adds_latin_or_digit("او رفت.", "او 3 بار رفت.", set()))
        check("صبر برای صدای اصلی", note_voice_wait({"attempts": 1})["attempts"] == 0 and "MainVoiceQuota" in inspect.getsource(main))
        check("بدون صدای پشتیبان", "wait_for_quota=True" in inspect.getsource(main) and "raise MainVoiceQuota" in inspect.getsource(make_voice))
        check("ویرایش نهایی قوی", tidy_text("چشم\u200cهایTitania و Lysander\u0650 را") == "چشم\u200cهای Titania و Lysander را"
              and "final_polish(" in inspect.getsource(main) and "TextNotReady" in inspect.getsource(main)
              and not any("lite" in m for m in STRONG_MODELS)
              and title_missing("رمان «X» را مرور می‌کنیم.", {"title_fa": "رویا"}) and not title_missing("رمان «رویا».", {"title_fa": "رویا"}))
        check("نام نوع اثر", "نمایشنامهٔ «ب»" in open_line({"title_en": "A", "title_fa": "ب", "author_en": "C", "book_type": "play"})
              and "حماسهٔ «ب»" in open_line({"title_en": "A", "title_fa": "ب", "author_en": "C", "book_type": "epic"})
              and youtube_titles("الف", "ب", "چرا؟", "", 9, "نمایشنامهٔ")[0] == "نمایشنامهٔ «الف» | چرا؟")
        check("صدای تکراری", "Length repair changed nothing" in inspect.getsource(main))
        check("مُرد و مَرد", "مُرد" in gemini_voice_text("او سکته کرد و مرد.") and "مُرد" not in gemini_voice_text("آن مرد آمد."))
        check("کارت شخصیت‌ها", cast_card_entries([{"name": "A", "fa": "الف"}], {"A": Path(__file__)})[0][0] == "الف"
              and cast_card_entries([{"name": "A"}], {"A": Path(__file__)}) == [])
        check("دستور بازکشی", redraw_request("a boy at an open gate", "show EXACTLY the sentence; other rule").startswith("a boy at an open gate"))
        check("انتظار سهمیه", "quota_wait_is_normal(exc)" in Path(__file__).read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        bad.append(f"خطای آزمون: {e}")
    todo_ = [e_ for e_, _d, _g, t_ in KNOWN_ERRORS if t_ is None]
    lines_ = []
    for e_, d_, g_, t_ in KNOWN_ERRORS:
        st_ = "○ فقط دستور/داور" if t_ is None else ("✔" if res.get(t_) else "✘ آزمون رد شد")
        lines_.append(f"{e_} {st_} | {d_} | {g_}")
    print("ایرادهای ثبت‌شدهٔ کاربر (" + str(len(KNOWN_ERRORS)) + " مورد، " + str(len(KNOWN_ERRORS) - len(todo_)) + " با آزمون خودکار):\n" + "\n".join(lines_), flush=True)
    if bad:
        print("SELF-TEST FAILED:", bad, flush=True)
        try:
            status_line("⚠️ آزمون داخلی ایرادهای تکراری رد شد: " + "، ".join(bad))
        except Exception:  # noqa: BLE001
            pass
    else:
        print(f"Self-test: {n[0]} checks of the known recurring errors passed.", flush=True)


def main():
    run_self_tests()
    try:
        KEY_HINT.update(key_memory_hints())
        ERR_HINT["t"] = error_hints_text()
        if ERR_HINT["t"]:
            print("Error memory hints:", ERR_HINT["t"], flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"Error memory not read ({e}).", flush=True)
    if cf_quota_finished_today():
        print("The free Cloudflare picture quota was already finished earlier today (it resets at 00:00 UTC, "
              "03:30 Iran time). Nothing is started now, so no Gemini quota is wasted. The next run continues.", flush=True)
        set_status("⏸️", "سهمیهٔ رایگان تصویر Cloudflare امروز تمام شده است؛ این اجرا ویدئویی نساخت و اجرای بعدی ادامه می‌دهد.")
        return
    if not os.environ.get("AZIM_IGNORE_CF_STATE") and cf_ledger_remaining() < CF_MIN_START:
        print(f"Neuron ledger: {cf_ledger_used():.0f} of {CF_DAILY_NEURONS:.0f} free Cloudflare neurons are already used "
              f"today (UTC); less than {CF_MIN_START:.0f} are left. Nothing is started now, so no Gemini quota is wasted. "
              "The quota resets at 00:00 UTC (03:30 Iran time); the next run continues.", flush=True)
        set_status("⏸️", "سهمیهٔ رایگان تصویر Cloudflare امروز (طبق دفتر مصرف) تقریباً تمام شده است؛ این اجرا چیزی شروع نکرد و بعد از ساعت ۰۳:۳۰ بامداد ایران ادامه می‌دهد.")
        return
    print(f"Neuron ledger: {cf_ledger_used():.0f} of {CF_DAILY_NEURONS:.0f} free Cloudflare neurons used today (UTC).", flush=True)
    collect_personal_notes()                      # the owner's voice/text notes (free): read at the start of every run
    posted = load_json(POSTED_FILE, [])
    rejected = load_json(REJECTED_FILE, [])
    _VARIETY["n"] = len(posted)
    _auto = os.environ.get("GITHUB_EVENT_NAME") == "schedule" or os.environ.get("AZIM_FROM_CLOCK") == "1"
    STAGE["v"] = stage_for(manual=not _auto)
    print(f"Stage of this run: {STAGE['v']} ({'preparation: script + pictures only' if STAGE['v'] == 'prep' else 'final: pictures, check, voice, video, publish'}).", flush=True)
    if STAGE["v"] == "prep":
        _pp = load_json(PENDING_FILE, None)
        if _pp and _pp.get("version") == SCRIPT_VERSION and _pp.get("prep_done_date") == datetime.now(IRAN_TZ).date().isoformat():
            print("The preparation of today is already done: nothing is started (no quota is spent).", flush=True)
            set_status("⏸️", "آماده‌سازی امروز قبلاً انجام شده است؛ این اجرا چیزی مصرف نکرد.")
            return
    if _auto:     # a manual run is never blocked
        why_ = too_many_posts(posted)
        if why_:
            print(f"Backup schedule: no new video is needed now ({why_}). Nothing is started, so no Gemini quota is spent.", flush=True)
            set_status("⏸️", "این اجرای پشتیبان ویدئویی نساخت، چون ویدئوی این نوبت قبلاً منتشر شده است.")
            return
    if len(posted) >= TOTAL_BOOKS:
        print("All books are done.")
        set_status("🏁", "همهٔ کتاب‌ها منتشر شده‌اند.")
        return

    if WORK.exists():
        shutil.rmtree(WORK)
    WORK.mkdir(parents=True)

    if not USE_CF:
        raise ImageServiceUnavailable("the secrets CF_ACCOUNT_ID and CF_API_TOKEN are missing or empty in GitHub")
    print(f"Image service: Cloudflare FLUX; "
          f"image check: {'on' if IMAGE_CHECK else 'off'}; voice text prep: {'on' if VOICE_PREP else 'off'}",
          flush=True)

    # a script that was finished in an earlier run which failed later (voice/images/video): resume it,
    # so the Gemini quota is not spent twice. After 3 failed resumes the book is rejected.
    book = src = script = None
    defers = 0
    rechecked_now = False
    pending = load_json(PENDING_FILE, None)
    if pending and pending.get("version") != SCRIPT_VERSION:
        print("Saved script is from an older version of the bot: ignored.", flush=True)
        PENDING_FILE.unlink(missing_ok=True)
        pending = None
    if pending and KIDS_FILTER and is_for_children(pending.get("book") or {}, pending.get("src")):
        print(f"The saved script is of a children's book ('{pending['book']['title_en']}'): dropped; another book is chosen.", flush=True)
        reject_book(rejected, pending["book"], "a children's book: YouTube may treat the video as made for kids")
        PENDING_FILE.unlink(missing_ok=True)
        wipe_save_dir()
        pending = None
    if pending:
        done = {norm(p["title_en"]) for p in posted}
        try:
            if norm(pending["book"]["title_en"]) in done:
                pending = None
            else:
                attempts = int(pending.get("attempts", 0)) + (0 if STAGE["v"] == "prep" else 1)     # a preparation day is not a failed try
                if attempts > 3:
                    reject_book(rejected, pending["book"], "failed 3 times after the script was written")
                    pending = None
                else:
                    pending["attempts"] = attempts
                    save_json(PENDING_FILE, pending)
                    book, src, script = pending["book"], pending["src"], pending["script"]
                    defers = int(pending.get("defers", 0))
                    print(f"Resuming the saved script of '{book['title_en']}' (resume {attempts} of 3).", flush=True)
                    if not script.get("polished", True):                 # a draft: the checking and polishing steps are still to do
                        print("It is a draft: the viewer test, the fact check and the voice text are done now.", flush=True)
                        script = polish_script(script, book, src)
                        rechecked_now = True
                        pending["script"] = script
                        save_json(PENDING_FILE, pending)
                    elif defers > 0:                                      # it waited for a clean story check: the viewer test again
                        print(f"The story check is repeated (wait {defers} of {MAX_DEFERS}).", flush=True)
                        rechecked_now = True
                        words_before = " ".join(s_.get("narration_fa", "") for s_ in script["scenes"])
                        script = recheck_story(script, book, src)
                        if " ".join(s_.get("narration_fa", "") for s_ in script["scenes"]) != words_before:
                            script = align_visuals(script, book, src)     # the sentences changed: the pictures are planned again
                        pending["script"] = script
                        save_json(PENDING_FILE, pending)
        except GeminiQuotaExhausted:
            raise                       # the quota ended in a step of the saved script: it STAYS saved, the next run continues
        except GeminiBlocked as e:
            reject_book(rejected, pending["book"], f"Gemini blocked the prompt: {e}")
            pending = None
        except Exception as e:  # noqa: BLE001
            print("Saved script ignored:", e, flush=True)
            pending = None
        if not pending:
            PENDING_FILE.unlink(missing_ok=True)

    manual = None if pending else manual_next(posted, rejected)
    if manual:
        book, src, script = manual
        save_json(PENDING_FILE, {"book": book, "src": src, "script": script, "attempts": 0, "version": SCRIPT_VERSION,
                                 "date": date.today().isoformat()})
    if not pending and not manual:
        for _ in range(4):
            book, src = get_book_and_source(posted, rejected)
            print("Book:", book["title_en"], "| source:", src["url"].replace("\n", " + "), flush=True)
            plan = plan_length(src)
            print(f"Plan: {plan[0]}-{plan[1]} scenes, {plan[2]} words (from a {src['en_words']}-word Plot)",
                  flush=True)
            DRAFT_SAVER["fn"] = (lambda draft, _b=book, _s=src: save_json(
                PENDING_FILE, {"book": _b, "src": _s, "script": draft, "attempts": 0, "defers": 0,
                               "version": SCRIPT_VERSION, "date": date.today().isoformat()}))
            try:
                script = write_scenes(book, src, plan)
                break
            except GeminiBlocked as e:
                PENDING_FILE.unlink(missing_ok=True)          # the draft of a rejected book is not kept
                reject_book(rejected, book, f"Gemini blocked the prompt: {e}")
        else:
            raise RuntimeError("Gemini blocked 4 books in a row")
        save_json(PENDING_FILE, {"book": book, "src": src, "script": script, "attempts": 0, "version": SCRIPT_VERSION,
                                 "date": date.today().isoformat()})

    if book.get("author_fa"):                       # the spelling that Iranian readers know (never «لف تولستوی»)
        book["author_fa"] = fa_author(book.get("author_fa"), book.get("author_en"))
    elif fa_author("", book.get("author_en")):
        book["author_fa"] = fa_author("", book.get("author_en"))
    _o = next((x for x in script["scenes"] if x.get("part") == "open"), None)
    if _o is not None and title_missing(_o.get("narration_fa"), book):
        _q = split_open(_o.get("narration_fa"))[0]     # a saved script: the Persian title of the book must be in the title line
        _o["narration_fa"] = make_open(_q, open_line(book)) if _q else open_line(book)
        _o["spoken_fa"] = _o["narration_fa"]
        print("Opening line: the Persian title of the book was added to the title line.", flush=True)
    if script.get("visual_version") != VISUAL_VERSION:
        print("The pictures of this script are planned again (exact people, different looks, place from the sentence).",
              flush=True)
        script = align_visuals(script, book, src)
        if pending:
            pending["script"] = script
            save_json(PENDING_FILE, pending)
    (WORK / "azim_source.txt").write_text(src["text"], encoding="utf-8")
    if not CAST_SCENE:      # a saved script from an older run may still contain the portrait scene: remove it
        script["scenes"] = [sc for sc in script["scenes"] if not sc.get("cast_names")]
    scenes = script["scenes"]
    words = sum(len(s["narration_fa"].split()) for s in scenes)
    print(f"Script: {len(scenes)} scenes, {words} words, style: storybook (fixed)", flush=True)
    (WORK / "azim_script.json").write_text(json.dumps(script, ensure_ascii=False, indent=1), encoding="utf-8")
    (ROOT / "azim_last_script.json").write_text(json.dumps(script, ensure_ascii=False, indent=1), encoding="utf-8")
    (ROOT / "azim_last_source.txt").write_text(src["text"], encoding="utf-8")
    script["story_defers"] = defers
    REPORT_FILE.write_text(f"Book: {book['title_en']}\nSource: {src['url']}\n", encoding="utf-8")
    try:
        with open(REPORT_FILE, "a", encoding="utf-8") as f_:
            f_.write(story_report(script, book))
    except OSError:
        pass

    clean_, why_ = story_verdict(script)
    if not clean_ and defers < MAX_DEFERS and not rechecked_now:
        print(f"The story check is not clean ({why_}): one more viewer test right now (a wait costs a whole run).", flush=True)
        time.sleep(30)
        words_before = " ".join(s_.get("narration_fa", "") for s_ in script["scenes"])
        script = recheck_story(script, book, src)
        if " ".join(s_.get("narration_fa", "") for s_ in script["scenes"]) != words_before:
            script = align_visuals(script, book, src)
        script["story_defers"] = defers
        pend_now = load_json(PENDING_FILE, None)
        if pend_now:
            pend_now["script"] = script
            save_json(PENDING_FILE, pend_now)
        clean_, why_ = story_verdict(script)
    if not clean_ and defers < MAX_DEFERS:
        pend_ = load_json(PENDING_FILE, None) or {"book": book, "src": src, "attempts": 0, "version": SCRIPT_VERSION,
                                                  "date": date.today().isoformat()}
        pend_["script"] = script
        pend_["defers"] = defers + 1
        pend_["attempts"] = max(0, int(pend_.get("attempts", 0)) - 1)          # waiting is not a failure
        save_json(PENDING_FILE, pend_)
        print(f"The story check is not clean ({why_}): NO video is made now (no pictures, no voice are spent). The saved script is "
              f"checked again in the next run (wait {defers + 1} of {MAX_DEFERS}); after that it is posted as it is.", flush=True)
        set_status("⏳", f"ویدئو عمداً ساخته نشد: کنترل کیفیت داستان تمیز نبود ({why_}). فیلمنامهٔ «{book['title_en']}» ذخیره شد و "
                         "اجرای بعدی دوباره کنترلش می‌کند؛ بعد از آن در هر حال ساخته می‌شود.")
        status_line("گزارش کامل داستان در فایل azim_voice_report.txt (Artifacts پایین همین صفحه) است.")
        return
    if not clean_:
        print(f"The story check is still not clean ({why_}), but it waited {defers} runs: the video is made now.", flush=True)
    status_line("بررسی داستان: " + ("تمیز." if clean_ else f"هنوز ناتمیز ({why_}) ولی بعد از {defers} بار انتظار ساخته شد."))

    script = second_opinion(script, book, src)
    script = add_analysis(script, book, src)
    script = trim_closing(persian_edit(ensure_hook(script, book), book))
    if script.get("visual_version") != VISUAL_VERSION:
        script = align_visuals(script, book, src)
    rebeat(script["scenes"])
    scenes = script["scenes"]
    _pd = load_json(PENDING_FILE, None)
    if _pd and _pd.get("script") is not None:        # the finished script (with its analysis and picture plan) is saved for the next days
        _pd["script"] = script
        save_json(PENDING_FILE, _pd)
    # the voice alternates: female, male, female, male...
    last_voice = posted[-1].get("voice") if posted else None
    if last_voice in ("female", "male"):
        kind = "male" if last_voice == "female" else "female"
    else:
        kind = "female" if len(posted) % 2 == 0 else "male"
    print(f"Voice of this video: {kind}", flush=True)
    POSTED_REF[:] = posted
    _w = sum(len(x["narration_fa"].split()) for x in scenes)
    if _w < MIN_OK_WORDS:                       # free check BEFORE the voice: a too-short script is made longer, not rejected
        print(f"Length check: {_w} words, below {MIN_OK_WORDS}: the story scenes are told longer before the voice.", flush=True)
        script = expand_short_script(script, book, src, MIN_OK_WORDS + 30)
        if script.get("visual_version") != VISUAL_VERSION:
            script = align_visuals(script, book, src)
        scenes = script["scenes"]
        if pending:
            pending["script"] = script
            save_json(PENDING_FILE, pending)
    durs = None
    note_text, note_ready = ("" if STAGE["v"] == "prep" else text_note(book)), None
    for _try in range(1 if STAGE["v"] == "prep" else 3):
        if STAGE["v"] == "prep":
            break                                    # the voice is made on the final day (Gemini voice quota of that day)
        try:
            script = final_polish(script, book)
            scenes = script["scenes"]
            rebeat(scenes)
            if load_json(PENDING_FILE, None):
                save_json(PENDING_FILE, dict(load_json(PENDING_FILE, None), script=script))
            extra_ = [{"part": "personal", "narration_fa": note_text, "spoken_fa": note_text}] if note_text else []
            durs = make_voice(scenes + extra_, kind, script.get("names") or {},
                              wait_for_quota=True)
            if extra_:
                note_ready = (note_text, durs.pop())
            break
        except MainVoiceQuota as e:
            save_json(PENDING_FILE, note_voice_wait(load_json(PENDING_FILE, None)))
            print(f"WAIT: {e}. No video now and no backup voice: the script is kept and a later run (after 11:30 Iran time) "
                  "reads it with the main voice.", flush=True)
            set_status("⏳", f"سهمیهٔ رایگان صدای اصلی تمام شده: «{book['title_en']}» ذخیره شد و بعد از تازه‌شدن سهمیه ساخته می‌شود.")
            sys.exit(0)
        except TextNotReady as e:
            save_json(PENDING_FILE, note_voice_wait(load_json(PENDING_FILE, None)))
            print(f"WAIT: no strong model for the final Persian edit ({e}). No video now; a later run does it.", flush=True)
            set_status("⏳", f"ویرایش نهایی متن «{book['title_en']}» الان ممکن نشد؛ ذخیره شد و بعداً ساخته می‌شود.")
            sys.exit(0)
        except ScriptTooShort as e:
            if _try < 2:
                _w = sum(len(x["narration_fa"].split()) for x in scenes)
                print(f"Voice too short ({e}): length repair {_try + 1}, now {_w} words.", flush=True)
                before = [x["narration_fa"] for x in scenes]
                script = expand_short_script(script, book, src, int(_w * 1.3) + 30)
                if script.get("visual_version") != VISUAL_VERSION:
                    script = align_visuals(script, book, src)
                scenes = script["scenes"]
                if [x["narration_fa"] for x in scenes] != before:
                    continue
                print("Length repair changed nothing: the same text is not read again (no voice request is wasted).", flush=True)
            # no longer text is possible now: only here the book waits or is rejected (every video is longer than 8 minutes)
            pending = pending or load_json(PENDING_FILE, None)          # a script written in this run is saved only in the file
            if wait_for_main_voice(pending, VOICE_USED.get("engine")):
                pending["attempts"] = max(0, int(pending.get("attempts", 0)) - 1)    # a wait is not a failed try
                save_json(PENDING_FILE, pending)
                print(f"WAIT: {e} with the backup voice. The script is kept; a later run reads it with the Gemini voice.", flush=True)
                sys.exit(0)
            print(f"STOP: {e}. The book is rejected and the next run takes another book.", flush=True)
            reject_book(rejected, book, f"too short for an 8-minute video: {e}")
            save_json(REJECTED_FILE, rejected)
            PENDING_FILE.unlink(missing_ok=True)
            sys.exit(1)

    apply_skin(strip_jewelry(script.get("characters", []), str(src.get("text") or "")), str(src.get("text") or ""))
    apply_glasses(script.get("characters", []), str(src.get("text") or ""))     # a saved script of an older version gets its glasses too
    unique_scars(script.get("characters", []))                                   # one scar for one person only
    seed = int(time.time()) % 100000
    saved_pics_dir(book)
    cast_refs = make_cast_refs(script.get("characters", []), script.get("era_en", ""), book, seed)
    CAST_REFS.clear()
    CAST_REFS.update(cast_refs)
    try:
        make_place_refs(script.get("scenes", []), script.get("era_en", ""), seed)
    except ImageServiceUnavailable:
        raise
    except Exception as e:  # noqa: BLE001
        print(f"Place references skipped ({e}).", flush=True)
    n_pics = sum(len(sc.get("beats") or [1]) for sc in scenes)
    done_pics = 0
    last_img = None
    jobs = []
    cover_n = 0
    cover_pos = None                          # no book picture any more (user's decision, Nov 5, 2026)
    author_pos = (0, 0) if TITLE_CARDS else None      # the ONE writer picture: the first picture of the video
    if TITLE_CARDS and not script.get("author"):
        script["author"] = design_author(book, src)
        if pending:
            pending["script"] = script
            save_json(PENDING_FILE, pending)
    has_event = any(str(b.get("kind") or "event") == "event" for s in scenes for b in (s.get("beat_visuals") or []))
    events_by_id = {e["id"]: e for e in ((script.get("spine") or {}).get("events") or []) if isinstance(e, dict) and "id" in e}
    n_inf = infer_deaths(list(events_by_id.values()), script.get("characters", []))
    if n_inf:
        print(f"Deaths: {n_inf} event(s) had no list of the dead although a character is killed or dies in them: completed from the event text.", flush=True)
    dead = []                                       # first names (lower case) of the characters that died in an earlier picture

    def is_dead(name):
        w = death_key(name)
        return bool(w) and any(w == d_ or (len(w) > 3 and (w in d_ or d_ in w)) for d_ in dead)

    SRC_LOWER["t"] = (str(src.get("text") or "") + " " + json.dumps(script.get("spine") or {}, ensure_ascii=False)).lower()
    SEA_STORY["on"] = sea_story_of(scenes)
    SEA_STORY["vessel"] = vessel_of(scenes)
    ISLAND["on"] = False
    if SEA_STORY["on"]:
        print("Sea story: the pictures at sea get a boat, creatures in the water and no shore.", flush=True)
    for i, s in enumerate(scenes):
        beats = s.get("beats") or [s["narration_fa"]]
        bvs = s.get("beat_visuals") or []
        for j, beat in enumerate(beats):
            sc = dict(s)
            sc["narration_fa"] = beat
            sc["era_en"] = script.get("era_en", "")
            if j < len(bvs):
                sc["visual_en"] = bvs[j]["visual_en"]
                sc["hand"] = bool(bvs[j].get("hand"))
                sc["event_en"] = bvs[j].get("event_en", "")
                sc["roles"] = bvs[j].get("roles", {})
                sc["characters_present"] = bvs[j]["characters_present"]
                sc["kind"] = bvs[j].get("kind", "event")
                sc["must_show"] = bvs[j].get("must_show", [])
                sc["people_en"] = bvs[j].get("people_en", "")
                sc["emotion_en"] = bvs[j].get("emotion_en", "")
                sc["gentle_en"] = bvs[j].get("gentle_en", "")
                sc["creatures_en"] = bvs[j].get("creatures_en", [])
                if (_VIOLENT_ANY.search(" ".join([str(sc.get("visual_en") or ""), str(sc.get("event_en") or "")]))
                        and (not sc["hand"] or bvs[j].get("gentle_en"))
                        and not (SEA_STORY["on"] and at_sea(DIAC.sub("", beat)) and not re.search(r"\b(?:blood|corpse|dead bod|drown)", str(sc.get("visual_en") or ""), re.I))):
                    gentle_ = str(sc.get("gentle_en") or "").strip() or soften_violence(sc.get("visual_en"))
                    sc["visual_full_en"] = sc["visual_en"]
                    sc["visual_en"] = gentle_                       # the event told gently: the safety filter accepts it
                    sc["event_en"] = soften_violence(sc.get("event_en"))
                    sc["must_show"] = [soften_violence(x) for x in (sc.get("must_show") or [])]
                    sc["creatures_en"] = [soften_violence(x) for x in (sc.get("creatures_en") or [])]
                sc["others"] = bvs[j].get("others", [])
                if bvs[j].get("time_en"):          # the author's study or a library: not the time of the story
                    sc["era_en"] = bvs[j]["time_en"]
            elif not sc.get("visual_en"):          # no plan for this beat: the picture of its OWN part of the story
                sc["visual_en"] = ("Medium-wide shot. " + " ".join(str(s.get("action_en") or "").split()) + " Place: "
                                   + " ".join(str(s.get("setting_en") or "").split()))
                sc["event_en"] = " ".join(str(s.get("action_en") or "").split())
            for k_ in ("visual_en", "event_en", "people_en"):
                if sc.get(k_):
                    sc[k_] = strip_jewelry_text(sc[k_], str(src.get("text") or ""))
            if sc.get("hand"):      # hand-written picture: only the waist-up framing; guessing from words changed its event and faces
                frame_guard(sc, script.get("characters", []))
            else:
                grim_guard(sc, beat)
                inject_subjects(sc, beat, script.get("subjects"))
                inject_event(sc, beat)
                figurative_fix(sc, beat)               # «a monstrous storm»: the storm is drawn, never a monster
                monster_gate(sc, beat, script.get("characters", []))   # security forces / shadows of pursuers are men, never a monster
                prop_fix(sc, beat)                     # a needle only when the sentence names one
                river_fix(sc, beat)                    # a river is not the sea: no shark, no fish in the sky
                frame_guard(sc, script.get("characters", []))      # every picture with a person: waist-up shot, no legs, no feet, no shoes, no third leg
                flee_fix(sc, beat)                     # «escape from a failed love»: a sad slow walk, never a person running away
                child_guard(sc, beat, script.get("characters", []))      # a child only when the sentence names a child
                others_guard(sc, beat, script.get("characters", []))     # no unnamed people that the sentence never mentions
                sea_fix(sc, beat)                      # at sea: a boat under the people, creatures in the water, no shore, no merged faces
                if str(s.get("part") or "story") == "story":
                    island_fix(sc, beat)               # alone on a deserted island: nobody else, no street, no houses
                literal_fix(sc, beat)                  # no cane out of nowhere, a shelter is a building, real animals, one leg, old people look old
                new_guards(sc, beat, script.get("characters", []))   # octopus is not a shark, a dog is not a monster, kids are small, ship scale, wheel, legs, no signs, no empty scene
                dec6_guards(sc, beat, script.get("characters", []), s.get("narration_fa", ""))   # no boat nobody mentions, table legs, bare monster, adult hunter, three people
                dec14_guards(sc, beat, script.get("characters", []))   # nobody walks on water, a creature has one head and one body, a character is not drawn twice
            if dead and not any((events_by_id.get(x_) or {}).get("flashback") for x_ in (s.get("ev_ids") or [])):
                drop_dead_from_pic(sc, is_dead)    # a character who died in an earlier picture is never drawn again (alive)
            card_kind = None
            if TITLE_CARDS and (i, j) == author_pos:
                sc.update(author_library_plan(script.get("author")))
                sc["era_en"] = "the writer's own time"
            elif sc.get("kind") == "author" and script.get("author"):        # same writer, same gender in every picture
                a_ = script["author"]
                sc["visual_en"] = f"{sc.get('visual_en', '')} The writer (seen from behind) is {writer_look(a_)}."
                sc["people_en"] = f"exactly one person: the writer, a {a_.get('gender', 'person')}, seen from behind, nobody else"
            sc["place_en"] = place_text(sc, script.get("locations"))
            sc["look_sheets"] = [f"{c['name']}: {c['look_en']}" for c in script.get("characters", [])
                                 if isinstance(c, dict) and c.get("name") in (sc.get("characters_present") or [])]
            img = WORK / f"img_{i:02d}_{j}.jpg"
            reused = False
            def build(fix="", use_refs=True, limit=None, sc=sc, i=i):
                chars = script.get("characters", [])
                names = pick_present(chars, [n for n in (sc.get("characters_present") or [])], sc.get("people_cap"))
                rn = [n for n in names if n in cast_refs][:MAX_REFS] if use_refs else []
                sref = STYLE_REF["path"] if (STYLE_REF_GEN and use_refs and STYLE_REF["path"] and Path(STYLE_REF["path"]).exists() and sc.get("kind") != "author") else None
                if limit != PROMPT_WORDS and compact_ok(chars, sc):      # the long prompt was cut at 1900 characters (E127)
                    sref = None
                    prompt_ = compact_prompt(chars, sc, rn, fix)
                else:
                    prompt_ = build_prompt(FIXED_STYLE, chars, sc, fix, ref_names=rn, limit=limit, style_ref=bool(sref))
                refs_ = [cast_refs[n] for n in rn] + ([str(sref)] if sref else [])
                pr_ = PLACE_REF_OF.get(i) if use_refs and REDRAW["round"] < 2 else None
                if pr_ and len(refs_) < 4 and sc.get("kind") != "author" and Path(pr_).exists():
                    refs_.append(str(pr_))
                    prompt_ += " " + PLACE_NOTE
                return (prompt_, refs_)

            def safe_build(level, limit=None, sc=sc):
                """Gentler wordings for a picture the safety filter refused (positive words only)."""
                era = str(sc.get("era_en") or "").split(". Clothing of that time")[0]
                gentle = str(sc.get("gentle_en") or "").strip() or soften_violence(sc.get("visual_en"))
                if level == 1:       # the SAME event told gently (threat and result, no gore)
                    sc2 = dict(sc, visual_en=gentle, event_en=soften_violence(sc.get("event_en")),
                               must_show=[soften_violence(x) for x in (sc.get("must_show") or [])])
                    return build_prompt(FIXED_STYLE, script.get("characters", []), sc2, "", ref_names=[],
                                        limit=max((limit or PROMPT_WORDS) - 10, 60))
                if level == 2 and gentle:    # the same event, wide: the creature stays large, the people are small
                    return (f"Wide hand-drawn pencil sketchbook illustration, the creature large and the people small, natural head size: {_trim_words(gentle, 45)}. "
                            f"Setting: {_trim_words(str(sc.get('era_en') or ''), 25)}. Style: "
                            f"{', '.join(FIXED_STYLE.split(', ')[:4])}. Horizontal 16:9 composition, {CLEAN_SHORT}")
                art_s = ", ".join(FIXED_STYLE.split(", ")[:4])
                cr = [soften_violence(x) for x in (sc.get("creatures_en") or []) if str(x).strip()][:2]
                if cr:           # the creature and the place of the story, no people: a safe picture that still shows the subject
                    return (f"Hand-drawn pencil sketchbook illustration, no people: {'; '.join(_trim_words(x, 30) for x in cr)}. "
                            f"Setting: {_trim_words(era, 40)}. Style: {art_s}. Horizontal 16:9 composition, wide framing, "
                            f"the creature large in the middle, atmospheric detailed environment, {CLEAN_SHORT}")
                if sc.get("characters_present") or sc.get("others"):          # the event is NEVER replaced by an empty quiet place
                    return (f"Hand-drawn pencil sketchbook illustration, wide shot, at most two people with whole bodies, two arms and two legs each, "
                            f"a gentle storybook moment of this event: {_trim_words(gentle or str(sc.get('event_en') or ''), 40)}. "
                            f"Setting: {_trim_words(era, 40)}. Style: {art_s}. Horizontal 16:9 composition, {CLEAN_SHORT}")
                return (f"Hand-drawn pencil sketchbook illustration of a calm, quiet place in a peaceful moment. "
                        f"Setting: {_trim_words(era, 40)}. Style: {art_s}. Horizontal 16:9 composition, wide framing, "
                        f"soft warm light, {CLEAN_SHORT}")

            saved_img = SAVE_DIR / img.name
            try:
                if saved_img.exists():
                    shutil.copy(saved_img, img)          # drawn in an earlier run: not drawn (and paid for) again
                    print(f"Picture {i}.{j}: taken from the earlier run.", flush=True)
                else:
                    if (KEY_WAIT and key_events_of(s, script.get("spine")) and HIRES["n"] < HI_MAX and not HIRES["bad"] and _STATE["klein_ok"]
                            and sc.get("kind") != "author" and cf_ledger_remaining() <= HI_MIN_LEFT):
                        raise ImageServiceUnavailable("the free neurons left today are kept for the key pictures of the story: "
                                                      "the run continues after the quota resets (00:00 UTC)")
                    HIRES["on"] = bool(key_events_of(s, script.get("spine")) and HIRES["n"] < HI_MAX and not HIRES["bad"]
                                       and cf_ledger_remaining() > HI_MIN_LEFT and _STATE["klein_ok"] and not sc.get("kind") == "author")
                    if HIRES["on"]:
                        HIRES["n"] += 1
                    try:
                        make_image(build, img, seed + i * 10 + j, n_pics - done_pics - 1, safe_build=safe_build)
                        if HIRES["on"] and cf_ledger_remaining() > HI_MIN_LEFT:       # a key picture is drawn several times; the best one is kept
                            try:
                                key_picture_rounds(sc, build, img, seed + i * 10 + j)
                            except ImageServiceUnavailable:
                                pass
                            except GeminiQuotaExhausted:
                                print(f"Key picture {i}.{j}: Gemini quota finished, the first version is kept.", flush=True)
                            except Exception as e_:  # noqa: BLE001
                                print(f"More versions of picture {i}.{j} skipped: {str(e_)[:80]}", flush=True)
                    finally:
                        HIRES["on"] = False
                    keep_saved(img, img.name)
            except ImageServiceUnavailable:
                raise
            except Exception as e:  # noqa: BLE001
                if last_img is None:
                    raise
                # one failed picture must not lose the whole video: reuse the previous picture
                print(f"WARNING: image {i}.{j} failed ({e}); reusing the previous picture.", flush=True)
                shutil.copy(last_img, img)
                reused = True
            jobs.append({"img": img, "sc": sc, "seed": seed + i * 10 + j, "reused": reused,
                         "build": build, "card": card_kind})
            last_img = img
            if STYLE_REF["path"] is None and not reused and sc.get("characters_present"):
                try:
                    sh(["ffmpeg", "-y", "-loglevel", "error", "-i", img.name, "-vf", f"scale={REF_SIDE}:{REF_SIDE}:force_original_aspect_ratio=decrease", "azim_style_ref.jpg"], cwd=WORK)
                    STYLE_REF["path"] = WORK / "azim_style_ref.jpg"
                except Exception as e:  # noqa: BLE001
                    print(f"Style reference not made ({e}).", flush=True)
            done_pics += 1
            if DEATH_FA.search(DIAC.sub("", beat)):         # the beat tells the death: the dead is gone from the NEXT picture of this scene already
                for eid_ in (s.get("ev_ids") or []):
                    for nm_ in ((events_by_id.get(eid_) or {}).get("dies") or []):
                        w_ = death_key(nm_)
                        if w_ and re.search(rf"(?<![A-Za-z]){re.escape(w_)}(?![A-Za-z])", beat, re.I) and w_ not in dead:
                            dead.append(w_)
        for eid_ in (s.get("ev_ids") or []):        # after this scene: whoever dies in it is gone from all later pictures
            for nm_ in ((events_by_id.get(eid_) or {}).get("dies") or []):
                w_ = death_key(nm_)
                if w_ and w_ not in dead:
                    dead.append(w_)
    if IMAGE_CHECK:
        check_and_fix_images(jobs)
    if STAGE["v"] == "prep":
        for j_ in jobs:                                # the checked / redrawn pictures are what the final day starts from
            if Path(j_["img"]).exists():
                keep_saved(j_["img"], Path(j_["img"]).name)
        _pd = load_json(PENDING_FILE, None)
        if _pd:
            _pd["prep_done_date"] = datetime.now(IRAN_TZ).date().isoformat()
            save_json(PENDING_FILE, _pd)
        ask_personal_note(book, script)                  # one Persian question to the owner: his own opinion goes into the video
        print(f"Preparation done: script, analysis and {len(jobs)} checked pictures are saved for the next day.", flush=True)
        set_status("🧩", f"آماده‌سازی «{book['title_en']}» انجام شد (متن + تصاویر). ویدیو در نوبت بعدی کامل و منتشر می‌شود.")
        return
    make_title_cards(jobs, book)          # after the check: the cards use the best version of the story pictures
    stamp_painting(jobs)                  # "Samurai Reader" in red on the painting of the writer picture

    JOBS_FOR_THUMB[:] = [j for j in jobs if not j.get("card")]
    final = WORK / "azim_final.mp4"
    add_personal_scene(scenes, durs, book, kind, script, ready=note_ready)      # the owner's own note, last scene (only when he sent one)
    total = build_video(scenes, durs, final, script.get("names") or {},
                        cast=cast_card_entries(script.get("characters"), CAST_REFS))
    print(f"video length = {total:.1f}s, size = {final.stat().st_size / 1e6:.1f} MB", flush=True)

    _tfa, _ten = str(book.get("title_fa") or "").strip(), str(book["title_en"]).strip()
    _title = f"{_tfa} ({_ten})" if (_tfa and re.search(r"[A-Za-z]", _ten) and norm(_tfa) != norm(_ten)) else (_tfa or _ten)    # the English original beside the Persian title: no doubt about which book
    head_ = f"{_title}\n{book.get('author_fa') or book['author_en']}"
    caption = f"{head_}\n\n{attribution_text(src)}"[:1000]     # short and complete: everything is in the caption, no reply under the video
    caption_full = caption                                       # Instagram gets the same short caption
    write_youtube_files(book, src, script, final, total)
    wait_for_publish_time()
    msg_id = send_video(telegram_copy(final, total), caption)
    try:                                   # Instagram: any problem here is only printed, the video is already in the channel
        if IG_USER_ID and IG_TOKEN and os.environ.get("AZIM_IG") == "1":      # off: the video is now horizontal (YouTube); Reels need vertical
            post_instagram(instagram_cut(final, kind), caption_full)
            status_line("اینستاگرام: ریلز منتشر شد.")
        else:
            status_line("اینستاگرام: غیرفعال است (ویدیو افقی و برای یوتیوب است).")
    except Exception as e:  # noqa: BLE001
        print(f"Instagram skipped: {e}", flush=True)
        status_line(f"اینستاگرام: منتشر نشد ({str(e)[:140]}).")

    posted.append({"title_en": book["title_en"], "title_fa": book.get("title_fa") or "",
                   "type": "novel", "voice": kind, "engine": VOICE_USED["engine"], "date_pt": pacific_today(), "wiki": src["title"], "date": date.today().isoformat(),
                   "posted_at": datetime.now(IRAN_TZ).isoformat(timespec="minutes")})
    save_json(POSTED_FILE, posted)
    mark_personal_used(book)
    try:                                   # the website page: any problem here is only printed, the video is already posted
        cover_ = next((j["img"] for j in jobs if not j.get("card") and Path(j["img"]).exists()),
                      next((j["img"] for j in jobs if Path(j["img"]).exists()), None))
        publish_site_page(book, src, scenes, cover_)
    except Exception as e:  # noqa: BLE001
        print(f"Website page skipped: {e}", flush=True)
    PENDING_FILE.unlink(missing_ok=True)
    wipe_save_dir()
    shutil.rmtree(WORK, ignore_errors=True)
    set_status("✅", f"ویدئوی «{book.get('title_fa') or book['title_en']}» ({book['title_en']}) در کانال منتشر شد.")
    status_line(f"صدا: {kind} / موتور {VOICE_USED.get('engine')}")
    status_line(f"منبع: {src['url'].splitlines()[0]}")
    print("Done.")


# ---------------------------------------------------------------- the fixed samurai painting (original artwork + its red signature)
# A PNG with transparent shadow, written to the work folder by painting_file(). Never edit: it must stay identical in every video.
_PAINTING_B64 = (
    "/9j/4AAQSkZJRgABAQAAAQABAAD/6xaJSlACEQAAAAEAABZ/anVtYgAAAB5qdW1kYzJwYQARABCAAACqADibcQNjMnBhAAAAFllqdW1iAAAAR2"
    "p1bWRjMm1hABEAEIAAAKoAOJtxA3VybjpjMnBhOjA3OGJjNjQzLTgzNDAtNDc4Yi04YWM5LTlmNTQ3M2JiY2Q1NwAAAAOUanVtYgAAAClqdW1k"
    "YzJhcwARABCAAACqADibcQNjMnBhLmFzc2VydGlvbnMAAAAAuWp1bWIAAABEanVtZGNib3IAEQAQgAAAqgA4m3ETYzJwYS5pbmdyZWRpZW50Ln"
    "YzAAAAABhjMnNo+1tJ7hEIH7yPLyAan0nmEgAAAG1jYm9yo2lkYzpmb3JtYXRqaW1hZ2UvanBlZ2ppbnN0YW5jZUlEeCx4bXA6aWlkOmMxOTBk"
    "OGY0LTQwZjMtNDlmYS05YjkyLTc5MTI5ZTgzMDIzNWxyZWxhdGlvbnNoaXBocGFyZW50T2YAAAHianVtYgAAAEFqdW1kY2JvcgARABCAAACqAD"
    "ibcRNjMnBhLmFjdGlvbnMudjIAAAAAGGMyc2gSqzZyOM4S+cStQDaizxwEAAABmWNib3KiZ2FjdGlvbnOComZhY3Rpb25rYzJwYS5vcGVuZWRq"
    "cGFyYW1ldGVyc6FraW5ncmVkaWVudHOBomN1cmx4LXNlbGYjanVtYmY9YzJwYS5hc3NlcnRpb25zL2MycGEuaW5ncmVkaWVudC52M2RoYXNoWC"
    "C1nsn0bnilwoc9Y9YLF3ss6n+SITeNjH93+FnHmITE6KRmYWN0aW9ueB1jb20uYW50aHJvcGljLmNsYXVkZS5wcm92aWRlZGpwYXJhbWV0ZXJz"
    "oXgfY29tLmFudGhyb3BpYy5vcmlnaW4tY29uZmlkZW5jZWd1bmtub3dua2Rlc2NyaXB0aW9ueGZDbGF1ZGUgcHJvdmlkZWQgdGhpcyBmaWxlIG"
    "F0IHRoZSByZXF1ZXN0IG9mIGEgdXNlciBhbmQgbWF5IGhhdmUgY3JlYXRlZCBvciBtb2RpZmllZCB0aGUgZmlsZSBjb250ZW50cy5tc29mdHdh"
    "cmVBZ2VudKFkbmFtZWZDbGF1ZGVyYWxsQWN0aW9uc0luY2x1ZGVk9QAAAMhqdW1iAAAAQGp1bWRjYm9yABEAEIAAAKoAOJtxE2MycGEuaGFzaC"
    "5kYXRhAAAAABhjMnNo8CyldtZPirYOjGll4kHvjQAAAIBjYm9ypWNhbGdmc2hhMjU2Y3BhZE4AAAAAAAAAAAAAAAAAAGRoYXNoWCAXR7vAFDBx"
    "SgfuZkDQnEu4AqpZQQr6iJa2Ld+ze/JanmRuYW1lbmp1bWJmIG1hbmlmZXN0amV4Y2x1c2lvbnOBomVzdGFydBRmbGVuZ3RoGRaLAAACPmp1bW"
    "IAAAAnanVtZGMyY2wAEQAQgAAAqgA4m3EDYzJwYS5jbGFpbS52MgAAAAIPY2JvcqVjYWxnZnNoYTI1NmlzaWduYXR1cmV4TXNlbGYjanVtYmY9"
    "L2MycGEvdXJuOmMycGE6MDc4YmM2NDMtODM0MC00NzhiLThhYzktOWY1NDczYmJjZDU3L2MycGEuc2lnbmF0dXJlamluc3RhbmNlSUR4LHhtcD"
    "ppaWQ6OTBhMDc2NTAtZDQwMi00YTVjLTg3MTktMWQ5MjcxMTc2MjllcmNyZWF0ZWRfYXNzZXJ0aW9uc4OiY3VybHgtc2VsZiNqdW1iZj1jMnBh"
    "LmFzc2VydGlvbnMvYzJwYS5pbmdyZWRpZW50LnYzZGhhc2hYILWeyfRueKXChz1j1gsXeyzqf5IhN42Mf3f4WceYhMToomN1cmx4KnNlbGYjan"
    "VtYmY9YzJwYS5hc3NlcnRpb25zL2MycGEuYWN0aW9ucy52MmRoYXNoWCAiO1aa1ATdpsbixEI58rlXUa1T8lolcSXOkwTpyImXkaJjdXJseClz"
    "ZWxmI2p1bWJmPWMycGEuYXNzZXJ0aW9ucy9jMnBhLmhhc2guZGF0YWRoYXNoWCCdg75JccbHc12vHo0gZIwLR1Dow9c52Zm/4A8y6a4lI3RjbG"
    "FpbV9nZW5lcmF0b3JfaW5mb6NkbmFtZW9BbnRocm9waWMgRmlsZXNndmVyc2lvbmUxLjAuMGtzcGVjVmVyc2lvbmUyLjQuMAAAEDhqdW1iAAAA"
    "KGp1bWRjMmNzABEAEIAAAKoAOJtxA2MycGEuc2lnbmF0dXJlAAAAEAhjYm9y0oRZAhKiASYYIVkCCjCCAgYwggGNoAMCAQICFEDloAruwjnQvr"
    "iD+gZCBT1nVRMAMAoGCCqGSM49BAMDMEkxFzAVBgNVBAoTDkFudGhyb3BpYywgUEJDMS4wLAYDVQQDEyVBbnRocm9waWMgQ29udGVudCBDcmVk"
    "ZW50aWFscyBSb290IENBMB4XDTI2MDgwNzE4NDM1NloXDTI4MDgwNjE5NDM1NlowRDEXMBUGA1UEChMOQW50aHJvcGljLCBQQkMxKTAnBgNVBA"
    "MTIEFudGhyb3BpYyBDbGF1ZGUgQ29udGVudCBTaWduaW5nMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEmHoKa8tQGAUU1TS9QqU5W0Tp2N3X"
    "svlK7BfQt6YWKwEzd2R3/dzKPEUDdCjlLjp9fT+KFjRVnuZ9v0oXvTe3k6NYMFYwDgYDVR0PAQH/BAQDAgeAMBUGA1UdJQQOMAwGCisGAQQBg+"
    "heAgEwDAYDVR0TAQH/BAIwADAfBgNVHSMEGDAWgBTOUeIEgU5kWyP448TPmj6cwddcwjAKBggqhkjOPQQDAwNnADBkAjAxcx0UngF60stVjs5G"
    "4T2eiptsBk5mf9oCtfJPAUBl8qs/PEXa8+gk1/X5QJ2DVcYCMHBfXN31YapiSqYvlIWrDVDJKOvXMl+kkz37Wt0PBI8sw486Mq6JeOhT+lRR4b"
    "1HCaFjcGFkWQ2eAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA9lhAk+e/5ZL0idmb4z45s8t7u+BhU41sJ38cJJyGvRYPwaBcrhu73VixCk47jpIXxSTc"
    "xwnGv1722lISeJnKldksHv/bAEMAAgEBAQEBAgEBAQICAgICBAMCAgICBQQEAwQGBQYGBgUGBgYHCQgGBwkHBgYICwgJCgoKCgoGCAsMCwoMCQ"
    "oKCv/bAEMBAgICAgICBQMDBQoHBgcKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCv/AABEIAt0BogMB"
    "IgACEQEDEQH/xAAfAAABBQEBAQEBAQAAAAAAAAAAAQIDBAUGBwgJCgv/xAC1EAACAQMDAgQDBQUEBAAAAX0BAgMABBEFEiExQQYTUWEHInEUMo"
    "GRoQgjQrHBFVLR8CQzYnKCCQoWFxgZGiUmJygpKjQ1Njc4OTpDREVGR0hJSlNUVVZXWFlaY2RlZmdoaWpzdHV2d3h5eoOEhYaHiImKkpOUlZaX"
    "mJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4eLj5OXm5+jp6vHy8/T19vf4+fr/xAAfAQADAQEBAQEBAQEBAAAAAAAAAQ"
    "IDBAUGBwgJCgv/xAC1EQACAQIEBAMEBwUEBAABAncAAQIDEQQFITEGEkFRB2FxEyIygQgUQpGhscEJIzNS8BVictEKFiQ04SXxFxgZGiYnKCkq"
    "NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqCg4SFhoeIiYqSk5SVlpeYmZqio6Slpqeoqaqys7S1tre4ubrCw8TFxsfIyc"
    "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"
)


def quota_wait_is_normal(exc):
    """On a preparation day a finished free picture quota only means "continue tomorrow": the run is not marked as failed
    (no error e-mail). On a video day it still counts as a failure, because the video was not published."""
    return STAGE["v"] == "prep" and any(x in str(exc) for x in ("daily free quota", "free neurons left today"))


if __name__ == "__main__":
    try:
        try:
            main()
        except GeminiQuotaExhausted as exc:
            print(f"STOP: the daily Gemini quota is finished for every model ({exc}). "
                  "No video now; the next run continues.", flush=True)
            set_status("⏸️", "سهمیهٔ روزانهٔ رایگان Gemini تمام شد؛ ویدئویی ساخته نشد. فیلمنامهٔ نیمه‌کاره (اگر نوشته شده) ذخیره است و اجرای بعدی ادامه می‌دهد.")
            pend = load_json(PENDING_FILE, None)
            if pend and int(pend.get("attempts", 0)) > 0:      # this stop is not the book's fault
                pend["attempts"] = int(pend["attempts"]) - 1
                save_json(PENDING_FILE, pend)
            sys.exit(1)
        except ImageServiceUnavailable as exc:
            print(f"STOP: no good picture can be made now ({exc}). No video is posted with bad pictures; "
                  "the finished script is saved and the next run continues with it.", flush=True)
            set_status("⏸️", f"تصویر خوب ساخته نشد ({str(exc)[:160]}). ویدئوی بد منتشر نمی‌شود؛ فیلمنامه ذخیره است و اجرای بعدی ادامه می‌دهد.")
            if "daily free quota" in str(exc):
                SAVE_DIR.mkdir(parents=True, exist_ok=True)
                save_json(CF_STATE_FILE, {"exhausted_utc_date": datetime.now(timezone.utc).date().isoformat()})
            pend = load_json(PENDING_FILE, None)
            if pend and int(pend.get("attempts", 0)) > 0:      # this stop is not the book's fault
                pend["attempts"] = int(pend["attempts"]) - 1
                save_json(PENDING_FILE, pend)
            sys.exit(0 if quota_wait_is_normal(exc) else 1)
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001
            set_status("❌", f"اجرا با خطا تمام شد: {type(exc).__name__}: {str(exc)[:200]}")
            raise
    finally:
        write_run_summary()
