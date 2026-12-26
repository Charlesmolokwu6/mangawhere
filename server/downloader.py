"""The owner's personal "download a manga" tool, served from the same Telegram
bot as the ad controls.

Paste a title, a source-site link, or a MangaWhere share link to the bot. It
finds the series across the same sources the reader uses, tells you how many
chapters are available, and — once you pick how many — sends each chapter back
as a PDF document in the chat. Admin-only: the bot's gate in adcontrol.py has
already checked the sender before any of this runs.

Kept apart from adcontrol.py on purpose: this module knows nothing about
Telegram. It resolves and builds, and the caller passes in two async callbacks,
`send_message(text)` and `send_document(filename, data, caption)`, so the bot
owns every network call to Telegram and this stays easy to test.
"""
import asyncio
import io
import os
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import httpx

# scrapers (which pulls in yt-dlp, whisper, …), server.title_pages and Pillow are
# imported lazily inside the functions that need them, so importing this module —
# and adcontrol.py with it — stays cheap and easy to test.

_UA =("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
_MAX_WIDTH = 1200          # downscale wide pages so each chapter PDF stays small
_JPEG_QUALITY = 78
_IMG_TIMEOUT = 40.0
# Some CDNs serve images only with the right Referer (they check it to stop
# hotlinking). Send the site's own origin for those.
_REFERER_OVERRIDES = {"cmzcdn.org": "https://comizy.io/"}


# ---- resolving a title / link to a series + its chapter list ----------------

def _first_url(text: str) -> Optional[str]:
    match = re.search(r"https?://\S+", text or "")
    return match.group(0).rstrip(").,>\"'") if match else None


def _title_from_slug(url: str) -> str:
    """A readable title guessed from a link's path, for display and as a search
    term when a link can't be listed directly. When the last segment is a
    chapter marker (…/solo-leveling/chapter-5), the title is the one before it."""
    parts = [p for p in urlparse(url).path.split("/") if p]
    if not parts:
        return "Manga"
    seg = parts[-1]
    if re.match(r"(chapter|chap|ch)[-_.]?\d|read\d", seg, re.I) and len(parts) >= 2:
        seg = parts[-2]
    seg = re.sub(r"\.(html?|php)$", "", seg, flags=re.I)
    seg = re.sub(r"[-_]+", " ", seg).strip()
    seg = re.sub(r"\b(chapter|chap|ch|read\d*)\b.*$", "", seg, flags=re.I).strip()
    return seg.title() or "Manga"


def _anilist_id_from_mangawhere(url: str) -> Optional[int]:
    """The AniList id out of a MangaWhere share link: ?m=al-12345 (the app on
    GitHub Pages) or /manga/12345[/slug] (the title page)."""
    parsed = urlparse(url)
    values = parse_qs(parsed.query).get("m", [])
    if values:
        match = re.match(r"al-(\d+)", values[0])
        if match:
            return int(match.group(1))
    match = re.search(r"/manga/(\d+)", parsed.path)
    if match:
        return int(match.group(1))
    return None


async def _from_anilist_id(alid: int) -> Optional[Dict[str, Any]]:
    from scrapers import find_best_source
    from server import title_pages
    media = await title_pages.fetch_media(alid)
    if not media:
        return None
    title = title_pages.title_of(media)
    found = await find_best_source(title)
    if found:
        found["title"] = title
    return found


async def resolve(query: str) -> Optional[Dict[str, Any]]:
    """Turn a title or link into {title, domain, series_url, chapters:[...]}.

    A MangaWhere link resolves through its AniList id to a title, then searches
    every source; a known source-site link is listed directly; anything else is
    treated as a title and searched. Returns None when nothing readable turns up.
    """
    from scrapers import find_best_source, scrape_series
    from scrapers.core import _detect_domain

    query = (query or "").strip()
    if not query:
        return None

    url = _first_url(query)
    if url:
        host = (urlparse(url).hostname or "").lower()

        alid = _anilist_id_from_mangawhere(url)
        if alid is not None:
            return await _from_anilist_id(alid)
        if "mangawhere" in host or host.endswith("github.io"):
            # Our own link but no id we can read — nothing to go on.
            return None

        if _detect_domain(url) != "unknown":
            try:
                series = await scrape_series(url)
            except Exception as exc:
                print(f"[downloader] series scrape failed ({exc})")
                series = {}
            chapters = series.get("chapters") or []
            if chapters:
                return {"title": _title_from_slug(url), "domain": series.get("domain", "?"),
                        "series_url": series.get("series_url", url), "chapters": chapters}
            # A chapter link, or a page we can't list: fall back to its slug.
            found = await find_best_source(_title_from_slug(url))
            if found:
                found.setdefault("title", _title_from_slug(url))
            return found
        return None

    found = await find_best_source(query)
    if found:
        found.setdefault("title", query)
    return found


# ---- picking which chapters, and the Telegram button layout -----------------

def select_chapters(chapters: List[Dict[str, Any]], kind: str, n: int) -> List[Dict[str, Any]]:
    """`kind` is 'all', 'first' or 'latest'; `n` the count for the last two.
    Chapters are returned oldest-first so they arrive in reading order."""
    ordered = sorted(chapters, key=lambda c: c.get("number") or 0)
    if kind == "all":
        return ordered
    n = max(1, n)
    if kind == "first":
        return ordered[:n]
    return ordered[-n:]


def _chapter_num(c: Dict[str, Any]) -> Optional[float]:
    n = c.get("number")
    return float(n) if isinstance(n, (int, float)) else None


def parse_range(text: str) -> Optional[Tuple[int, int]]:
    """A typed amount: '1-5', '1 to 7', '3 – 7', or a single '5' (= 1 to 5).
    Returns (lo, hi) with lo <= hi, or None when the text isn't a range."""
    t = (text or "").strip().lower().replace("\u2013", "-").replace("\u2014", "-")
    m = re.match(r"^(\d+)\s*(?:-|to|\.\.+|,)\s*(\d+)$", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        return (min(a, b), max(a, b))
    m = re.match(r"^(\d+)$", t)
    if m:
        return (1, int(m.group(1)))
    return None


def select_range(chapters: List[Dict[str, Any]], lo: int, hi: int) -> List[Dict[str, Any]]:
    """Chapters whose number falls in [lo, hi], oldest-first. If the series'
    numbering doesn't line up (gaps, decimals, no numbers), fall back to the
    lo-th..hi-th chapters by position so a range always returns something."""
    ordered = sorted(chapters, key=lambda c: c.get("number") or 0)
    by_number = [c for c in ordered
                 if _chapter_num(c) is not None and lo <= _chapter_num(c) <= hi]
    if by_number:
        return by_number
    return ordered[max(0, lo - 1):hi]


def selection_keyboard(n_chapters: int) -> Dict[str, Any]:
    """Amount buttons, only offering counts the series actually has."""
    presets = [("Latest 1", "dl:latest:1"), ("Latest 5", "dl:latest:5"),
               ("Latest 10", "dl:latest:10"), ("Latest 20", "dl:latest:20"),
               ("First 10", "dl:first:10")]
    buttons = []
    for label, data in presets:
        _, kind, raw = data.split(":")
        if int(raw) > n_chapters:
            continue
        buttons.append({"text": label, "callback_data": data})
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([{"text": "⬇ All %d" % n_chapters, "callback_data": "dl:all:0"}])
    return {"inline_keyboard": rows}


# ---- fetching pages and building the PDF ------------------------------------

def _referer_for(img_url: str, chapter_url: str) -> str:
    host = (urlparse(img_url).hostname or "").lower()
    for cdn, ref in _REFERER_OVERRIDES.items():
        if host.endswith(cdn):
            return ref
    parsed = urlparse(chapter_url)
    return f"{parsed.scheme}://{parsed.hostname}/"


async def _fetch_image(client: httpx.AsyncClient, url: str, referer: str) -> Optional[bytes]:
    try:
        resp = await client.get(url, headers={"User-Agent": _UA, "Referer": referer},
                                timeout=_IMG_TIMEOUT)
        resp.raise_for_status()
        return resp.content
    except Exception as exc:
        print(f"[downloader] image fetch failed {url}: {exc}")
        return None


def _page_image(data: bytes):
    from PIL import Image
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
    except Exception:
        return None
    if im.mode != "RGB":
        im = im.convert("RGB")
    if im.width > _MAX_WIDTH:
        im = im.resize((_MAX_WIDTH, round(im.height * _MAX_WIDTH / im.width)))
    return im


def _chapter_number(chapter: Dict[str, Any]) -> str:
    num = chapter.get("number")
    return ("%g" % num) if isinstance(num, (int, float)) else str(num or "?")


async def build_chapter_pdf(chapter: Dict[str, Any]) -> Optional[Tuple[str, bytes]]:
    """Download a chapter's pages and return (filename, pdf_bytes), or None if
    the chapter has no readable pages."""
    from scrapers import scrape_chapter
    try:
        payload = await scrape_chapter(chapter["url"])
    except Exception as exc:
        print(f"[downloader] chapter scrape failed ({exc})")
        return None
    images = payload.get("images") or []
    if not images:
        return None

    pages = []
    async with httpx.AsyncClient(follow_redirects=True) as client:
        for url in images:
            data = await _fetch_image(client, url, _referer_for(url, chapter["url"]))
            if not data:
                continue
            page = _page_image(data)
            if page is not None:
                pages.append(page)
    if not pages:
        return None

    buf = io.BytesIO()
    pages[0].save(buf, format="PDF", save_all=True, append_images=pages[1:],
                  resolution=96.0, quality=_JPEG_QUALITY)
    return "Ch %s.pdf" % _chapter_number(chapter), buf.getvalue()


# ---- keeping the server awake for the length of a job -----------------------

# A download runs in the background after the webhook has already returned, so
# it generates no inbound web traffic of its own. On Render's free plan the
# service sleeps after ~15 minutes without an inbound request, which would kill
# the job mid-run. While a job is working we therefore ping our own public URL
# every few minutes, which counts as inbound traffic and resets that idle timer.
# A no-op off Render (RENDER_EXTERNAL_URL is unset locally and under tests).
_KEEPALIVE_EVERY = 240.0   # seconds; comfortably inside the ~15-minute idle window


async def _keep_awake(stop: "asyncio.Event") -> None:
    base = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    if not base:
        return
    url = base + "/api/config"
    async with httpx.AsyncClient() as client:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=_KEEPALIVE_EVERY)
                return   # stop was set — job finished
            except asyncio.TimeoutError:
                pass     # time to ping again
            try:
                await client.get(url, timeout=20.0)
            except Exception as exc:
                print(f"[downloader] keep-awake ping failed: {exc}")


# ---- the job: build each chosen chapter and hand it to the caller -----------

SendMessage = Callable[[str], Awaitable[None]]
SendDocument = Callable[[str, bytes, str], Awaitable[None]]


async def run_job(job: Dict[str, Any], kind: str, n: int,
                  send_message: SendMessage, send_document: SendDocument,
                  lo: int = 0, hi: int = 0) -> None:
    title = job.get("title") or "this manga"
    chapters = job.get("chapters") or []
    if kind == "range":
        chosen = select_range(chapters, lo, hi)
    else:
        chosen = select_chapters(chapters, kind, n)
    total = len(chosen)
    if not total:
        await send_message("Nothing to download.")
        return
    safe = (re.sub(r'[^\w.\- ]+', '', title)[:60].strip() or "Manga")
    await send_message(
        "Downloading %d chapter%s of \u201c%s\u201d. I'll send each one as a PDF "
        "— give it a moment." % (total, "" if total == 1 else "s", title))

    # Keep the (free-plan) server awake until the job is done, so it isn't put
    # to sleep mid-run and the download killed.
    stop = asyncio.Event()
    keeper = asyncio.ensure_future(_keep_awake(stop))

    sent = 0
    try:
        for chapter in chosen:
            number = _chapter_number(chapter)
            try:
                built = await build_chapter_pdf(chapter)
            except Exception as exc:
                print(f"[downloader] chapter {number} failed: {exc}")
                built = None
            if not built:
                await send_message("Chapter %s — couldn't get the pages, skipped." % number)
                continue
            fname, data = built
            await send_document("%s - %s" % (safe, fname), data,
                                "%s — Chapter %s" % (title, number))
            sent += 1
    finally:
        stop.set()
        keeper.cancel()

    await send_message("Done — sent %d of %d chapter%s of \u201c%s\u201d."
                       % (sent, total, "" if total == 1 else "s", title))
