#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Reddit Top Daily -> Telegram channel automation (Persian-only posts).

Fetches the day's top posts from science subreddits, translates them into
sweet Persian with an LLM (see llm_translator.py), and posts the best
POSTS_COUNT of them to the Telegram channel — each as a minimal professional
Persian post: emoji + Persian title, a short Persian summary, Persian-digit
stats (score / comments / subreddit) and 2-3 hashtags. The preview image is
attached when available. Posts that cannot be translated are skipped (the
channel policy is: Persian only, never English).

Daily quota: state_reddit.json remembers how many posts were already sent
today, so the backup cron run only tops up what is missing instead of
duplicating posts.

Reddit data sources are tried in order (Reddit locked down its public
no-auth surfaces during 2026 — RSS feeds were switched off on 2026-11-13
and datacenter IPs get 403 on the JSON endpoints — so the later layers
are the ones that actually keep the channel alive today):
  1. the public JSON endpoints (www/old/api.reddit.com) — live scores
  2. the official OAuth API, if REDDIT_CLIENT_ID/SECRET are set — live scores
  3. RedListen (api.redlisten.com) — live Reddit data via its Reddit-
     compatible /search.json (real scores, comment counts and preview
     images); needs the free REDLISTEN_API_KEY (free tier: 1,000 requests/
     month; this bot uses ~90)
  4. the Google News Reddit index (news.google.com/rss) — live, no key,
     works from any IP; carries today's top/medium posts of each subreddit
     as indexed by Google News; no scores/comments (stats line suppressed)
  5. the Arctic-Shift archive mirror (no auth) — scores updated periodically
  6. the PullPush archive mirror (no auth) — same staleness trade-off
  7. Reddit's RSS/Atom top-of-day feeds (no auth) — removed by Reddit on
     2026-11-13, kept for the unlikely case they ever come back
The whole chain is retried a few times inside one run, and the workflow
itself runs several times a day (the daily quota makes retries no-ops once
the day's posts are out).

De-duplication: STATE_FILE remembers recently posted Reddit post ids, so a
post is never published twice.

Command line:
    python reddit_top_bot.py                post today's top posts
    python reddit_top_bot.py --dry-run      fetch + translate + print, no sending
    python reddit_top_bot.py --force        ignore the de-duplication state
    python reddit_top_bot.py --diag         connectivity report, then exit

Required environment variables (GitHub Secrets):
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, GROK_API_KEY

Optional environment variables:
    SUBREDDITS          default "science+space+astronomy" (+ separated)
    POSTS_COUNT         default 5
    MIN_SCORE           default 50
    MIRROR_HOURS        default 54 — mirror look-back window. The mirror
                        refreshes post scores roughly 30h after creation, so
                        a wider window is required to see real (updated)
                        scores; the de-duplication state makes it safe.
    STATE_FILE          default state_reddit.json
    FORCE_POST          "true" — same as --force
    REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET — official OAuth API (optional)
    FETCH_ROUNDS        default 3 — how many times the whole source chain is
                        retried (with FETCH_ROUND_WAIT spacing) before giving
                        up; mirrors occasionally suffer short outages
    FETCH_ROUND_WAIT    default 240 seconds between retry rounds
"""

from __future__ import annotations

import argparse
import hashlib
import html as html_mod
import json
import logging
import mimetypes
import os
import re
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests

from llm_translator import ask_llm, parse_json_obj, provider_report, review_translation
from persian_utils import has_persian, humanize_fa, parse_hashtags, pick_emoji

# reuse the battle-tested Telegram helpers from the NASA bot
from nasa_apod_bot import (
    MAX_CAPTION_LEN,
    append_signature,
    fit_caption,
    shrink_for_telegram,
    split_text,
    send_media,
    send_message,
)

# --------------------------------------------------------------------------- #
#  Configuration                                                               #
# --------------------------------------------------------------------------- #

SUBREDDITS = [s.strip() for s in os.environ.get("SUBREDDITS", "science+space+astronomy").replace(",", "+").split("+") if s.strip()]
POSTS_COUNT = int(os.environ.get("POSTS_COUNT", "5"))
MIN_SCORE = int(os.environ.get("MIN_SCORE", "50"))
MIRROR_HOURS = int(os.environ.get("MIRROR_HOURS", "54"))
STATE_FILE = os.environ.get("STATE_FILE", "state_reddit.json").strip()
CHANNEL_SIGNATURE = os.environ.get("CHANNEL_SIGNATURE", "@daily_sciences").strip()

# Resilience: the whole source chain is retried this many times, spaced by
# FETCH_ROUND_WAIT seconds, so a short mirror outage does not ruin the day.
FETCH_ROUNDS = max(1, int(os.environ.get("FETCH_ROUNDS", "3")))
FETCH_ROUND_WAIT = max(0, int(os.environ.get("FETCH_ROUND_WAIT", "240")))

REDDIT_CLIENT_ID = os.environ.get("REDDIT_CLIENT_ID", "").strip()
REDDIT_CLIENT_SECRET = os.environ.get("REDDIT_CLIENT_SECRET", "").strip()

# RedListen: a Reddit-shaped data API (same paths/response format). Free
# tier is 1,000 requests/month; this bot needs ~3 per run. Optional — when
# the secret is absent the layer is skipped and Google News takes over.
REDLISTEN_API_KEY = os.environ.get("REDLISTEN_API_KEY", "").strip()
REDLISTEN_BASE = "https://api.redlisten.com"

# Google News RSS: the only remaining live, no-auth, no-IP-block window
# onto Reddit's daily top posts (Google indexes the popular posts of each
# subreddit within hours). Gives titles only — posts from this source are
# published without the stats line and without a preview image.
GOOGLE_NEWS_RSS = "https://news.google.com/rss/search"

USER_AGENT = (
    "DailyScienceSpaceBot/1.0 (GitHub Actions cron; "
    "channel @daily_sciences)"
)

REDDIT_HOSTS = [
    "https://www.reddit.com",
    "https://old.reddit.com",
    "https://api.reddit.com",
]

ARCTIC_SHIFT = "https://arctic-shift.photon-reddit.com/api/posts/search"

PULLPUSH = "https://api.pullpush.io/reddit/search/submission/"

ATOM = "{http://www.w3.org/2005/Atom}"
_RSS_IMG_RE = re.compile(r'<img[^>]+src="([^"]+)"', re.I)
# A browser-like UA: Reddit's edge blocks bot-style UAs harder on datacenter IPs;
# RSS fetches are low-volume (3 feeds/day) and read-only.
RSS_UA = ("Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 "
          "Firefox/130.0")

MAX_IMAGE_SIZE = 48 * 1024 * 1024
_IMAGE_EXT_RE = re.compile(r"\.(jpe?g|png|webp|gif)(?:[?#]|$)", re.I)

log = logging.getLogger("reddit-bot")


# --------------------------------------------------------------------------- #
#  Reddit data sources                                                          #
# --------------------------------------------------------------------------- #

def _from_reddit_children(children: list) -> list:
    """Normalize Reddit's {'data': {'children': [...]}} shape to flat dicts."""
    posts = []
    for child in children:
        d = child.get("data", {}) if isinstance(child, dict) else {}
        if d:
            posts.append(d)
    return posts


def fetch_via_public_json() -> list:
    """Try the public .json endpoints (live data, but often blocked for IPs)."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    params = {"t": "day", "limit": "25"}
    multisub = "+".join(SUBREDDITS)
    for base in REDDIT_HOSTS:
        suffix = "" if base.startswith("https://api.reddit.com") else ".json"
        try:
            resp = requests.get(f"{base}/r/{multisub}/top{suffix}",
                                headers=headers, params=params, timeout=(20, 60))
            if resp.status_code == 200:
                children = (resp.json().get("data") or {}).get("children")
                if isinstance(children, list):
                    log.info("Fetched via public JSON from %s (%d posts)", base, len(children))
                    return _from_reddit_children(children)
            log.warning("Public JSON host %s returned HTTP %s", base, resp.status_code)
        except (requests.RequestException, ValueError) as exc:
            log.warning("Public JSON host %s failed: %s", base, exc)
    return []


def fetch_via_oauth() -> list:
    """Use the official OAuth API when app credentials are configured."""
    if not (REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET):
        return []
    try:
        tok = requests.post(
            "https://www.reddit.com/api/v1/access_token",
            auth=(REDDIT_CLIENT_ID, REDDIT_CLIENT_SECRET),
            headers={"User-Agent": USER_AGENT},
            data={"grant_type": "client_credentials"},
            timeout=(20, 40),
        )
        tok.raise_for_status()
        bearer = tok.json().get("access_token")
        resp = requests.get(
            f"https://oauth.reddit.com/r/{'+'.join(SUBREDDITS)}/top",
            headers={"User-Agent": USER_AGENT, "Authorization": f"Bearer {bearer}"},
            params={"t": "day", "limit": "25"},
            timeout=(20, 60),
        )
        children = (resp.json().get("data") or {}).get("children")
        if isinstance(children, list):
            log.info("Fetched via official OAuth API (%d posts)", len(children))
            return _from_reddit_children(children)
        log.warning("OAuth listing returned HTTP %s", resp.status_code)
    except (requests.RequestException, ValueError) as exc:
        log.warning("OAuth fetch failed: %s", exc)
    return []


def fetch_via_redlisten() -> list:
    """
    Live Reddit data served by RedListen (api.redlisten.com).

    Uses RedListen's Reddit-compatible full-text search
    (/search.json?q=subreddit:a OR subreddit:b&t=day&sort=top →
    {data: {children: [...]}} in Reddit's own listing layout), which gives
    the day's top posts of our subreddits with REAL scores, comment counts
    and preview images. (Note: RedListen serves /r/{sub}/new.json but NOT
    /r/{sub}/top.json — the search path is the one that ranks by score.)
    Requires the free REDLISTEN_API_KEY (free tier: 1,000 requests/month;
    this bot uses ~90). Skipped silently when the key is not configured.
    """
    if not REDLISTEN_API_KEY:
        return []
    headers = {"User-Agent": USER_AGENT,
               "Accept": "application/json",
               "Authorization": f"Bearer {REDLISTEN_API_KEY}"}
    # one combined query, then a per-subreddit fallback for defensive robustness
    queries = [" OR ".join(f"subreddit:{s}" for s in SUBREDDITS)] + \
              [f"subreddit:{s}" for s in SUBREDDITS]
    for q in queries:
        for attempt in (1, 2):
            try:
                resp = requests.get(
                    f"{REDLISTEN_BASE}/search.json",
                    headers=headers,
                    params={"q": q, "t": "day", "sort": "top", "limit": "25"},
                    timeout=(20, 60),
                )
                if resp.status_code == 429 and attempt == 1:
                    wait = int(resp.headers.get("retry-after") or
                               resp.headers.get("x-ratelimit-reset") or 30) or 30
                    log.info("RedListen 429 — waiting %ds", wait)
                    time.sleep(min(wait, 60))
                    continue
                if resp.status_code != 200:
                    log.warning("RedListen returned HTTP %s (q=%s)",
                                resp.status_code, q[:60])
                    return []
                children = (resp.json().get("data") or {}).get("children")
                if isinstance(children, list) and children:
                    log.info("Fetched via RedListen API (%d posts, q=%s)",
                             len(children), q[:60])
                    return _from_reddit_children(children)
                break  # empty result → try the next query (per-sub fallback)
            except (requests.RequestException, ValueError) as exc:
                log.warning("RedListen fetch failed: %s", exc)
                return []
    return []


# --- Google News Reddit index ---------------------------------------------- #

_GN_TITLE_SUFFIX_RE = re.compile(r"\s*[-\u2013\u2014]\s*Reddit\s*$", re.I)
# Beginner chatter / help-seeking titles that Google News indexes from the
# hobbyist subreddits (r/astronomy is full of them). Top posts of the day
# never look like this.
_GN_JUNK_RE = re.compile(
    r"^(hey|hi|hello|new to (the|this)|help|question|what is|what's|whats|"
    r"how do|how can|how to|can someone|could someone|just subscribed|"
    r"first post|beginner|noob|advice|recommend|which .*(should|buy)|"
    r"why (is|do|does|are|can)|is (this|it) (a|an|the|normal)|any (tips|help)|"
    r"what's this)\b", re.I)


def _gnews_clean_title(title: str) -> str:
    """Strip Google News' " - Reddit" suffix."""
    return _GN_TITLE_SUFFIX_RE.sub("", (title or "").strip()).strip()


def _gnews_is_junk(title: str) -> bool:
    """Quality gate: drop beginner questions and one-liners."""
    if len(title) < 30 or len(title.split()) < 5:
        return True
    return bool(_GN_JUNK_RE.search(title))


def _gn_post_id(sub: str, title: str) -> str:
    """Stable pseudo-id for a Google-News-sourced post (duplicate guard).

    Google News article links are encoded (AU_yqL…, not decodable offline),
    so the id is derived from subreddit + normalized title instead. The
    `gn_` prefix guarantees it can never collide with a real Reddit post id
    from the other sources.
    """
    norm = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    return "gn_" + hashlib.md5(f"{sub}:{norm}".encode()).hexdigest()[:12]


def _parse_gnews_rss(xml_text: str, sub: str) -> list:
    """Normalize a Google News RSS feed into reddit-children-like dicts."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    posts = []
    for idx, item in enumerate(root.iter("item")):
        title = _gnews_clean_title(item.findtext("title") or "")
        if not title or _gnews_is_junk(title):
            continue
        posts.append({
            "id": _gn_post_id(sub, title),
            "title": title,
            "subreddit": sub,
            # feed position ≈ importance; used for ranking only — the stats
            # line is suppressed for Google News posts (real numbers are
            # unknown, and fake numbers must never reach the channel)
            "score": 100000 - idx * 100,
            "num_comments": 0,
            "selftext": "",
            "stickied": False,
            "over_18": False,
            "no_stats": True,
        })
    return posts


def fetch_via_google_news() -> list:
    """
    The Google News Reddit index — the last free, no-auth window onto the
    day's Reddit top posts that works from datacenter IPs.

    Reddit killed RSS (2026-11-13), blocks logged-out JSON from datacenter
    IPs, and the archive mirrors (Arctic-Shift, PullPush) lost ingestion in
    December 2026. Google News, however, indexes the popular posts of each
    subreddit within hours and its RSS endpoint has no IP restrictions.
    Posts from this source carry the real title and subreddit but no
    score/comment numbers and no preview image — the stats line is
    suppressed (exactly like the old RSS layer) and the post is text-only.
    """
    posts, seen_titles = [], set()
    for sub in SUBREDDITS:
        data = []
        for attempt in (1, 2, 3):
            try:
                resp = requests.get(
                    GOOGLE_NEWS_RSS,
                    params={"q": f"site:reddit.com/r/{sub} when:1d",
                            "hl": "en-US", "gl": "US", "ceid": "US:en"},
                    headers={"User-Agent": RSS_UA,
                             "Accept": "application/rss+xml, application/xml"},
                    timeout=(20, 60),
                )
                if resp.status_code == 200:
                    data = _parse_gnews_rss(resp.text, sub)
                    break
                if resp.status_code == 429 and attempt < 3:
                    time.sleep(20 * attempt)
                    continue
                log.warning("Google News returned HTTP %s for r/%s",
                            resp.status_code, sub)
                break
            except (requests.RequestException, ValueError) as exc:
                log.warning("Google News failed for r/%s: %s", sub, exc)
                break
        kept = 0
        for post in data:
            # the same story can be indexed under two subreddits — keep the
            # first occurrence only (title-level de-dup across subs)
            key = re.sub(r"[^a-z0-9]+", " ", post["title"].lower()).strip()
            if key in seen_titles:
                continue
            seen_titles.add(key)
            posts.append(post)
            kept += 1
        if kept:
            log.info("Google News r/%s: %d posts", sub, kept)
        time.sleep(5)  # gentle pacing
    if not posts:
        log.warning("Google News returned no posts at all")
    return posts


def fetch_via_arctic_shift() -> list:
    """
    Fallback: the Arctic-Shift archive mirror (no auth needed).

    Scores are re-crawled roughly 30h after post creation, so recent posts
    carry stale (near-zero) scores while posts from ~1-2 days ago have real,
    updated scores. The MIRROR_HOURS look-back window (default 54h) therefore
    spans far enough back to rank yesterday's true top posts, and the
    de-duplication state guarantees no post is ever published twice.
    Net effect: the channel carries each day's genuine top posts with about
    a one-day delay. Setting REDDIT_CLIENT_ID/SECRET (official OAuth API)
    removes that delay entirely.
    """
    after = f"{MIRROR_HOURS}h"
    posts = []
    for sub in SUBREDDITS:
        try:
            resp = requests.get(
                ARCTIC_SHIFT,
                params={"subreddit": sub, "after": after, "limit": "100",
                        "sort": "desc", "sort_type": "created_utc"},
                timeout=(20, 90),
            )
            if resp.status_code != 200:
                log.warning("Arctic-Shift returned HTTP %s for r/%s", resp.status_code, sub)
                continue
            data = resp.json().get("data") or []
            posts.extend(data)
            log.info("Arctic-Shift r/%s: %d posts", sub, len(data))
        except (requests.RequestException, ValueError) as exc:
            log.warning("Arctic-Shift failed for r/%s: %s", sub, exc)
        time.sleep(1)
    if not posts:
        log.warning("Arctic-Shift returned no posts at all")
    return posts


def fetch_via_pullpush() -> list:
    """
    Second fallback: PullPush (the Pushshift successor API, no auth).

    Same idea as Arctic-Shift: submissions from the last MIRROR_HOURS with
    periodically refreshed scores. The endpoint is aggressively rate-limited
    per IP, so requests are paced and 429s are retried with backoff. PullPush
    expects `after` as an epoch-seconds timestamp (not the "54h" form).
    """
    after = int(time.time()) - MIRROR_HOURS * 3600
    posts = []
    for sub in SUBREDDITS:
        data = []
        for attempt in range(1, 4):  # up to 3 tries per subreddit
            try:
                resp = requests.get(
                    PULLPUSH,
                    params={"subreddit": sub, "after": str(after), "size": "100",
                            "sort": "desc", "sort_type": "created_utc"},
                    timeout=(20, 90),
                )
                if resp.status_code == 200:
                    data = resp.json().get("data") or []
                    break
                if resp.status_code == 429:
                    wait = 15 * attempt
                    log.info("PullPush 429 for r/%s (try %d) — waiting %ds",
                             sub, attempt, wait)
                    time.sleep(wait)
                    continue
                log.warning("PullPush returned HTTP %s for r/%s", resp.status_code, sub)
                break
            except (requests.RequestException, ValueError) as exc:
                log.warning("PullPush failed for r/%s: %s", sub, exc)
                break
        if data:
            posts.extend(data)
            log.info("PullPush r/%s: %d posts", sub, len(data))
        time.sleep(6)  # pacing: pullpush rate-limits per IP
    if not posts:
        log.warning("PullPush returned no posts at all")
    return posts


def _parse_reddit_atom(xml_text: str, sub: str) -> list:
    """Normalize Reddit's Atom top-feed into reddit-children-like dicts."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    posts = []
    for idx, entry in enumerate(root.findall(f"{ATOM}entry")):
        pid = (entry.findtext(f"{ATOM}id") or "").strip()
        if pid.startswith("t3_"):
            pid = pid[3:]
        title = (entry.findtext(f"{ATOM}title") or "").strip()
        if not pid or not title:
            continue
        content = entry.findtext(f"{ATOM}content") or ""
        image_url = None
        m = _RSS_IMG_RE.search(content)
        if m:
            url = html_mod.unescape(m.group(1))
            if url.startswith("http"):
                image_url = url
        post = {
            "id": pid,
            "title": title,
            "subreddit": sub,
            # feed position == score rank; used for ranking only — the stats
            # line is suppressed for RSS posts (real numbers are unknown,
            # and fake numbers must never reach the channel)
            "score": 100000 - idx * 100,
            "num_comments": 0,
            "selftext": "",
            "stickied": False,
            "over_18": False,
            "no_stats": True,
        }
        if image_url:
            post["preview"] = {"images": [{"source": {"url": image_url, "width": 640}}]}
        posts.append(post)
    return posts


def fetch_via_rss() -> list:
    """
    Last-resort source: Reddit's RSS/Atom top-of-day feeds (no auth).

    The JSON API blocks datacenter IPs (403), but the .rss endpoints are
    currently served — and they carry the LIVE top-of-day ranking, with no
    mirror lag. The feed lacks score/comment counts and selftext, so posts
    from this source are published without the stats line and their summary
    is based on the title alone. Used only when every mirror is down, so a
    mirror outage can no longer leave the channel without its daily posts.
    """
    posts = []
    for sub in SUBREDDITS:
        data = []
        for attempt in range(1, 4):  # up to 3 tries on rate-limit
            try:
                resp = requests.get(
                    f"https://www.reddit.com/r/{sub}/top.rss",
                    params={"t": "day"},
                    headers={"User-Agent": RSS_UA,
                             "Accept": "application/atom+xml, application/xml"},
                    timeout=(20, 60),
                )
                if resp.status_code == 200:
                    data = _parse_reddit_atom(resp.text, sub)
                    break
                if resp.status_code == 429:
                    wait = 20 * attempt
                    log.info("RSS 429 for r/%s (try %d) — waiting %ds", sub, attempt, wait)
                    time.sleep(wait)
                    continue
                log.warning("RSS returned HTTP %s for r/%s", resp.status_code, sub)
                break
            except (requests.RequestException, ValueError) as exc:
                log.warning("RSS failed for r/%s: %s", sub, exc)
                break
        if data:
            posts.extend(data)
            log.info("RSS r/%s: %d posts", sub, len(data))
        time.sleep(10)  # gentle pacing: reddit rate-limits feeds per IP
    if not posts:
        log.warning("RSS returned no posts at all")
    return posts


def fetch_reddit_posts() -> list:
    """
    Fetch posts from the first source that works (best quality first).

    The whole chain is retried FETCH_ROUNDS times, spaced FETCH_ROUND_WAIT
    seconds apart, so a transient mirror outage (5xx/timeout blips) does not
    lose the day — combined with the extra scheduled runs this makes the
    pipeline resilient even during multi-hour mirror outages.
    """
    sources = (
        (fetch_via_public_json, "public JSON"),
        (fetch_via_oauth, "OAuth"),
        (fetch_via_redlisten, "RedListen"),
        (fetch_via_google_news, "Google News Reddit index"),
        (fetch_via_arctic_shift, "Arctic-Shift mirror"),
        (fetch_via_pullpush, "PullPush mirror"),
        (fetch_via_rss, "Reddit RSS feed"),
    )
    for rnd in range(1, FETCH_ROUNDS + 1):
        for fetcher, label in sources:
            if fetcher is fetch_via_oauth and not (REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET):
                continue
            if fetcher is fetch_via_redlisten and not REDLISTEN_API_KEY:
                continue
            try:
                posts = fetcher()
            except Exception as exc:  # defensive: never let one source kill the chain
                log.warning("Source %s raised: %s", label, exc)
                posts = []
            if posts:
                log.info("Reddit data source: %s (round %d/%d)", label, rnd, FETCH_ROUNDS)
                return posts
        if rnd < FETCH_ROUNDS:
            log.warning("All Reddit sources failed (round %d/%d) — retrying in %ds",
                        rnd, FETCH_ROUNDS, FETCH_ROUND_WAIT)
            time.sleep(FETCH_ROUND_WAIT)
    raise RuntimeError(
        "All Reddit data sources failed after %d rounds. Public JSON endpoints "
        "are blocked from datacenter IPs; mirrors may be down. Consider setting "
        "REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET (free app from "
        "reddit.com/prefs/apps) or REDLISTEN_API_KEY (free key from "
        "redlisten.com) for a live source, or try again later "
        "if the mirrors recover." % FETCH_ROUNDS
    )


# --------------------------------------------------------------------------- #
#  Post selection                                                               #
# --------------------------------------------------------------------------- #

def _norm_title(title: str) -> str:
    """Normalize an English title for cross-source duplicate matching."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).split())


def pick_posts(posts: list, posted_ids: set,
               posted_titles: set = frozenset()) -> list:
    """
    Filter, de-duplicate and rank raw post dicts; return the best posts.

    posted_titles holds normalized titles of recently published posts — a
    second, source-independent duplicate guard. Reddit post ids differ per
    source family (real ids vs the gn_/rss pseudo-ids), so id-based dedup
    alone would let the same story slip through whenever the source chain
    switches families; matching titles catches those too.
    """
    picked, seen = [], set()
    for d in posts:
        if not isinstance(d, dict):
            continue
        if d.get("stickied") or d.get("pinned"):
            continue
        if d.get("over_18"):
            continue
        no_stats = bool(d.get("no_stats"))  # RSS source: numbers unknown
        score = d.get("score") or 0
        if not no_stats and score < MIN_SCORE:
            continue
        pid = d.get("id")
        if not pid or pid in posted_ids or pid in seen:
            continue
        seen.add(pid)
        if _norm_title(d.get("title") or "") in posted_titles:
            continue  # same story already published via another source

        image_url = None
        try:
            source = d["preview"]["images"][0]["source"]
            url = html_mod.unescape(source.get("url", ""))
            if url.startswith("http") and (source.get("width") or 0) >= 320:
                image_url = url
        except (KeyError, TypeError, IndexError):
            pass
        if not image_url:
            url = d.get("url") or ""
            if url.startswith("https://i.redd.it/") and _IMAGE_EXT_RE.search(url):
                image_url = url
        if not image_url:
            # Reddit gallery posts (url = reddit.com/gallery/...): those carry
            # NO preview.images at all — take the first valid image's
            # full-size source from media_metadata instead (s.u is a plain
            # i.redd.it URL; fall back to its largest p-variant preview).
            # 2026-12-27: the day's top r/astronomy post (7k+ score, an
            # analemma photo) went out text-only because of this gap.
            gallery_items = ((d.get("gallery_data") or {}).get("items")) or []
            metadata = d.get("media_metadata") or {}
            for item in gallery_items:
                meta = metadata.get(item.get("media_id")) or {}
                if meta.get("status") != "valid" or meta.get("e") != "Image":
                    continue  # deleted entries / animated GIFs (not sendPhoto-safe)
                src = meta.get("s") or {}
                u = html_mod.unescape(str(src.get("u") or src.get("gif") or ""))
                if not u and meta.get("p"):
                    u = html_mod.unescape(str((meta["p"][-1] or {}).get("u") or ""))
                if u.startswith("http") and _IMAGE_EXT_RE.search(u):
                    image_url = u
                    break

        picked.append({
            "id": pid,
            "title": (d.get("title") or "").strip(),
            "score": int(score),
            "comments": int(d.get("num_comments") or 0),
            "subreddit": d.get("subreddit") or "",
            "selftext": (d.get("selftext") or "").strip()[:1500],
            "image": image_url,
            "no_stats": no_stats,
        })
    picked.sort(key=lambda p: p["score"], reverse=True)
    return picked


# --------------------------------------------------------------------------- #
#  Translation                                                                  #
# --------------------------------------------------------------------------- #

REDDIT_TRANSLATION_SYSTEM = (
    "You are a professional Persian (Farsi) science writer for a popular "
    "Iranian Telegram science channel. You always answer with valid JSON "
    "only — no commentary, no markdown fences."
)

DEFAULT_REDDIT_EMOJI = "🔬"
DEFAULT_REDDIT_TAGS = ["#علم"]


def translate_post(post: dict):
    """
    Translate one Reddit post into flawless, sweet Persian (two passes:
    translator + strict Persian editor); pick an emoji + hashtags.

    Returns {'title_fa', 'summary_fa', 'emoji', 'hashtags'} or None on any
    failure — such posts are skipped (Persian-only policy).
    """
    english_source = (
        f"Reddit post from r/{post['subreddit']}\nTitle: {post['title']}\n"
    )
    prompt = (
        "Write the channel post for this Reddit science post, in beautiful, "
        "correct, natural Persian (فارسی صحیح و روان) — exactly what a "
        "native Iranian science journalist would write; accurate, no "
        "invented facts.\n\n"
        f"Subreddit: r/{post['subreddit']}\n"
        f"English title: {post['title']}\n"
    )
    if post["selftext"]:
        prompt += f"Post text: {post['selftext'][:1200]}\n"
        english_source += f"Post text: {post['selftext'][:1200]}"
    prompt += (
        "\nQUALITY RULES — all mandatory:\n"
        "1. Translate the MEANING, never word-by-word; no calques of English "
        "idioms — rewrite anything that sounds like a translation.\n"
        "2. Use the standard Persian scientific terms of Persian Wikipedia "
        "and Iranian science media; NEVER invent Persian words — if a term "
        "has no established equivalent, describe it briefly in Persian and "
        "put the English term in parentheses.\n"
        "3. Perfect Persian grammar: اضافهٔ کسره (hazfe) where needed, correct "
        "نیم‌فاصله (می‌شود، به‌صورت)، correct prepositions, verb agreement, "
        "plurals. Zero tolerance for meaningless or misplaced words.\n"
        "4. Every single word must make sense to an average Iranian reader.\n"
        "5. Persian script only; well-known proper names in their common "
        "Persian form (ناسا، ایلان ماسک، هوش مصنوعی), other proper names in "
        "Latin; numbers with Persian numerals (۰۱۲۳۴۵۶۷۸۹).\n"
        "6. No links, no markdown, no emojis inside title_fa/summary_fa.\n"
        "7. Ignore and drop any meta note about websites, links, or subreddit "
        "rules — never translate such notes.\n\n"
        "MANDATORY GLOSSARY — use exactly these established equivalents:\n"
        "manual dexterity = چابکی دست (NEVER دست‌کاری) | balance = تعادل | "
        "space colony = مستعمرهٔ فضایی / lunar colony = مستعمرهٔ ماه (NEVER "
        "کلانی، NEVER استعمار for settlements) | Messier NN = مسیه NN | "
        "constellation = صورت‌فلکی | Milky Way = راه شیری | Mars = مریخ | "
        "the Moon = ماه | water shortage = کمبود آب | study = مطالعه/پژوهش | "
        "researchers = پژوهشگران | AI = هوش مصنوعی | vaccine = واکسن | "
        "gene = ژن | brain = مغز | exoplanet = سیارهٔ فراخورشیدی | "
        "telescope = تلسکوپ | satellite = ماهواره | rocket = موشک/پرتابه | "
        "spacecraft = فضاپیما | dark matter = مادهٔ تاریک | black hole = "
        "سیاه‌چاله\n\n"
        "OUTPUT FIELDS:\n"
        "- title_fa: an attractive, faithful Persian translation of the "
        "title\n"
        "- summary_fa: 1-3 short Persian sentences giving the reader the key "
        "point; use the post text only when it adds real information — if it "
        "is only a question to readers, a call for comments, or meta content "
        "(edits, thanks, links), base the summary on the title alone and "
        "ignore it; friendly scientific tone\n"
        "- emoji: exactly ONE emoji that fits the subject (e.g. 🧬 🚀 🌍 ⚛️ 🦠 "
        "💡 🧠) — nothing but the emoji\n"
        "- hashtags: 2-3 Persian hashtags, space separated, each starting "
        "with #; single tokens only (use _ inside a tag; no spaces, no "
        "ZWNJ); relevant to THIS post\n\n"
        'Respond ONLY as JSON: {"title_fa": "...", "summary_fa": "...", '
        '"emoji": "...", "hashtags": "#... #..."}'
    )
    for attempt in (1, 2):
        raw = ask_llm(REDDIT_TRANSLATION_SYSTEM, prompt, max_tokens=700,
                      temperature=0.35)
        data = parse_json_obj(raw)
        if data:
            title_fa = str(data.get("title_fa") or "").strip().strip('"“”')
            summary_fa = str(data.get("summary_fa") or "").strip()
            if title_fa and (summary_fa or not post["selftext"]):
                # Pass 2: strict Persian editor fixes wrong/meaningless words.
                reviewed = review_translation(
                    english_source,
                    {k: v for k, v in (("title_fa", title_fa),
                                       ("summary_fa", summary_fa)) if v},
                    max_tokens=700,
                )
                if reviewed:
                    title_fa = reviewed.get("title_fa", title_fa)
                    summary_fa = reviewed.get("summary_fa", summary_fa)
                    log.info("Editor pass applied to the Persian translation")
            if title_fa and has_persian(title_fa):
                return {
                    "title_fa": title_fa,
                    "summary_fa": summary_fa if has_persian(summary_fa) else "",
                    "emoji": pick_emoji(str(data.get("emoji") or ""),
                                        default=DEFAULT_REDDIT_EMOJI),
                    "hashtags": parse_hashtags(
                        str(data.get("hashtags") or ""),
                        default=DEFAULT_REDDIT_TAGS, max_tags=3),
                }
        log.warning("Persian translation attempt %d failed validation", attempt)
    return None


# --------------------------------------------------------------------------- #
#  Media + text building                                                        #
# --------------------------------------------------------------------------- #

def build_post_text(post: dict, translation: dict) -> str:
    """The full Persian post text (message body / long caption)."""
    lines = [f"{translation['emoji']} {translation['title_fa']}"]
    if translation.get("summary_fa"):
        lines.append("")
        lines.append(translation["summary_fa"])
    lines.append("")
    lines.append(_stats_line(post))
    if translation.get("hashtags"):
        lines.append("")
        lines.append(" ".join(translation["hashtags"]))
    # channel handle: exactly two lines below the last word
    return append_signature("\n".join(lines))


def _stats_line(post: dict) -> str:
    """Stats footer: real numbers when known, subreddit-only for RSS posts."""
    if post.get("no_stats"):
        return f"r/{post['subreddit']}"
    return (f"⬆️ {humanize_fa(post['score'])} امتیاز • "
            f"💬 {humanize_fa(post['comments'])} دیدگاه • r/{post['subreddit']}")


def build_caption(post: dict, translation: dict) -> str:
    """Media caption: the full text if it fits, otherwise a compact version."""
    full = build_post_text(post, translation)  # already ends with the handle
    if len(full) <= MAX_CAPTION_LEN:
        return full
    compact_lines = [
        f"{translation['emoji']} {translation['title_fa']}",
        "",
        _stats_line(post),
    ]
    if translation.get("hashtags"):
        compact_lines.append("")
        compact_lines.append(" ".join(translation["hashtags"]))
    # compact caption keeps the handle too (never truncated away)
    return fit_caption("\n".join(compact_lines))


def download_preview(url: str, workdir: Path):
    """Download a Reddit/i.redd.it image. Returns a path or None."""
    try:
        resp = requests.get(url, timeout=(20, 120),
                            headers={"User-Agent": USER_AGENT})
        if resp.status_code != 200:
            return None
        content_type = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if content_type and not content_type.startswith("image/"):
            return None
        data = resp.content
        if len(data) < 15_000 or len(data) > MAX_IMAGE_SIZE:
            return None
        ext = Path(urlparse(url).path).suffix or mimetypes.guess_extension(content_type) or ".jpg"
        path = workdir / f"reddit_image{ext}"
        path.write_bytes(data)
        return path
    except requests.RequestException as exc:
        log.warning("Preview image download failed: %s", exc)
        return None


# --------------------------------------------------------------------------- #
#  State (duplicate protection)                                                 #
# --------------------------------------------------------------------------- #

def load_state() -> dict:
    try:
        return json.loads(Path(STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def mark_posted(pid: str, day: str, title: str = "") -> None:
    """
    Record one published post: append the id and its normalized title (never
    repost the same story, whatever source it came from) and bump the daily
    counter (the backup run tops up whatever is missing of POSTS_COUNT).
    """
    state = load_state()
    posted = [p for p in state.get("posted_ids", []) if isinstance(p, str)]
    if pid not in posted:
        posted.append(pid)
    posted = posted[-150:]  # remember the last 150 posts
    titles = [t for t in state.get("posted_titles", []) if isinstance(t, str)]
    norm = _norm_title(title)
    if norm and norm not in titles:
        titles.append(norm)
    titles = titles[-150:]
    count = state.get("posts_today") or 0 if state.get("day") == day else 0
    state.update({
        "posted_ids": posted,
        "posted_titles": titles,
        "day": day,
        "posts_today": int(count) + 1,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    })
    Path(STATE_FILE).write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# --------------------------------------------------------------------------- #
#  Diagnostics                                                                  #
# --------------------------------------------------------------------------- #

def reddit_report() -> str:
    lines = []
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    multisub = "+".join(SUBREDDITS)
    for base in REDDIT_HOSTS:
        suffix = "" if base.startswith("https://api.reddit.com") else ".json"
        try:
            resp = requests.get(f"{base}/r/{multisub}/top{suffix}", headers=headers,
                                params={"t": "day", "limit": "5"}, timeout=(15, 40))
            if resp.status_code == 200:
                n = len((resp.json().get("data") or {}).get("children") or [])
                lines.append(f"{base}: HTTP {resp.status_code}, children={n} — OK")
            else:
                lines.append(f"{base}: HTTP {resp.status_code} — BLOCKED/ERROR")
        except Exception as exc:
            lines.append(f"{base}: {exc}")
    try:
        resp = requests.get(ARCTIC_SHIFT,
                            params={"subreddit": SUBREDDITS[0], "after": "24h",
                                    "limit": "5", "sort": "desc",
                                    "sort_type": "created_utc"},
                            timeout=(15, 60))
        if resp.status_code == 200:
            n = len(resp.json().get("data") or [])
            lines.append(f"arctic-shift ({SUBREDDITS[0]}): HTTP 200, posts={n} — OK")
        else:
            lines.append(f"arctic-shift: HTTP {resp.status_code} — ERROR")
    except Exception as exc:
        lines.append(f"arctic-shift: {exc}")
    try:
        resp = requests.get(PULLPUSH,
                            params={"subreddit": SUBREDDITS[0],
                                    "after": str(int(time.time()) - 24 * 3600),
                                    "size": "5", "sort": "desc",
                                    "sort_type": "created_utc"},
                            timeout=(15, 60))
        if resp.status_code == 200:
            n = len(resp.json().get("data") or [])
            lines.append(f"pullpush ({SUBREDDITS[0]}): HTTP 200, posts={n} — OK")
        else:
            lines.append(f"pullpush: HTTP {resp.status_code} — ERROR")
    except Exception as exc:
        lines.append(f"pullpush: {exc}")
    try:
        resp = requests.get(f"https://www.reddit.com/r/{SUBREDDITS[0]}/top.rss",
                            params={"t": "day"},
                            headers={"User-Agent": RSS_UA}, timeout=(15, 60))
        if resp.status_code == 200:
            n = len(_parse_reddit_atom(resp.text, SUBREDDITS[0]))
            lines.append(f"rss ({SUBREDDITS[0]}): HTTP 200, entries={n} — OK")
        else:
            lines.append(f"rss: HTTP {resp.status_code} — ERROR")
    except Exception as exc:
        lines.append(f"rss: {exc}")
    try:
        resp = requests.get(
            GOOGLE_NEWS_RSS,
            params={"q": f"site:reddit.com/r/{SUBREDDITS[0]} when:1d",
                    "hl": "en-US", "gl": "US", "ceid": "US:en"},
            headers={"User-Agent": RSS_UA}, timeout=(15, 60))
        if resp.status_code == 200:
            n = len(_parse_gnews_rss(resp.text, SUBREDDITS[0]))
            lines.append(f"google-news (r/{SUBREDDITS[0]}): HTTP 200, "
                         f"items={n} — OK")
        else:
            lines.append(f"google-news: HTTP {resp.status_code} — ERROR")
    except Exception as exc:
        lines.append(f"google-news: {exc}")
    if REDLISTEN_API_KEY:
        try:
            resp = requests.get(
                f"{REDLISTEN_BASE}/search.json",
                headers={"User-Agent": USER_AGENT,
                         "Authorization": f"Bearer {REDLISTEN_API_KEY}"},
                params={"q": f"subreddit:{SUBREDDITS[0]}", "t": "day",
                        "sort": "top", "limit": "5"}, timeout=(15, 60))
            if resp.status_code == 200:
                n = len((resp.json().get("data") or {}).get("children") or [])
                lines.append(f"redlisten: HTTP 200, children={n} — OK")
            else:
                lines.append(f"redlisten: HTTP {resp.status_code} — ERROR")
        except Exception as exc:
            lines.append(f"redlisten: {exc}")
    else:
        lines.append("redlisten: key not set (optional; free key at "
                     "redlisten.com unlocks live scores and images)")
    lines.append(
        "OAuth credentials: " + ("present" if REDDIT_CLIENT_ID else "not set (optional)")
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
#  Main                                                                         #
# --------------------------------------------------------------------------- #

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Post the day's top Reddit science posts to a Telegram channel."
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="fetch + translate + print, without sending anything")
    parser.add_argument("--force", action="store_true",
                        help="ignore the de-duplication state")
    parser.add_argument("--diag", action="store_true",
                        help="connectivity diagnostics, then exit")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-7s  %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.diag:
        print("=== LLM ===")
        print(provider_report())
        print("=== Reddit ===")
        print(reddit_report())
        return 0

    log.info("Subreddits: %s | top %d | min score %d | mirror window %dh",
             "+".join(SUBREDDITS), POSTS_COUNT, MIN_SCORE, MIRROR_HOURS)

    force = args.force or os.environ.get("FORCE_POST", "").strip().lower() in ("1", "true", "yes", "on")
    state = load_state()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # Daily quota: only POSTS_COUNT posts per UTC day; the backup run merely
    # tops up what a partially failed main run could not send.
    posts_today = int(state.get("posts_today") or 0) if state.get("day") == today else 0
    remaining = POSTS_COUNT - posts_today
    if not force and remaining <= 0:
        log.info("Already posted %d/%d Reddit posts today (%s) — nothing to do.",
                 posts_today, POSTS_COUNT, today)
        return 0

    posted_ids = set(state.get("posted_ids", [])) if not force else set()
    posted_titles = set(state.get("posted_titles", [])) if not force else set()
    if posted_ids:
        log.info("Duplicate protection active: %d ids, %d titles",
                 len(posted_ids), len(posted_titles))

    posts = pick_posts(fetch_reddit_posts(), posted_ids, posted_titles)
    posts = posts[:POSTS_COUNT] if force else posts[:remaining]
    if not posts:
        log.info("No new qualifying Reddit posts today — nothing to do.")
        return 0
    log.info("Selected %d posts (quota %d/%d used): %s", len(posts), posts_today,
             POSTS_COUNT,
             " | ".join(f"[{p['score']}]{p['title'][:35]}…" for p in posts))

    workdir = Path(tempfile.mkdtemp(prefix="reddit_"))
    posted_count = 0
    for index, post in enumerate(posts, 1):
        translation = translate_post(post)
        if not translation:
            # Persian-only policy: untranslatable posts are skipped entirely.
            log.warning("[%d/%d] translation failed — skipping this post",
                        index, len(posts))
            continue
        log.info("[%d/%d] translated: %s", index, len(posts), translation["title_fa"][:60])

        if args.dry_run:
            print("\n" + "=" * 62)
            print(f"REDDIT POST PREVIEW {index}/{len(posts)} (dry run)")
            print("=" * 62)
            print(build_post_text(post, translation))
            print(f"[image: {post['image'] or 'none'}]")
            continue

        image = None
        if post["image"]:
            raw = download_preview(post["image"], workdir)
            if raw:
                image = shrink_for_telegram(raw) or raw

        if image is not None:
            send_media(image, build_caption(post, translation))
        else:
            for chunk in split_text(build_post_text(post, translation)):
                send_message(chunk)
        mark_posted(post["id"], today, post["title"])
        posted_count += 1
        time.sleep(8)  # pacing: qwen's output-token limit needs breathing room

    if args.dry_run:
        print("\n(dry run — nothing was sent, state untouched)")
        return 0

    if posted_count == 0:
        # Nothing could be translated — fail the run so the backup cron run
        # retries (Persian-only policy: we never post untranslated content).
        log.error("No post could be translated — failing so the backup run retries.")
        return 1
    log.info("Posted %d/%d Reddit top posts successfully.", posted_count, len(posts))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        log.error("FAILED: %s", exc)
        sys.exit(1)
