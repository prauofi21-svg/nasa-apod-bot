#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NASA APOD -> Telegram channel automation (Persian-only posts).

Fetches NASA's Astronomy Picture of the Day (image or video), translates the
title and explanation into sweet, engaging Persian with an LLM (Groq / xAI —
see llm_translator.py), and posts it to the Telegram channel as a clean
Persian-only post: a minimal professional caption (series title, emoji,
Persian title, Jalali date, credit, 2-4 hashtags) followed by the Persian
explanation message. No links, no English text (proper names excepted).

Designed to run for free on GitHub Actions, with de-duplication via a state
file so an APOD is never posted twice for the same day. If the Persian
translation cannot be produced, the run FAILS on purpose so the backup cron
run retries later (the channel policy is: Persian only, never English).

Command line:
    python nasa_apod_bot.py                post today's APOD to the channel
    python nasa_apod_bot.py --dry-run      build the post locally, do not send
    python nasa_apod_bot.py --force        re-post even if already posted today
    python nasa_apod_bot.py --detect-chat  show chat IDs visible to your bot

Required environment variables (stored as GitHub Secrets):
    TELEGRAM_BOT_TOKEN   bot token from @BotFather
    TELEGRAM_CHAT_ID     channel chat id (looks like -1001234567890)
    NASA_API_KEY         personal key from https://api.nasa.gov/
    GROK_API_KEY         LLM API key (Groq or xAI) for the Persian translation

Optional environment variables:
    CHANNEL_SIGNATURE       channel handle appended to the end of every
                            post, exactly two lines below the last word
                            (default: "@daily_sciences")
    SEND_VIDEO_IF_POSSIBLE  "true" (default) / "false" — upload the real video
                            file on video days (falls back to preview image)
    STATE_FILE              de-duplication state path (default: state.json)
    FORCE_POST              "true" — same as the --force flag
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import mimetypes
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse

import requests

try:
    import yt_dlp  # optional — only needed on video days
    YTDLP_AVAILABLE = True
except ImportError:
    YTDLP_AVAILABLE = False

try:
    from llm_translator import ask_llm, parse_json_obj, review_translation
    from persian_utils import parse_hashtags, pick_emoji, pretty_date_fa, has_persian
    TRANSLATION_AVAILABLE = True
except ImportError:
    TRANSLATION_AVAILABLE = False

# --------------------------------------------------------------------------- #
#  Configuration                                                               #
# --------------------------------------------------------------------------- #

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
NASA_API_KEY = os.environ.get("NASA_API_KEY", "").strip()

CHANNEL_SIGNATURE = os.environ.get("CHANNEL_SIGNATURE", "@daily_sciences").strip()
SEND_VIDEO_IF_POSSIBLE = os.environ.get(
    "SEND_VIDEO_IF_POSSIBLE", "true"
).strip().lower() in ("1", "true", "yes", "on")
STATE_FILE = os.environ.get("STATE_FILE", "state.json").strip()

APOD_API_URL = "https://api.nasa.gov/planetary/apod"

MAX_CAPTION_LEN = 1024               # Telegram photo/video caption limit
MAX_MESSAGE_LEN = 4096               # Telegram text message limit
MAX_FILE_SIZE = 48 * 1024 * 1024     # stay under Telegram's 50 MB upload limit

HTTP_TIMEOUT = (30, 60)              # (connect, read) seconds
UPLOAD_TIMEOUT = (30, 300)           # file uploads get a longer window
NASA_RETRIES = 12                    # legacy cap — fetch_apod uses its own cycle logic
TG_RETRIES = 5

log = logging.getLogger("apod-bot")


# --------------------------------------------------------------------------- #
#  Channel signature                                                            #
# --------------------------------------------------------------------------- #

def append_signature(text: str) -> str:
    """
    Append the channel handle exactly two lines below the last word
    (one blank line in between), e.g.:

        ...آخرین کلمهٔ پست

        @daily_sciences

    The handle is kept plain (no dash, no quotes) so Telegram renders it as
    a clickable link to the channel. Empty text or an empty signature
    setting returns the text unchanged.
    """
    text = (text or "").rstrip()
    if not CHANNEL_SIGNATURE or not text:
        return text
    return f"{text}\n\n{CHANNEL_SIGNATURE}"


def fit_caption(text: str) -> str:
    """
    Same as append_signature, but safe for media captions: it reserves room
    for the handle and truncates the body (never the handle) so the final
    caption always stays within Telegram's caption limit.
    """
    text = (text or "").rstrip()
    reserve = len(CHANNEL_SIGNATURE) + 2 if CHANNEL_SIGNATURE else 0
    if reserve and len(text) + reserve > MAX_CAPTION_LEN:
        text = text[: MAX_CAPTION_LEN - reserve - 1].rstrip() + "…"
    return append_signature(text)


# --------------------------------------------------------------------------- #
#  Post text builders                                                          #
# --------------------------------------------------------------------------- #

def pretty_date(iso_date: str) -> str:
    """'2026-09-18' -> 'September 18, 2026'."""
    try:
        dt = datetime.strptime(iso_date, "%Y-%m-%d")
        return f"{dt:%B} {dt.day}, {dt.year}"
    except (TypeError, ValueError):
        return iso_date or ""


def _watch_url(url: str) -> str:
    """Normalize a player/embed URL into a user-friendly watch URL.

    On YouTube-embed video days the scraped URL is an /embed/ player link;
    readers get a cleaner experience from the canonical watch URL. Direct
    file URLs (self-hosted MP4 days) and foreign URLs pass through as-is.
    """
    url = (url or "").strip()
    m = re.search(r"youtube\.com/embed/([A-Za-z0-9_-]{6,})", url)
    if m:
        return f"https://www.youtube.com/watch?v={m.group(1)}"
    m = re.search(r"youtu\.be/([A-Za-z0-9_-]{6,})", url)
    if m:
        return f"https://www.youtube.com/watch?v={m.group(1)}"
    m = re.search(r"youtube\.com/watch\?v=([A-Za-z0-9_-]{6,})", url)
    if m:
        return f"https://www.youtube.com/watch?v={m.group(1)}"
    m = re.search(r"player\.vimeo\.com/video/(\d+)", url)
    if m:
        return f"https://vimeo.com/{m.group(1)}"
    if url.lower().startswith("http"):
        return url
    return ""


def build_header(apod: dict, video_preview: bool = False) -> str:
    """Compact header used as the media caption on long posts."""
    lines = [
        "🌌 Astronomy Picture of the Day",
        "━━━━━━━━━━━━━━━━━━━━",
        f"✨ {(apod.get('title') or 'Untitled').strip()}",
        f"📅 {pretty_date(apod.get('date', ''))}",
    ]
    credit = " ".join((apod.get("copyright") or "").split())
    if credit:
        lines.append(f"🔭 Credit: {credit}")
    if video_preview:
        lines.append("🎞 Today's APOD is a video — preview image shown.")
        watch = _watch_url(apod.get("url") or "")
        if watch:
            lines.append(f"▶️ Watch the video: {watch}")
    header = "\n".join(lines)
    if len(header) > MAX_CAPTION_LEN:
        header = header[: MAX_CAPTION_LEN - 1] + "…"
    return header


APOD_META_RE = re.compile(
    r"(?i)(apod\.nasa\.gov|science\.nasa\.gov|\bnew\s+apod\s+site\b"
    r"|\bapod'?s?\s+e-?mail\b|\bapod\s+submissions?\b"
    r"|\btomorrow'?s?\s+(?:picture|image|photo)\b)"
)

# Formulaic APOD meta notes, cut from the explanation BEFORE sentence-level
# filtering. NASA's website serves them with irregular punctuation (e.g.
# "... has moved : From apod.nasa.gov to science.nasa.gov/apod"), which the
# sentence filter alone cannot split cleanly. Order matters: the site-move
# note must go before "Please see" so domains are never half-eaten.
APOD_META_SUBS = [
    # "APOD's email (address) for image submissions has changed."
    re.compile(r"(?i)\s*\bAPOD'?s?\s+e-?mail\b[^.!?]*(?:[.!?]+\s*|\s*$)"),
    # "APOD's main NASA site has moved: from apod.nasa.gov to science.nasa.gov/apod"
    re.compile(
        r"(?i)\s*\bAPOD'?s?\s+main\s+(?:NASA\s+)?site\b[^.!?]*?\bmoved\b"
        r"[^.!?]*?(?:from\s+)?\S*nasa\.gov\S*"
        r"(?:\s*to\s*\S*nasa\.gov\S*)?[.!?]*\s*"
    ),
    # "Please see: APOD Submissions"
    re.compile(r"(?i)\s*\bPlease\s+see\b[^.!?]*(?:[.!?]+\s*|\s*$)"),
    # trailer: "Tomorrow's picture: <clue>" (always the final note)
    re.compile(r"(?i)\s*\bTomorrow'?s?\s+(?:picture|image|photo)\b\s*:?.*$"),
]


def strip_apod_meta(text: str) -> str:
    """
    Remove APOD website meta notes (site-move / email-change / submission
    notes and the "Tomorrow's picture" trailer) — irrelevant noise that must
    never reach the Persian translation.
    """
    text = text or ""
    for sub in APOD_META_SUBS:
        text = sub.sub(" ", text)
    # collapse runs of spaces/tabs (but keep paragraph newlines intact —
    # normalize_explanation relies on them surviving meta stripping)
    text = re.sub(r"[^\S\n]+", " ", text).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    if not APOD_META_RE.search(text):
        return text
    sentences = re.split(r"(?<=[.!?])\s+", text)
    kept = [s for s in sentences if not APOD_META_RE.search(s)]
    return " ".join(kept).strip()


def normalize_explanation(text: str) -> str:
    """
    Tidy NASA's explanation text: drop website meta notes, then turn NASA's
    space-run paragraph separators into real paragraph breaks.
    """
    text = (text or "").strip()
    # 3+ spaces mark NASA's paragraph separators — convert BEFORE meta
    # stripping, which collapses whitespace runs.
    text = re.sub(r"[ \t]{3,}", "\n\n", text)
    text = strip_apod_meta(text)
    text = re.sub(r"[ \t]{2,}", " ", text)      # leftover double spaces
    text = re.sub(r"\n{3,}", "\n\n", text)      # too many blank lines
    return text.strip()


def build_full_post(apod: dict, video_preview: bool = False) -> str:
    """The complete post text (header + explanation + optional signature)."""
    parts = [build_header(apod, video_preview)]
    explanation = normalize_explanation(apod.get("explanation"))
    if explanation:
        parts.append(explanation)
    if CHANNEL_SIGNATURE:
        parts.append(CHANNEL_SIGNATURE)
    return "\n\n".join(parts)


def build_persian_header(apod: dict, translation: dict, video_preview: bool = False) -> str:
    """
    Persian-only media caption: series title, emoji + Persian title,
    Jalali date, credit, and a minimal set of hashtags.
    """
    lines = ["🌌 عکس نجومی روز ناسا", ""]
    lines.append(f"{translation['emoji']} {translation['title_fa'].strip()}")
    lines.append("")
    date_fa = pretty_date_fa(apod.get("date", ""))
    if date_fa:
        lines.append(f"📅 {date_fa}")
    credit = " ".join((apod.get("copyright") or "").split())
    if credit:
        lines.append(f"🔭 اعتبار: {credit}")
    if video_preview:
        lines.append("🎞 موضوع امروز یک ویدئو است؛ تصویر بالا پیش‌نمایشی از آن است.")
        watch = _watch_url(apod.get("url") or "")
        if watch:
            lines.append(f"▶️ تماشای ویدئو: {watch}")
    tags = translation.get("hashtags") or []
    if tags:
        lines.append("")
        lines.append(" ".join(tags))
    # channel handle: exactly two lines below the last word, never truncated
    return fit_caption("\n".join(lines))


APOD_TRANSLATION_SYSTEM = (
    "You are a professional Persian (Farsi) science writer for a popular "
    "Iranian Telegram science channel. You always answer with valid JSON "
    "only — no commentary, no markdown fences."
)

DEFAULT_APOD_EMOJI = "🌌"
DEFAULT_APOD_TAGS = ["#نجوم", "#ناسا"]


def translate_apod(apod: dict):
    """
    Translate the APOD into flawless, sweet Persian (two passes: translator
    + strict Persian editor) and pick an emoji + hashtags.

    Returns {'title_fa', 'explanation_fa', 'emoji', 'hashtags'} or None on
    any failure. Real runs treat None as fatal (Persian-only policy) and let
    the backup cron run retry.
    """
    if not TRANSLATION_AVAILABLE:
        return None
    title = (apod.get("title") or "").strip()
    explanation = normalize_explanation(apod.get("explanation"))
    english_source = f"Title: {title}\n\nExplanation:\n{explanation}"
    prompt = (
        "Write today's channel post for this NASA Astronomy Picture of the "
        "Day, in beautiful, correct, natural Persian (فارسی صحیح و روان) — "
        "exactly what a native Iranian science journalist would write for "
        "millions of readers.\n\n"
        f"English title: {title}\n\n"
        f"English explanation:\n{explanation}\n\n"
        "QUALITY RULES — all mandatory:\n"
        "1. Translate the MEANING, never word-by-word. No calques of English "
        "idioms; rewrite anything that sounds like a translation.\n"
        "2. Use the standard Persian scientific terms of Persian Wikipedia "
        "and Iranian science media — e.g. سیاه‌چاله، کهکشان، سحابی، "
        "خوشهٔ ستاره‌ای، ابرنواختر، ستارهٔ نوترونی، رمبش گرانشی، طول موج، "
        "طیف، مدار، جوّ سیاره‌ای.\n"
        "3. NEVER invent Persian words. If a term has no established Persian "
        "equivalent, describe it briefly in Persian and put the English term "
        "in parentheses.\n"
        "4. Perfect Persian grammar: اضافهٔ کسره (hazfe) written where needed "
        "(ستارهٔ نوترونی، تصویرِ زیبا)، correct نیم‌فاصله (می‌رود، "
        "به‌صورت)، correct prepositions, verb agreement, and plurals. Zero "
        "tolerance for meaningless or misplaced words.\n"
        "5. Every single word must make sense to an average Iranian reader; "
        "if unsure about a word, use the everyday Persian word.\n"
        "6. Persian script only; well-known proper names in their common "
        "Persian form, other proper names in Latin; numbers with Persian "
        "numerals (۰۱۲۳۴۵۶۷۸۹).\n"
        "7. No links, no markdown, no emojis inside title_fa/explanation_fa.\n"
        "8. Ignore and drop any meta note about websites, links, or APOD "
        "site changes — never translate such notes.\n\n"
        "MANDATORY GLOSSARY — use exactly these established equivalents:\n"
        "Messier 33 = مسیه ۳۳ (catalog name; NEVER مسیر/مسیری/مسی) | "
        "Andromeda = آندرومدا (NEVER آندروید) | Pinwheel Galaxy = کهکشان "
        "فرفره | Triangulum Galaxy = کهکشان مثلث | constellation = صورت‌فلکی "
        "(NEVER صورت‌ستاره/ستاره‌پوش) | Milky Way = راه شیری (NEVER "
        "راه‌پیمایی) | Local Group = گروه محلی | satellite galaxy = کهکشان "
        "ماهواره‌ای | spiral arms = بازوهای مارپیچی (NEVER شاخ/بازوهای شل) | "
        "face-on (orientation) = روبه‌روی ناظر | star-forming region = منطقهٔ "
        "شکل‌گیری ستاره | star cluster = خوشهٔ ستاره‌ای | nebula = سحابی | "
        "light-year = سال نوری | NGC/IC names stay as NGC/IC | "
        "James Webb Space Telescope = تلسکوپ فضایی جیمز وب (ONLY when the "
        "source actually says so) | Hubble = هابل | variable star = ستارهٔ "
        "متغیر | cosmic ruler / standard candle = شمع استاندارد کیهانی\n\n"
        "OUTPUT FIELDS:\n"
        "- title_fa: an attractive, faithful Persian translation of the "
        "title\n"
        "- explanation_fa: an engaging, accurate Persian rendering of the "
        "explanation in 2-5 short paragraphs; keep the substance complete; "
        "friendly scientific tone; short clear sentences\n"
        "- emoji: exactly ONE emoji that fits this picture's subject (space "
        "or astronomy themed, e.g. 🪐 🌌 🌠 🌞 ☄️) — nothing but the emoji\n"
        "- hashtags: 2-4 Persian hashtags, space separated, each starting "
        "with #; single tokens only (use _ inside a tag; no spaces, no "
        "ZWNJ); highly relevant to THIS picture\n\n"
        'Respond ONLY as JSON: {"title_fa": "...", "explanation_fa": "...", '
        '"emoji": "...", "hashtags": "#... #..."}'
    )
    for attempt in (1, 2):
        raw = ask_llm(APOD_TRANSLATION_SYSTEM, prompt, max_tokens=2048,
                      temperature=0.35)
        data = parse_json_obj(raw)
        if data:
            title_fa = str(data.get("title_fa") or "").strip().strip('"“”')
            explanation_fa = str(data.get("explanation_fa") or "").strip()
            if title_fa and explanation_fa:
                # Pass 2: strict Persian editor fixes wrong/meaningless words.
                reviewed = review_translation(
                    english_source,
                    {"title_fa": title_fa, "explanation_fa": explanation_fa},
                    max_tokens=2048,
                )
                if reviewed:
                    title_fa = reviewed.get("title_fa", title_fa)
                    explanation_fa = reviewed.get("explanation_fa", explanation_fa)
                    log.info("Editor pass applied to the Persian translation")
            if (title_fa and explanation_fa and has_persian(title_fa)
                    and has_persian(explanation_fa) and len(explanation_fa) >= 80):
                return {
                    "title_fa": title_fa,
                    "explanation_fa": explanation_fa,
                    "emoji": pick_emoji(str(data.get("emoji") or ""),
                                        default=DEFAULT_APOD_EMOJI),
                    "hashtags": parse_hashtags(
                        str(data.get("hashtags") or ""),
                        default=DEFAULT_APOD_TAGS, max_tags=4),
                }
        log.warning("Persian translation attempt %d failed validation", attempt)
    return None


def split_text(text: str, limit: int = MAX_MESSAGE_LEN) -> list:
    """Split long text into Telegram-sized chunks, preferring blank lines."""
    chunks = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n\n", 0, limit)
        if cut == -1:
            cut = remaining.rfind("\n", 0, limit)
        if cut == -1:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


# --------------------------------------------------------------------------- #
#  NASA API                                                                    #
# --------------------------------------------------------------------------- #

def fetch_apod(date: str = None) -> dict:
    """
    Fetch the latest available APOD — or one specific date when `date` is
    given (used by the guardian to backfill a missed day; no walkback then,
    because backfilling MUST publish exactly that date, not a substitute).

    NASA's API returns HTTP 500 for the "today" query when the current day's
    entry has not been published yet (typically in the hours before the new
    APOD goes live) or during short outages — and, as seen on 2026-10-26,
    it can 500 for GitHub-runner IPs while serving other IPs fine. We
    therefore:
      1. try today's date EXPLICITLY first (precise, cache-friendly), then
         the no-date "today" query, and
      2. if both keep failing, walk back up to 3 previous days and use the
         most recent entry NASA can serve,
    repeating the whole cycle a few times so transient outages also heal.
    The returned entry's own `date` field drives duplicate protection, so a
    fallback entry that was already posted is never posted twice.
    """
    api_key = NASA_API_KEY or "DEMO_KEY"
    today = datetime.now(timezone.utc).date()
    if date:
        candidates = [date.strip()]
    else:
        # Explicit today FIRST: when the no-date query 500s (runner-IP
        # outages) the dated query often still works; and when BOTH fail,
        # the web recovery below then targets today's date specifically
        # instead of "whatever is newest".
        candidates = [today.isoformat(), None] + [
            (today - timedelta(days=n)).isoformat() for n in range(1, 4)]
    last_error = None
    scrape_budget = 3   # web-recovery attempts allowed across the whole fetch
    for cycle in range(1, 4):
        for cand in candidates:
            for _ in range(2):  # two quick tries per candidate
                params = {"api_key": api_key, "thumbs": "true"}
                if cand:
                    params["date"] = cand
                try:
                    resp = requests.get(APOD_API_URL, params=params, timeout=HTTP_TIMEOUT)
                    try:
                        payload = resp.json()
                    except ValueError:
                        payload = None
                    if resp.status_code == 200 and isinstance(payload, dict) and payload.get("url"):
                        if is_apod_placeholder(payload):
                            # Migration-era glitch: the record echoes the
                            # requested date but carries the site logo. NEVER
                            # post it — and never let the day-walkback accept
                            # it (the echoed dates defeat the duplicate guard
                            # and caused double posts). Recover the real
                            # entry from the website instead.
                            if scrape_budget > 0:
                                scrape_budget -= 1
                                log.warning(
                                    "NASA API served a placeholder record for %s — "
                                    "recovering the real APOD from science.nasa.gov",
                                    payload.get("date") or "today",
                                )
                                recovered = scrape_apod_web(cand)
                                if recovered:
                                    return recovered
                            last_error = RuntimeError(
                                "NASA API placeholder; web recovery failed"
                            )
                            continue
                        if cand and cand != today.isoformat():
                            log.warning(
                                "Latest APOD unavailable — using the %s entry instead", cand
                            )
                        return payload
                    if resp.status_code == 429:
                        log.warning("NASA API rate limit — waiting 30 s")
                        time.sleep(30)
                        continue
                    desc = (payload or {}).get("error") or (payload or {}).get("msg") or f"HTTP {resp.status_code}"
                    last_error = RuntimeError(f"NASA API error: {desc}")
                except requests.RequestException as exc:
                    last_error = exc
                # Plain API failure (e.g. the "today" query's HTTP 500).
                # Historically 500 meant "today's entry not published yet"
                # and walking back to older days was correct — but during
                # the science.nasa.gov migration the API runs a whole day
                # STALE, so walking back returns YESTERDAY's already-posted
                # entry and today gets silently skipped (2026-10-16: the
                # no-date query 500'd, the walkback no-op'd on Oct-15, and
                # the channel stayed without its daily post). The RSS feed
                # is the authority on what the current APOD is — recover
                # from the web BEFORE walking back, for any candidate date.
                if scrape_budget > 0:
                    scrape_budget -= 1
                    log.warning(
                        "NASA API query failed for %s (%s) — recovering from science.nasa.gov",
                        cand or "today", last_error,
                    )
                    recovered = scrape_apod_web(cand)
                    if recovered:
                        return recovered
                time.sleep(5)
        if cycle < 3:
            pause = 60 * cycle
            log.warning(
                "APOD fetch cycle %d/3 failed (%s) — retrying in %d s",
                cycle, last_error, pause,
            )
            time.sleep(pause)
    raise RuntimeError(f"Could not fetch APOD from NASA API: {last_error}")


def validate_apod(apod: dict) -> None:
    """Make sure the response contains everything we need for a valid post."""
    if apod.get("media_type") not in ("image", "video"):
        raise RuntimeError(f"Unexpected APOD media_type: {apod.get('media_type')!r}")
    if not apod.get("url"):
        raise RuntimeError("APOD response has no media url")
    if not apod.get("title"):
        raise RuntimeError("APOD response has no title")


# --------------------------------------------------------------------------- #
#  Web recovery (NASA API placeholder glitch)                                  #
# --------------------------------------------------------------------------- #

APOD_WEB_HOME = "https://science.nasa.gov/apod/"
# RSS carries the newest daily entry even when the /apod/ homepage HTML is
# stale (2026-10-06: the homepage kept listing Oct-5 while the feed already
# had Oct-6 — that mismatch silently skipped a whole day's post).
APOD_WEB_FEED = "https://science.nasa.gov/feed/apod-basic/"
WEB_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
}
WEB_MONTHS = {m.lower(): i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"], 1)}


def is_apod_placeholder(apod: dict) -> bool:
    """
    Detect the placeholder record NASA's APOD API has been serving during
    the science.nasa.gov migration: it echoes any requested date, but the
    title is generic ("NASA Science") and the media URLs point at the site
    logo. Posting one means a text-only post with a wrong title — and the
    echoed dates also poison the day-walkback duplicate protection.
    """
    title = (apod.get("title") or "").strip().lower()
    urls = " ".join(x or "" for x in (apod.get("url"), apod.get("hdurl"))).lower()
    if title == "nasa science":
        return True
    if "nasa-logo" in urls or "/wp-content/themes/" in urls:
        return True
    return False


def _web_get(session, url, validate=None, tries=4):
    """GET with retries. `validate` lets callers retry soft-404 pages —
    NASA's CDN sometimes serves a "Page not found" body with HTTP 200
    (rate-limiting) instead of a proper 429."""
    for attempt in range(tries):
        try:
            resp = session.get(url, timeout=HTTP_TIMEOUT, headers=WEB_HEADERS)
            if resp.status_code == 200 and (validate is None or validate(resp)):
                return resp
            log.warning("Web fetch %s -> HTTP %s (attempt %d/%d)",
                        url[:80], resp.status_code, attempt + 1, tries)
        except requests.RequestException as exc:
            log.warning("Web fetch %s failed (%s, attempt %d/%d)",
                        url[:80], exc, attempt + 1, tries)
        time.sleep(3)
    return None


def _is_apod_article(resp) -> bool:
    m = re.search(r"<title>(.*?)</title>", resp.text, re.S)
    title = html.unescape(m.group(1)).strip() if m else ""
    if "Page not found" in title:
        return False
    # 2027-01-01: the separator after "APOD" changed from ":" to "-"
    # ("APOD - 2027 January 1: ..."), so the literal "APOD:" check began
    # rejecting the REAL article page as a soft-404 and every web-recovery
    # retry failed while the API itself was down (HTTP 503) — a postless
    # day. Accept "APOD" with ANY (or no) separator; the og:title parser
    # below stays the authoritative gate.
    return bool(re.search(r"\bAPOD\b", title))


def _apod_slug_date(href: str) -> str | None:
    """Parse an APOD article URL slug into YYYY-MM-DD, order-agnostic.

    NASA has served THREE slug shapes in Oct 2026 alone:
      apod-2026-october-28-slug     (year-month-day, the classic)
      apod/2026-october-26-slug     (slash variant, 2026-10-26+)
      apod-29-october-2026-slug     (DAY-month-YEAR, 2026-10-29!)
    Each time the discovery regex assumed one fixed order, the newest entry
    turned invisible and a whole day went postless with a green checkmark.
    Instead of guessing the next permutation, classify the three tokens
    after 'apod' by WHAT they are: a 4-digit number is the year, a month
    name is the month, a 1-2-digit number is the day — wherever they sit.
    Returns None when the slug carries no recognisable date.
    """
    m = re.search(
        r"/apod(?:/|-)((?:\d{1,4}|[a-z]+)-(?:\d{1,4}|[a-z]+)-(?:\d{1,4}|[a-z]+))",
        href, re.I)
    if not m:
        return None
    parts = [p.lower() for p in m.group(1).split("-")]
    if len(parts) != 3:
        return None
    month = next((WEB_MONTHS[p] for p in parts if p in WEB_MONTHS), None)
    if not month:
        return None
    nums = [p for p in parts if p.isdigit()]
    year = next((int(p) for p in nums if len(p) == 4), None)
    day = next((int(p) for p in nums if len(p) <= 2), None)
    if not year or not day or not (1 <= day <= 31) or not (1995 <= year <= 2100):
        return None
    return f"{year}-{month:02d}-{day:02d}"


def _feed_item_date(item: str, href: str) -> str | None:
    """Date a feed <item>: pubDate first, URL slug as fallback.

    The RSS <pubDate> is emitted by NASA's CMS (stable RFC-822 format for
    decades, always 04:05 UTC on the APOD's own day) and is completely
    independent of whatever slug format the article URL uses — so it is
    the primary source. The slug keeps working as a fallback for feeds
    that lack pubDate. When both parse but disagree, the pubDate wins
    (CMS-generated) and a warning is logged for visibility.
    """
    pub = None
    m = re.search(r"<pubDate>\s*([^<]+?)\s*</pubDate>", item)
    if m:
        try:
            dt = parsedate_to_datetime(m.group(1))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            pub = dt.astimezone(timezone.utc).strftime("%Y-%m-%d")
        except (TypeError, ValueError) as exc:
            log.warning("APOD feed: unparsable pubDate %r (%s)", m.group(1), exc)
    slug = _apod_slug_date(href)
    if pub and slug and pub != slug:
        log.warning("APOD feed: pubDate %s != slug date %s for %s — using pubDate",
                    pub, slug, href[:90])
    return pub or slug


def _latest_apod_entries_home(home_text: str) -> list:
    """(date, href) pairs parsed from the /apod/ homepage HTML."""
    entries = []
    for href in re.findall(
            r'href="(https?://science\.nasa\.gov/(?:[a-z]+-article/)+apod(?:/|-)[^"]+)"',
            home_text):
        # Order-agnostic slug dating (see _apod_slug_date): NASA has already
        # used year-first, slash-prefixed AND day-first slugs — matching any
        # single fixed order made that day's entry invisible and postless.
        date = _apod_slug_date(href)
        if not date:
            continue
        if (date, href) not in entries:
            entries.append((date, href))
    return entries


def _latest_apod_entries_feed(session) -> list:
    """(date, href) pairs parsed from the apod-basic RSS feed (newest first).

    The feed is the authoritative "what is the current APOD" source — the
    homepage can lag a whole day behind. Falls back to [] on any failure.
    Dates come from <pubDate> first (format-stable, slug-independent) and
    the URL slug second — see _feed_item_date.
    """
    feed = _web_get(session, APOD_WEB_FEED)
    if feed is None:
        return []
    entries = []
    for item in re.findall(r"<item>(.*?)</item>", feed.text, re.S):
        link = re.search(r"<link>\s*(.*?)\s*</link>", item)
        if not link:
            continue
        href = html.unescape(link.group(1)).strip()
        date = _feed_item_date(item, href)
        if not date:
            log.warning("APOD feed: undatable entry %s — skipped", href[:90])
            continue
        if (date, href) not in entries:
            entries.append((date, href))
    return entries


def scrape_apod_web(date: str | None = None) -> dict | None:
    """
    Recover the REAL APOD from science.nasa.gov when the API serves
    its placeholder record. The website always carries the genuine daily
    entry as an "image-article" page. Returns an API-shaped dict, or None.

    `date` (YYYY-MM-DD) makes the recovery target THAT day's article — the
    guardian's --date backfills must publish exactly the requested day, not
    whatever is newest. Without `date` the newest entry wins (the current
    APOD).
    """
    session = requests.Session()
    # Discovery: RSS first (authoritative + fresh), homepage as fallback.
    entries = _latest_apod_entries_feed(session)
    if entries:
        log.info("APOD feed discovery: newest entry %s", entries[0][0])
    else:
        home = _web_get(session, APOD_WEB_HOME)
        if home is None:
            return None
        entries = _latest_apod_entries_home(home.text)
        if entries:
            log.info("APOD homepage discovery: newest entry %s", entries[0][0])
    if not entries:
        log.warning("APOD web discovery: no daily article links found "
                    "(feed and homepage both empty)")
        return None
    if date:
        wanted = [e for e in entries if e[0] == date]
        if not wanted:
            log.warning("APOD web discovery: no article link for %s "
                        "(feed/homepage only cover recent days)", date)
            return None
        _, href = wanted[0]
    else:
        _, href = max(entries, key=lambda e: e[0])
    article = _web_get(session, href, validate=_is_apod_article)
    if article is None:
        return None
    txt = article.text

    # --- title + date from og:title ("APOD: 2026 October 1 - <Title>") ---
    # 2026-10-29: the og:title itself arrived DAY-first ("APOD: 29 October
    # 2026 - ..."), matching that day's swapped URL slug. Classify the three
    # date tokens by WHAT they are (4-digit = year, month name = month,
    # 1-2-digit = day) instead of assuming one fixed order — the same
    # order-agnostic rule that fixed feed/homepage discovery. The <title>
    # element is tried with the same logic as a fallback.
    og = (re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]*)"', txt)
          or re.search(r"<title>(.*?)</title>", txt, re.S))
    og_title = html.unescape(og.group(1)).strip() if og else ""
    # 2026-12-27: NASA switched the date<->title separator to ":" for some
    # days ("APOD: 2026 December 27: Geminid Meteors over ... - NASA
    # Science"), which the old [-–]-only class rejected and the whole web
    # recovery bailed out while the API was down (HTTP 503). Accept both.
    # 2027-01-01: the separator AFTER "APOD" changed too — "APOD: 2026
    # December 27: ..." became "APOD - 2027 January 1: ...". Both separators
    # (APOD↔date and date↔title) are now optional and accept ":", "-",
    # or an en-dash, so another cosmetic tweak can never again kill the
    # recovery path while the API is down.
    m = re.search(
        r"APOD\s*(?:[-:\u2013]\s*)?"
        r"(\d{1,4}|[A-Za-z]+)\s+(\d{1,4}|[A-Za-z]+)\s+(\d{1,4}|[A-Za-z]+)"
        r"\s*(?:[-:\u2013]\s*)?(.+?)\s*(?:-\s*NASA Science)?\s*$",
        og_title,
    )
    if not m:
        log.warning("APOD article: could not parse og:title %r", og_title[:80])
        return None
    tok1, tok2, tok3, title = m.groups()
    toks = [t.lower() for t in (tok1, tok2, tok3)]
    month = next((WEB_MONTHS[t] for t in toks if t in WEB_MONTHS), None)
    nums = [t for t in toks if t.isdigit()]
    year = next((int(t) for t in nums if len(t) == 4), None)
    day = next((int(t) for t in nums if len(t) <= 2), None)
    if not (month and year and day and 1 <= day <= 31 and 1995 <= year <= 2100):
        log.warning("APOD article: undatable og:title %r", og_title[:80])
        return None
    date = f"{year}-{month:02d}-{day:02d}"

    # --- explanation ---
    explanation = ""
    m = re.search(r"Explanation:\s*</strong>(.*?)</p>", txt, re.S)
    if m:
        # strip inline tags to EMPTY (not space) so "word</a>," keeps its
        # punctuation attached — then re-normalize spacing and re-attach
        # any stray " ," / " ." artifacts left by tag boundaries.
        explanation = html.unescape(re.sub(r"<[^>]+>", "", m.group(1)))
        explanation = re.sub(r"\s+", " ", explanation).strip()
        explanation = re.sub(r"\s+([,.;:!?])", r"\1", explanation)

    # --- credit (the article meta table has used several label variants) ---
    credit = ""
    for pat in (
            # 2026-10 layout: <th ...>Credit:</th><td ...>
            #   <strong>Image Credit:</strong> <a ...>NASA</a>, ...</td>
            r"Credit:?\s*</th>\s*<td[^>]*>(.*?)</td>",
            # 2026-10-26 layout: <th>Credit &amp; Copyright:</th> — the
            # trailing COLON after "Copyright" is new and defeated the
            # old pattern (2026-10-26 scraped with an empty credit)
            r"Credit\s*(?:&|&amp;)\s*Copyright\s*:?\s*</th>\s*<td[^>]*>\s*(.*?)\s*</td>",
            # legacy layout: <th ...>Credit &amp; Copyright</th><td>...</td>
            r"Credit\s*(?:&|&amp;)\s*Copyright\s*</th>\s*<td[^>]*>\s*(.*?)\s*</td>",
            # last resort: bolded inline label
            r"<strong>\s*Image\s*Credit(?:\s*(?:&|&amp;|and)\s*Copyright)?"
            r"\s*:\s*</strong>(.*?)</(?:p|td|div)>"):
        m = re.search(pat, txt, re.S)
        if m:
            credit = html.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))
            credit = re.sub(r"\s+", " ", credit).strip()
            break
    # drop redundant inline labels copied from the page markup itself, and
    # fix the " ," / " -" spacing artifacts left behind by tag stripping
    credit = re.sub(
        r"^(?:Image\s*)?Credit(?:\s*(?:&|&amp;|and)\s*Copyright)?\s*[:\-]\s*",
        "", credit, flags=re.I).strip(" -\u2013\t")
    credit = re.sub(r"\s+([,;])\s*", r"\1 ", credit)
    credit = re.sub(r"\s+-\s+", " – ", credit)
    credit = " ".join(credit.split())

    # --- animated GIF detection (video-ish days publish a .gif as media) ---
    # The article embeds the original animation, e.g.
    #   <a href="https://assets.science.nasa.gov/content/dam/.../x.gif?w=512...">
    # while og:image is only a STATIC jpeg poster. To honor "post the
    # original media", the GIF must win over the poster.
    gif_url = ""
    for pat in (
            # the media <a> wrapper around the <img>
            r'<a[^>]+href="(https?://assets\.science\.nasa\.gov/[^"]+?\.gif)\??[^"]*"',
            # an <img> whose src is a nasa CDN gif
            r'<img[^>]+src="(https?://assets\.science\.nasa\.gov/[^"]+?\.gif)\??[^"]*"',
            # any other hosted .gif in the article body
            r'(https?://assets\.science\.nasa\.gov/[^"\s]+?\.gif)\b'):
        m = re.search(pat, txt)
        if m:
            gif_url = html.unescape(m.group(1))
            break

    # --- self-hosted video days (2026-10-16 layout) -------------------------
    # Some days the daily media is an MP4 embedded via <video>/<source> (plus
    # a VideoObject ld+json block). On those pages og:image is stuck on the
    # site logo and the NewsArticle thumbnail is EMPTY, so the image-candidate
    # path below would find nothing and the whole day would be skipped. The
    # MP4 (or the embedded player URL) IS the daily media — surface it and
    # let the existing video posting path (sendVideo / yt-dlp / thumbnail)
    # handle the rest.
    video_url = ""
    video_poster = ""
    m = re.search(r'<video[^>]*\sposter="([^"]+)"', txt)
    if m:
        video_poster = html.unescape(m.group(1))
    for ld in re.findall(
            r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', txt, re.S):
        try:
            data = json.loads(ld)
        except ValueError:
            continue
        graphs = data.get("@graph") if isinstance(data, dict) else None
        for g in (graphs or ([data] if isinstance(data, dict) else [])):
            if not isinstance(g, dict) or g.get("@type") != "VideoObject":
                continue
            # thumbnailUrl — the OFFICIAL poster/preview image of the day's
            # video (YouTube-embed days carry it here, hosted on NASA's own
            # CDN — exactly the host this scrape just succeeded against, so
            # it is as reliable as the scrape itself). May be a str or a list.
            tu = g.get("thumbnailUrl")
            if isinstance(tu, list):
                tu = next((str(x) for x in tu if str(x).strip()), "")
            tu = str(tu or "").strip()
            if (tu.lower().startswith("http") and not video_poster
                    and "logo" not in tu.lower()):
                video_poster = html.unescape(tu)
            # contentUrl — only trust it when it REALLY is a media file.
            # On YouTube-embed days some ld+json blocks carry a contentUrl
            # that is just the NASA site LOGO (a .png); treating that as
            # "the video" is wrong (2026-10-18: it would shadow the real
            # embedUrl and waste the direct-download path on a logo).
            u = str(g.get("contentUrl") or "").strip()
            if (u.lower().startswith("http")
                    and re.search(r"\.(?:mp4|m4v|webm)(?:[?#]|$)", u.lower())
                    and "logo" not in u.lower()):
                video_url = html.unescape(u)   # the real media file
                break
            u = str(g.get("embedUrl") or "").strip()
            # embedUrl is the PLAYER url — only trust players yt-dlp can
            # actually download (YouTube/Vimeo); anything else is ignored
            if u and re.search(r"youtube\.com|youtu\.be|vimeo\.com", u):
                video_url = html.unescape(u)
                break
        if video_url:
            break
    if not video_url:
        m = re.search(
            r'<source[^>]+src="(https?://[^"]+?\.(?:mp4|m4v)[^"]*)"', txt)
        if not m:
            m = re.search(
                r'<video[^>]+src="(https?://[^"]+?\.(?:mp4|m4v)[^"]*)"', txt)
        if m:
            video_url = html.unescape(m.group(1))

    # --- image candidates ---
    ogi = re.search(r'<meta[^>]+property="og:image"[^>]+content="([^"]*)"', txt)
    og_image = html.unescape(ogi.group(1)) if ogi else ""
    # original file = og:image without the /jcr:content/renditions/... suffix
    dam_original = re.sub(r"/jcr:content/renditions/.*$", "", og_image) if og_image else ""
    # dynamicimage base URL from the JSON-LD NewsArticle block
    dyn = ""
    for ld in re.findall(
            r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', txt, re.S):
        try:
            data = json.loads(ld)
        except ValueError:
            continue
        graphs = data.get("@graph") if isinstance(data, dict) else None
        for g in (graphs or ([data] if isinstance(data, dict) else [])):
            if not isinstance(g, dict) or g.get("@type") != "NewsArticle":
                continue
            img = g.get("image") or {}
            for key in ("url", "@id"):
                u = img.get(key) if isinstance(img, dict) else None
                if u:
                    dyn = html.unescape(str(u).split("?")[0])
                    break
            if dyn:
                break
        if dyn:
            break

    candidates = []
    # the animated original (if any) always comes FIRST — it is the real media
    if gif_url and gif_url not in candidates:
        candidates.append(gif_url)
    for u in (dam_original, dyn, og_image):
        if not u or u in candidates:
            continue
        if "logo" in u.lower() or "/wp-content/themes/" in u.lower():
            continue
        candidates.append(u)

    # a real embedded video beats every image candidate — it IS the daily
    # media (image candidates on such days are junk: logo, empty, sidebar)
    if video_url:
        # Poster candidates for the video-day fallback chain: the <video
        # poster> attr / the VideoObject thumbnailUrl (both may exist), the
        # og:image original, the NewsArticle dynamicimage, and og:image
        # itself. All are on NASA's own CDN — the same host the scrape just
        # succeeded against — so at least one of them is as reliable as the
        # scrape. 2026-10-18 taught the hard lesson: a video day WITHOUT a
        # usable poster candidate (yt-dlp blocked by YouTube's bot check,
        # hqdefault rejected by a byte-size rule) ended the day postless.
        poster_candidates = []
        for u in (video_poster, dam_original, dyn, og_image):
            if not u or u in poster_candidates:
                continue
            if "logo" in u.lower() or "/wp-content/themes/" in u.lower():
                continue
            poster_candidates.append(u)
        log.info("Web recovery: %s — %s (credit: %s; video day: %s)",
                 date, title, credit or "?", video_url[:100])
        return {
            "date": date,
            "title": title.strip(),
            "explanation": explanation,
            "media_type": "video",
            "url": video_url,
            "thumbnail_url": poster_candidates[0] if poster_candidates else "",
            "extra_image_urls": poster_candidates[1:],
            "copyright": credit,
            "service_version": "web-recovery",
            "source": "science.nasa.gov",
        }

    if not candidates:
        log.warning("APOD article %s: no usable image URL found", date)
        return None

    log.info("Web recovery: %s — %s (credit: %s%s)",
             date, title, credit or "?",
             "; animated GIF" if gif_url else "")
    return {
        "date": date,
        "title": title.strip(),
        "explanation": explanation,
        "media_type": "image",
        "url": candidates[0],
        "hdurl": candidates[0],
        "copyright": credit,
        "service_version": "web-recovery",
        "extra_image_urls": candidates[1:],
        "source": "science.nasa.gov",
        "animated": bool(gif_url),
    }


# --------------------------------------------------------------------------- #
#  Media downloaders                                                           #
# --------------------------------------------------------------------------- #

def _image_size_ok(data: bytes):
    """Validate downloaded image bytes by DECODING them (Pillow).

    Returns (ok, width, height). A tiny FILE is perfectly fine — a
    solid-color JPEG compresses to a few KB (APOD "Cosmic Latte" is a
    genuine 960x640 image at 7.5 KB), so byte size alone must never
    disqualify an image. What matters: it decodes and is not a thumbnail
    or placeholder (APOD images are always >= ~600 px wide).
    """
    try:
        import io
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            width, height = im.size
        ok = width >= 400 and height >= 240
        return ok, width, height
    except Exception:
        return False, 0, 0


def download_images(apod: dict, workdir: Path) -> list:
    """Download APOD image candidates in priority order.

    Order: hdurl, url, then — if the only URLs carry NASA's "_annotated"
    overlay (site-move notice burned into the pixels) — the clean variant
    guessed from the annotated one. Each candidate is validated by
    actually decoding it; a failed or thumbnail-sized candidate is skipped.
    """
    candidates = []
    for key in ("hdurl", "url"):
        value = apod.get(key)
        if value and value not in candidates:
            candidates.append(value)
    # prefer the clean version of an annotated URL over the annotated one
    expanded = []
    for url in candidates:
        expanded.append(url)
        if "_annotated" in url:
            clean = url.replace("_annotated", "")
            if clean not in expanded:
                expanded.insert(len(expanded) - 1, clean)
    candidates = expanded
    # web-recovery entries may carry extra validated candidates
    for url in (apod.get("extra_image_urls") or []):
        if url and url not in candidates:
            candidates.append(url)
    paths = []
    for idx, url in enumerate(candidates):
        try:
            log.info("Downloading image: %s", url)
            resp = requests.get(url, timeout=(30, 180), headers=WEB_HEADERS)
            resp.raise_for_status()
            content_type = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if content_type and not content_type.startswith("image/"):
                log.warning("Skipping non-image Content-Type %r", content_type)
                continue
            data = resp.content
            if len(data) < 1_000:
                log.warning("File too small (%d bytes) — skipping", len(data))
                continue
            ok, width, height = _image_size_ok(data)
            if not ok:
                log.warning(
                    "Image unusable (%dx%d, %d bytes) — skipping", width, height, len(data)
                )
                continue
            log.info("Image OK: %dx%d, %d bytes", width, height, len(data))
            if len(data) > MAX_FILE_SIZE:
                log.warning("File too large (%.1f MB) — trying next candidate", len(data) / 1e6)
                continue
            ext = Path(urlparse(url).path).suffix or mimetypes.guess_extension(content_type) or ".jpg"
            path = workdir / f"apod_image_{idx}{ext}"
            path.write_bytes(data)
            log.info("Image saved (%.1f MB)", len(data) / 1e6)
            paths.append(path)
        except requests.RequestException as exc:
            log.warning("Image download failed (%s)", exc)
    return paths


def shrink_for_telegram(path: Path):
    """
    Re-encode a large or oversized image for a Telegram *photo* upload.

    Telegram limits photos to 10 MB AND to sane pixel dimensions
    (width + height must stay small; huge panoramas are rejected with
    PHOTO_INVALID_DIMENSIONS). We cap the longest side at 4000 px — far
    above Telegram's own display resolution — and step quality down until
    the file fits ~9.7 MB.

    ANIMATED GIFs are exempt: re-encoding would flatten them to a static
    JPEG frame. They are sent via sendAnimation (limit 50 MB) instead, so
    they only need a size check here.
    """
    import io

    if path.suffix.lower() == ".gif":
        # 45 MB safety margin under sendAnimation's 50 MB limit
        if path.stat().st_size <= 45 * 1024 * 1024:
            return path
        log.warning("GIF too large for sendAnimation (%.1f MB) — cannot "
                    "re-encode without killing the animation; trying the "
                    "next candidate", path.stat().st_size / 1e6)
        return None

    size_limit = 10 * 1024 * 1024 - 300 * 1024   # 9.7 MB with safety margin
    max_side = 4000
    try:
        from PIL import Image
    except ImportError:
        log.warning("Pillow not available — cannot prepare the image for photo upload")
        return None
    try:
        with Image.open(path) as im:
            im = im.convert("RGB")
            width, height = im.size
            dim_scale = min(1.0, max_side / max(width, height))
            if path.stat().st_size <= size_limit and dim_scale >= 1.0:
                return path
            for rel_scale in (1.0, 0.9, 0.8, 0.7, 0.6, 0.5):
                scale = dim_scale * rel_scale
                new_size = (max(1, int(width * scale)), max(1, int(height * scale)))
                frame = im if new_size == (width, height) else im.resize(new_size, Image.LANCZOS)
                for quality in (90, 85, 80, 74, 68, 62):
                    buf = io.BytesIO()
                    frame.save(buf, "JPEG", quality=quality, optimize=True, progressive=True)
                    if buf.tell() <= size_limit:
                        out = path.with_name("apod_photo.jpg")
                        out.write_bytes(buf.getvalue())
                        log.info(
                            "Image re-encoded to %.1f MB, %dx%d (scale %.2f, quality %d)",
                            buf.tell() / 1e6, new_size[0], new_size[1], scale, quality,
                        )
                        return out
    except Exception as exc:
        log.warning("Image shrinking failed (%s)", exc)
    return None


def select_image(paths: list):
    """
    Pick the best image for a Telegram *photo* post.
    paths arrive in PRIORITY order (hdurl / clean variant first) — take the
    first one that survives dimension/size preparation. Choosing by file
    size used to backfire: on days when NASA ships a redirect notice
    burned into the low-res variant ("_annotated"), its extra bytes made it
    LARGER than the genuine picture, so it won. Only if no candidate can be
    prepared, fall back to the biggest file (sent as a document).
    """
    if not paths:
        return None
    for p in paths:
        prepared = shrink_for_telegram(p)
        if prepared:
            return prepared
    return max(paths, key=lambda p: p.stat().st_size)


def download_video(url: str, workdir: Path):
    """Try to download the actual video file (<=48 MB).

    Two paths:
      - DIRECT media files (science.nasa.gov serves APOD videos as plain
        MP4s, e.g. 2026-10-16 "Chasing the ISS"): a plain HTTP download
        with a HEAD size check first. yt-dlp's generic extractor would also
        fetch it, but the format selector cannot shrink a bare file and its
        failure modes on plain assets are needlessly varied.
      - Everything else (YouTube/Vimeo player URLs): yt-dlp as before,
        capped at 480p.
    """
    if not SEND_VIDEO_IF_POSSIBLE:
        log.info("SEND_VIDEO_IF_POSSIBLE=false — skipping the video file")
        return None
    direct = bool(re.search(r"\.(?:mp4|m4v)(?:[?#]|$)", (url or "").lower()))
    if direct:
        try:
            # identity encoding: the CDN gzips HEAD responses (dropping
            # content-length) unless we explicitly opt out
            head = requests.head(url, timeout=(15, 30), allow_redirects=True,
                                 headers={**WEB_HEADERS,
                                          "Accept-Encoding": "identity"})
            size = int(head.headers.get("content-length") or 0)
            if size and size > MAX_FILE_SIZE:
                log.warning("Direct video is %.1f MB — over the %.0f MB cap, "
                            "falling back to the preview image",
                            size / 1e6, MAX_FILE_SIZE / 1e6)
                return None
            resp = requests.get(url, timeout=(30, 180), stream=True,
                                headers=WEB_HEADERS)
            resp.raise_for_status()
            path = workdir / "apod_video.mp4"
            total = 0
            too_big = False
            with open(path, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=1 << 20):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_FILE_SIZE:
                        too_big = True
                        break
                    fh.write(chunk)
            if too_big:
                log.warning("Direct video exceeded %.0f MB mid-download "
                            "— falling back to the preview image",
                            MAX_FILE_SIZE / 1e6)
                path.unlink(missing_ok=True)
                return None
            if total < 100_000:
                log.warning("Direct video too small (%d bytes) — discarding", total)
                path.unlink(missing_ok=True)
                return None
            log.info("Direct video saved (%.1f MB)", total / 1e6)
            return path
        except requests.RequestException as exc:
            log.warning("Direct video download failed (%s) — trying yt-dlp", exc)
    if not YTDLP_AVAILABLE:
        log.warning("yt-dlp is not installed — will fall back to the preview image")
        return None
    log.info("Trying to download video: %s", url)
    opts = {
        "format": "bv*[height<=480][ext=mp4]+ba[ext=m4a]/b[height<=480][ext=mp4]/b[ext=mp4]/b",
        "outtmpl": str(workdir / "apod_video.%(ext)s"),
        "max_filesize": MAX_FILE_SIZE,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "retries": 2,
        "socket_timeout": 30,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
    except Exception as exc:  # yt-dlp raises many exception types
        # YouTube bot-blocks datacenter IPs ("Sign in to confirm you're not
        # a bot") — the tv innertube client often still works from them.
        # One cheap retry; if it also fails, the poster fallback takes over.
        log.warning("Video download failed (%s) — retrying with the tv/android "
                    "player clients", exc)
        retry_opts = dict(opts)
        retry_opts["extractor_args"] = {"youtube": {"player_client": ["tv", "android"]}}
        try:
            with yt_dlp.YoutubeDL(retry_opts) as ydl:
                ydl.download([url])
        except Exception as exc2:
            log.warning("Video download failed again (%s) — will fall back to "
                        "the preview image", exc2)
            return None
    for candidate in sorted(workdir.glob("apod_video.*")):
        if candidate.suffix.lower() != ".mp4":
            continue
        size = candidate.stat().st_size
        if 100_000 < size <= MAX_FILE_SIZE:
            log.info("Video saved (%.1f MB)", size / 1e6)
            return candidate
        log.warning("Downloaded video is %.1f MB — unusable, discarding", size / 1e6)
        candidate.unlink(missing_ok=True)
    return None


def download_thumbnail(apod: dict, workdir: Path):
    """Download a preview image for video days. Returns path/None.

    Candidate order: the APOD's own poster (thumbnail_url — scraped from
    the VideoObject/<video poster>, hosted on NASA's CDN), then the page's
    remaining image candidates (extra_image_urls), then the YouTube
    thumbnail sizes (plus the img.youtube.com mirror host).

    Validation is decode-based (_image_size_ok), NOT byte-size-based: a
    genuine YouTube hqdefault is 480x360 at ~12 KB — the old "< 15,000
    bytes" rule rejected it as a placeholder, which is exactly how
    2026-10-18 lost its post. The real gray placeholder is 120x90 and
    fails the 400x240 decode gate.
    """
    candidates = []
    thumb = apod.get("thumbnail_url")
    if thumb:
        candidates.append(thumb)
    for u in (apod.get("extra_image_urls") or []):
        if u and u not in candidates:
            candidates.append(u)
    match = re.search(
        r"(?:youtube\.com/(?:embed/|watch\?v=)|youtu\.be/)([A-Za-z0-9_-]{6,})",
        apod.get("url", "") or "",
    )
    if match:
        vid = match.group(1)
        for u in (
            f"https://i.ytimg.com/vi/{vid}/maxresdefault.jpg",
            f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            f"https://img.youtube.com/vi/{vid}/hqdefault.jpg",
        ):
            if u not in candidates:
                candidates.append(u)
    for url in candidates:
        try:
            resp = requests.get(url, timeout=(30, 60), headers=WEB_HEADERS)
            if resp.status_code != 200:
                continue
            data = resp.content
            ok, width, height = _image_size_ok(data)
            if not ok:
                # hqdefault (480x360) passes the gate; only true
                # placeholders (120x90) and broken files land here
                log.warning("Video preview candidate unusable "
                            "(%dx%d, %d bytes): %s",
                            width, height, len(data), url)
                continue
            path = workdir / "apod_thumb.jpg"
            path.write_bytes(data)
            log.info("Video preview image saved (%dx%d, %d bytes) from %s",
                     width, height, len(data), url)
            return path
        except requests.RequestException:
            continue
    return None


def prepare_media(apod: dict):
    """Return (media_path_or_None, is_video_preview)."""
    workdir = Path(tempfile.mkdtemp(prefix="apod_"))
    if apod.get("media_type") == "video":
        video = download_video(apod.get("url", ""), workdir)
        if video:
            return video, False
        thumb = download_thumbnail(apod, workdir)
        if thumb:
            return thumb, True
        # last layer for video days: the regular image machinery. On video
        # days extra_image_urls carries the page's poster candidates, and
        # download_images validates them by decoding — one more independent
        # pass in case the thumbnail downloader failed for a transient
        # reason (a redirect, a flaky CDN edge, ...).
        image = select_image(download_images(apod, workdir))
        if image:
            log.info("Video preview via the image-candidate path")
            return image, True
        return None, True
    image = select_image(download_images(apod, workdir))
    if image:
        return image, False
    return None, False


# --------------------------------------------------------------------------- #
#  Telegram API                                                                #
# --------------------------------------------------------------------------- #

def tg_api(method: str, data: dict = None, files: dict = None, timeout=HTTP_TIMEOUT) -> dict:
    """Call the Telegram Bot API with retries and rate-limit handling."""
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    last_error = None
    for attempt in range(1, TG_RETRIES + 1):
        try:
            resp = requests.post(url, data=data, files=files, timeout=timeout)
            try:
                payload = resp.json()
            except ValueError:
                payload = {"ok": False, "description": resp.text[:300]}
            if resp.status_code == 429:
                wait = int(payload.get("parameters", {}).get("retry_after", 5)) + 1
                log.warning("Telegram rate limit — waiting %d s", wait)
                time.sleep(min(wait, 90))
                continue
            if payload.get("ok"):
                return payload
            last_error = RuntimeError(f"Telegram {method}: {payload.get('description')}")
            if 400 <= resp.status_code < 500:
                # A 4xx error (bad token, wrong chat id, bad format) will not
                # fix itself by retrying — raise immediately.
                raise last_error
        except requests.RequestException as exc:
            last_error = exc
        if attempt < TG_RETRIES:
            delay = 2 ** attempt
            log.warning(
                "Telegram %s attempt %d/%d failed (%s) — retrying in %d s",
                method, attempt, TG_RETRIES, last_error, delay,
            )
            time.sleep(delay)
    raise RuntimeError(f"Telegram {method} failed after {TG_RETRIES} attempts: {last_error}")


def send_message(text: str) -> None:
    """Send a (possibly long) text message, split into chunks if needed."""
    for chunk in split_text(text):
        payload = tg_api("sendMessage", {"chat_id": TELEGRAM_CHAT_ID, "text": chunk})
        msg_id = (payload.get("result") or {}).get("message_id")
        log.info("Telegram text message sent (id=%s)", msg_id)
        time.sleep(1)  # keep message ordering


def send_media(path: Path, caption: str) -> None:
    """Send a photo/animation/video with caption; document as a fallback.

    Routing by file type:
      .mp4         -> sendVideo   (the real video, yt-dlp download)
      .gif         -> sendAnimation (Telegram converts it to an inline MP4
                      animation — the motion of the original is preserved;
                      sending it as a photo would freeze the first frame)
      anything else-> sendPhoto
    Every non-video path falls back to sendDocument if the primary method
    rejects the file.
    """
    suffix = path.suffix.lower()
    is_video = suffix == ".mp4"
    is_gif = suffix == ".gif"
    if is_video:
        method, field, mime = "sendVideo", "video", "video/mp4"
    elif is_gif:
        method, field, mime = "sendAnimation", "animation", "image/gif"
    else:
        method, field, mime = "sendPhoto", "photo", \
            mimetypes.guess_type(str(path))[0] or "image/jpeg"
    try:
        with open(path, "rb") as fh:
            payload = tg_api(
                method,
                {"chat_id": TELEGRAM_CHAT_ID, "caption": caption},
                files={field: (path.name, fh, mime)},
                timeout=UPLOAD_TIMEOUT,
            )
            msg_id = (payload.get("result") or {}).get("message_id")
            log.info("Telegram media message sent (id=%s, %s)", msg_id, method)
            return
    except Exception as exc:
        if is_video:
            raise
        if is_gif:
            # a GIF can still go out as a (static) photo — better a frozen
            # frame than no media at all; document is the last resort
            log.warning("sendAnimation failed (%s) — retrying as photo", exc)
            try:
                with open(path, "rb") as fh:
                    payload = tg_api(
                        "sendPhoto",
                        {"chat_id": TELEGRAM_CHAT_ID, "caption": caption},
                        files={"photo": (path.name, fh, "image/gif")},
                        timeout=UPLOAD_TIMEOUT,
                    )
                    msg_id = (payload.get("result") or {}).get("message_id")
                    log.info("Telegram media message sent (id=%s, sendPhoto)",
                             msg_id)
                    return
            except Exception as exc2:
                exc = exc2
        log.warning("media send failed (%s) — retrying as document", exc)
    with open(path, "rb") as fh:
        payload = tg_api(
            "sendDocument",
            {"chat_id": TELEGRAM_CHAT_ID, "caption": caption},
            files={"document": (path.name, fh, mime)},
            timeout=UPLOAD_TIMEOUT,
        )
        msg_id = (payload.get("result") or {}).get("message_id")
        log.info("Telegram document message sent (id=%s)", msg_id)


def detect_chat() -> int:
    """Helper mode: list chats the bot can see, to find the channel chat_id."""
    payload = tg_api("getUpdates", {"timeout": 0})
    chats = {}
    for update in payload.get("result", []):
        for key in ("channel_post", "edited_channel_post", "message",
                    "edited_message", "my_chat_member"):
            entry = update.get(key)
            if not entry:
                continue
            chat = entry.get("chat") or {}
            chat_id = chat.get("id")
            if chat_id is None:
                continue
            name = chat.get("title") or chat.get("username") or chat.get("first_name") or "?"
            chats[chat_id] = (chat.get("type", "?"), name)
    if not chats:
        print("\nNo chats found yet. Do this, then run again:")
        print("  1. Add your bot as an ADMIN of the channel.")
        print("  2. Post any message inside the channel.")
        print("  3. Run:  python nasa_apod_bot.py --detect-chat")
        return 1
    print("\nChats visible to your bot:")
    for chat_id, (kind, name) in sorted(chats.items()):
        print(f"  chat_id: {chat_id:<16}  type: {kind:<8}  name: {name}")
    print("\nYour channel's chat_id usually looks like -100XXXXXXXXXX.")
    print("Put it in the TELEGRAM_CHAT_ID secret.")
    return 0


# --------------------------------------------------------------------------- #
#  State (duplicate protection)                                                #
# --------------------------------------------------------------------------- #

def load_state() -> dict:
    try:
        return json.loads(Path(STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


APOD_STATE_HISTORY = 30   # days kept in posted_dates


def save_state(apod: dict) -> None:
    """
    Record the posted APOD. `date/title` always describe the NEWEST posted
    day (so the daily runs' latest-check keeps working), while the rolling
    `posted_dates` list lets the guardian verify — and backfill — any of the
    last 30 days without ever double-posting one.
    """
    state = load_state()
    dates = [d for d in state.get("posted_dates", []) if isinstance(d, str)]
    if state.get("date") and state["date"] not in dates:
        dates.append(state["date"])          # one-time migration of old states
    if apod.get("date") and apod["date"] not in dates:
        dates.append(apod["date"])
    dates = sorted(set(dates))[-APOD_STATE_HISTORY:]
    newest = state.get("date") or ""
    out = {"posted_dates": dates}
    if not apod.get("date") or apod["date"] >= newest:
        out.update({
            "date": apod.get("date") or newest,
            "title": apod.get("title") or state.get("title"),
            "posted_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
    else:                                     # backfill of an older day
        out.update({
            "date": newest,
            "title": state.get("title"),
            "posted_at_utc": state.get("posted_at_utc"),
        })
    Path(STATE_FILE).write_text(
        json.dumps(out, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


# --------------------------------------------------------------------------- #
#  Publishing                                                                  #
# --------------------------------------------------------------------------- #

def publish(apod: dict, media_path, video_preview: bool, translation: dict = None) -> None:
    """
    Post the APOD to the channel in Persian only.

      - media post with the Persian caption (series title, emoji + Persian
        title, Jalali date, credit, hashtags)
      - follow-up message with the full Persian explanation

    The English-only layout is kept purely as a defensive fallback for
    dry-run previews when no LLM is reachable.
    """
    if translation:
        header = build_persian_header(apod, translation, video_preview)
        if media_path is not None:
            send_media(media_path, header)
        else:
            log.warning("No media available — sending the post as text only")
            send_message(header)
        time.sleep(1)
        fa_text = translation["explanation_fa"]
        fa_text = append_signature(fa_text)
        if fa_text:
            send_message(fa_text)
        return

    full_post = build_full_post(apod, video_preview)
    if media_path is None:
        log.warning("No media available — sending the post as text only")
        send_message(full_post)
        return
    if len(full_post) <= MAX_CAPTION_LEN:
        send_media(media_path, full_post)
        return
    log.info("Post is longer than %d chars — splitting into media + text", MAX_CAPTION_LEN)
    send_media(media_path, build_header(apod, video_preview))
    time.sleep(1)
    explanation = normalize_explanation(apod.get("explanation"))
    explanation = append_signature(explanation) if explanation else CHANNEL_SIGNATURE
    if explanation:
        send_message(explanation)


# --------------------------------------------------------------------------- #
#  Main                                                                        #
# --------------------------------------------------------------------------- #

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Post NASA's Astronomy Picture of the Day to a Telegram channel."
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="build the post locally without sending it")
    parser.add_argument("--force", action="store_true",
                        help="post even if this APOD was already posted")
    parser.add_argument("--detect-chat", action="store_true",
                        help="list chat IDs visible to the bot, then exit")
    parser.add_argument("--date", metavar="YYYY-MM-DD", default=None,
                        help="post that specific APOD (guardian backfill for a "
                             "missed day); duplicate protection still applies")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-7s  %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.detect_chat:
        return detect_chat()

    if not NASA_API_KEY:
        log.warning("NASA_API_KEY is not set — falling back to DEMO_KEY (heavily rate-limited)")

    if not args.dry_run:
        missing = [
            name for name, value in (
                ("TELEGRAM_BOT_TOKEN", TELEGRAM_BOT_TOKEN),
                ("TELEGRAM_CHAT_ID", TELEGRAM_CHAT_ID),
            ) if not value
        ]
        if missing:
            log.error("Missing environment variables: %s", ", ".join(missing))
            return 2

    apod = fetch_apod(args.date)
    validate_apod(apod)
    log.info("APOD fetched: %s — %s", apod.get("date"), apod.get("title"))

    today_iso = datetime.now(timezone.utc).date().isoformat()
    force = args.force or os.environ.get("FORCE_POST", "").strip().lower() in ("1", "true", "yes", "on")
    if not args.dry_run and not force:
        state = load_state()
        posted_dates = set(state.get("posted_dates", []))
        if state.get("date"):
            posted_dates.add(state["date"])
        if apod.get("date") in posted_dates:
            if not args.date and apod.get("date") != today_iso:
                # The fetch had to walk BACK to an already-posted day: today's
                # entry is not published/discoverable yet (NASA-side lag or
                # outage). Log it loudly — a silent "success" here is exactly
                # how 2026-10-26 looked healthy while the channel stayed
                # postless. Later slots / the Meta-Guardian keep retrying.
                log.warning(
                    "TODAY'S APOD (%s) NOT YET AVAILABLE — newest served was "
                    "%s (already posted). Later slots will retry.",
                    today_iso, apod.get("date"))
            else:
                log.info("APOD for %s was already posted — nothing to do.", apod.get("date"))
            return 0

    media_path, video_preview = prepare_media(apod)
    if media_path is None and not args.dry_run:
        # Channel policy (2026-10-01): a NASA post without its picture is a
        # broken post. Fail the run instead of publishing text-only — the
        # backup cron run retries, and state.json stays untouched so nothing
        # is marked as posted.
        raise RuntimeError(
            "No usable media prepared for this APOD — aborting instead of "
            "posting text-only; the backup run will retry"
        )
    translation = translate_apod(apod) if TRANSLATION_AVAILABLE else None
    if translation:
        log.info("Persian translation ready (%d chars, emoji %s, %d hashtags)",
                 len(translation["explanation_fa"]), translation["emoji"],
                 len(translation["hashtags"]))
    elif not args.dry_run:
        # Channel policy is Persian-only — fail the run so the backup cron
        # run retries with a fresh LLM connection instead of posting English.
        raise RuntimeError(
            "Persian translation unavailable — aborting (Persian-only policy) "
            "so the backup run can retry"
        )
    else:
        log.warning("No Persian translation — showing the English fallback "
                    "(dry run only)")

    if args.dry_run:
        print("\n" + "=" * 62)
        print("POST PREVIEW (dry run — nothing was sent)")
        print("=" * 62)
        if translation:
            print(build_persian_header(apod, translation, video_preview))
            print("\n" + append_signature(translation["explanation_fa"]))
        else:
            print(build_full_post(apod, video_preview))
        print("=" * 62)
        if media_path:
            target = Path("apod_dry_run" + media_path.suffix)
            target.write_bytes(media_path.read_bytes())
            print(f"Media saved locally to: {target.resolve()}")
        else:
            print("No media could be downloaded (the post would be text-only).")
        return 0

    publish(apod, media_path, video_preview, translation)
    save_state(apod)
    log.info("Posted APOD for %s successfully.", apod.get("date"))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        log.error("FAILED: %s", exc)
        sys.exit(1)
