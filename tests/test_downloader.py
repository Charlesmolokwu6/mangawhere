import asyncio
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from server import downloader


def fake_scrapers(find=None, series=None, detect=None):
    """A stand-in `scrapers` package (+ scrapers.core) so resolve() can run
    without importing the real, dependency-heavy scrapers."""
    pkg = types.ModuleType("scrapers")
    core = types.ModuleType("scrapers.core")
    pkg.find_best_source = find or AsyncMock(return_value=None)
    pkg.scrape_series = series or AsyncMock(return_value={})
    pkg.scrape_chapter = AsyncMock(return_value={"images": []})
    core._detect_domain = detect or (lambda url: "unknown")
    pkg.core = core
    return {"scrapers": pkg, "scrapers.core": core}


class PureHelpersTests(unittest.TestCase):
    def test_first_url_pulls_the_link_out_of_surrounding_text(self):
        self.assertEqual(downloader._first_url("look: https://x.com/a/b)"),
                         "https://x.com/a/b")
        self.assertIsNone(downloader._first_url("just a title"))

    def test_title_from_slug_is_readable_and_drops_chapter_tails(self):
        self.assertEqual(downloader._title_from_slug(
            "https://ww3.mangafreak.me/Manga/One_Piece"), "One Piece")
        self.assertEqual(downloader._title_from_slug(
            "https://comizy.io/solo-leveling/chapter-5"), "Solo Leveling")

    def test_anilist_id_from_both_mangawhere_link_shapes(self):
        self.assertEqual(downloader._anilist_id_from_mangawhere(
            "https://charlesmolokwu6.github.io/mangawhere/?m=al-12345"), 12345)
        self.assertEqual(downloader._anilist_id_from_mangawhere(
            "https://mangawhere.com/manga/999/solo-leveling"), 999)
        self.assertIsNone(downloader._anilist_id_from_mangawhere(
            "https://mangawhere.com/"))


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.chapters = [{"number": float(i), "url": "u%d" % i} for i in range(1, 21)]

    def test_parse_range_reads_ranges_and_single_numbers(self):
        self.assertEqual(downloader.parse_range("1-5"), (1, 5))
        self.assertEqual(downloader.parse_range("1 to 7"), (1, 7))
        self.assertEqual(downloader.parse_range(" 3 – 7 "), (3, 7))
        self.assertEqual(downloader.parse_range("8 to 2"), (2, 8))   # normalised
        self.assertEqual(downloader.parse_range("5"), (1, 5))        # single = first 5
        self.assertIsNone(downloader.parse_range("Solo Leveling"))
        self.assertIsNone(downloader.parse_range("one piece 5"))
        self.assertIsNone(downloader.parse_range(""))

    def test_select_range_by_chapter_number(self):
        chs = [{"number": float(i), "url": "u%d" % i} for i in range(0, 11)]
        got = downloader.select_range(chs, 1, 5)
        self.assertEqual([c["number"] for c in got], [1.0, 2.0, 3.0, 4.0, 5.0])

    def test_select_range_falls_back_to_position_when_numbers_dont_fit(self):
        chs = [{"number": None, "url": "a"}, {"number": None, "url": "b"},
               {"number": None, "url": "c"}]
        got = downloader.select_range(chs, 1, 2)
        self.assertEqual([c["url"] for c in got], ["a", "b"])

    def test_latest_takes_the_newest_n_in_reading_order(self):
        got = downloader.select_chapters(self.chapters, "latest", 3)
        self.assertEqual([c["number"] for c in got], [18.0, 19.0, 20.0])

    def test_first_takes_the_oldest_n(self):
        got = downloader.select_chapters(self.chapters, "first", 2)
        self.assertEqual([c["number"] for c in got], [1.0, 2.0])

    def test_all_returns_every_chapter_sorted(self):
        shuffled = list(reversed(self.chapters))
        got = downloader.select_chapters(shuffled, "all", 0)
        self.assertEqual(len(got), 20)
        self.assertEqual(got[0]["number"], 1.0)

    def test_latest_clamps_when_asked_for_more_than_exist(self):
        got = downloader.select_chapters(self.chapters[:2], "latest", 10)
        self.assertEqual(len(got), 2)

    def test_keyboard_hides_counts_bigger_than_the_series_and_always_has_all(self):
        kb = downloader.selection_keyboard(7)
        datas = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        self.assertIn("dl:latest:1", datas)
        self.assertIn("dl:latest:5", datas)
        self.assertNotIn("dl:latest:10", datas)   # only 7 chapters
        self.assertNotIn("dl:latest:20", datas)
        self.assertIn("dl:all:0", datas)


class ResolveTests(unittest.TestCase):
    def test_a_title_searches_every_source_and_keeps_the_name(self):
        find = AsyncMock(return_value={"domain": "comizy", "series_url": "s",
                                       "chapters": [{"number": 1.0, "url": "u"}]})
        with patch.dict(sys.modules, fake_scrapers(find=find)):
            job = asyncio.run(downloader.resolve("Solo Leveling"))
        self.assertEqual(job["title"], "Solo Leveling")
        self.assertEqual(job["domain"], "comizy")
        find.assert_awaited_once()

    def test_a_source_link_is_listed_directly(self):
        series = AsyncMock(return_value={"domain": "mangadex", "series_url": "S",
                                         "chapters": [{"number": 1.0, "url": "u"}]})
        mods = fake_scrapers(series=series, detect=lambda url: "mangadex")
        with patch.dict(sys.modules, mods):
            job = asyncio.run(downloader.resolve("https://mangadex.org/title/abc/one-piece"))
        self.assertEqual(job["domain"], "mangadex")
        self.assertTrue(job["chapters"])
        series.assert_awaited_once()

    def test_a_mangawhere_link_resolves_through_anilist_to_a_title(self):
        find = AsyncMock(return_value={"domain": "comizy", "series_url": "s",
                                       "chapters": [{"number": 2.0, "url": "u"}]})
        fake_tp = types.ModuleType("server.title_pages")
        fake_tp.fetch_media = AsyncMock(return_value={"id": 42, "title": {"english": "Omniscient Reader"}})
        fake_tp.title_of = lambda m: "Omniscient Reader"
        with patch.dict(sys.modules, {**fake_scrapers(find=find),
                                      "server.title_pages": fake_tp}):
            job = asyncio.run(downloader.resolve(
                "https://charlesmolokwu6.github.io/mangawhere/?m=al-42"))
        self.assertEqual(job["title"], "Omniscient Reader")
        fake_tp.fetch_media.assert_awaited_once_with(42)

    def test_nothing_found_returns_none(self):
        with patch.dict(sys.modules, fake_scrapers()):
            self.assertIsNone(asyncio.run(downloader.resolve("zzzz no such manga")))


class RunJobTests(unittest.TestCase):
    def test_sends_a_pdf_per_chapter_then_a_summary(self):
        job = {"title": "Test Manga",
               "chapters": [{"number": float(i), "url": "u%d" % i} for i in range(1, 6)]}
        msgs, docs = [], []

        async def send_message(t): msgs.append(t)
        async def send_document(f, d, c): docs.append((f, c))

        with patch.object(downloader, "build_chapter_pdf",
                          AsyncMock(return_value=("Ch.pdf", b"%PDF-data"))):
            asyncio.run(downloader.run_job(job, "latest", 3, send_message, send_document))

        self.assertEqual(len(docs), 3)                      # 3 chapters -> 3 PDFs
        self.assertTrue(docs[0][0].startswith("Test Manga"))
        self.assertIn("Done", msgs[-1])
        self.assertIn("sent 3 of 3", msgs[-1])

    def test_a_chapter_with_no_pages_is_skipped_not_fatal(self):
        job = {"title": "M", "chapters": [{"number": 1.0, "url": "a"},
                                          {"number": 2.0, "url": "b"}]}
        msgs, docs = [], []

        async def send_message(t): msgs.append(t)
        async def send_document(f, d, c): docs.append(f)

        async def flaky(ch):
            return ("Ch.pdf", b"x") if ch["number"] == 1.0 else None

        with patch.object(downloader, "build_chapter_pdf", side_effect=flaky):
            asyncio.run(downloader.run_job(job, "all", 0, send_message, send_document))

        self.assertEqual(len(docs), 1)
        self.assertTrue(any("skipped" in m for m in msgs))
        self.assertIn("sent 1 of 2", msgs[-1])


class KeepAwakeTests(unittest.TestCase):
    def test_no_op_off_render(self):
        # Without RENDER_EXTERNAL_URL (local / tests) it must return at once and
        # make no HTTP call.
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RENDER_EXTERNAL_URL", None)
            with patch.object(downloader.httpx, "AsyncClient") as client:
                asyncio.run(downloader._keep_awake(asyncio.Event()))
                client.assert_not_called()

    def test_pings_its_own_url_until_stopped(self):
        get = AsyncMock()
        fake_client = AsyncMock()
        fake_client.__aenter__.return_value.get = get

        async def scenario():
            stop = asyncio.Event()
            with patch.dict(os.environ,
                            {"RENDER_EXTERNAL_URL": "https://x.onrender.com"}),\
                 patch.object(downloader, "_KEEPALIVE_EVERY", 0.01),\
                 patch.object(downloader.httpx, "AsyncClient", return_value=fake_client):
                task = asyncio.ensure_future(downloader._keep_awake(stop))
                await asyncio.sleep(0.05)      # let it ping a few times
                stop.set()
                await task

        asyncio.run(scenario())
        self.assertGreaterEqual(get.await_count, 1)
        self.assertTrue(get.await_args.args[0].endswith("/api/config"))


class BotRoutingTests(unittest.TestCase):
    def setUp(self):
        from server import db
        self._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._tmp.close()
        db.DB_PATH = Path(self._tmp.name)
        db.init_db()

    def tearDown(self):
        Path(self._tmp.name).unlink(missing_ok=True)

    def test_pasting_a_title_offers_a_chapter_count_and_buttons(self):
        from server import adcontrol
        job = {"title": "Solo Leveling", "domain": "comizy",
               "chapters": [{"number": float(i), "url": "u"} for i in range(1, 11)]}
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_ADMIN_ID": "42"}), \
                patch.object(adcontrol, "_tg", AsyncMock()) as tg, \
                patch.object(adcontrol.downloader, "resolve", AsyncMock(return_value=job)):
            asyncio.run(adcontrol.handle_update(
                {"message": {"from": {"id": 42}, "text": "Solo Leveling"}}))
        texts = [c.args[1].get("text", "") for c in tg.await_args_list]
        self.assertTrue(any("Found 10 chapters" in t for t in texts))
        markups = [c.args[1].get("reply_markup") for c in tg.await_args_list]
        self.assertTrue(any(m and "inline_keyboard" in m for m in markups))

    def test_a_download_button_starts_the_job_in_the_background(self):
        from server import adcontrol
        job = {"title": "M", "domain": "comizy",
               "chapters": [{"number": float(i), "url": "u"} for i in range(1, 6)]}
        adcontrol._save_dljob(42, job)

        async def scenario():
            with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_ADMIN_ID": "42"}), \
                    patch.object(adcontrol, "_tg", AsyncMock()), \
                    patch.object(adcontrol.downloader, "run_job", AsyncMock()) as rj:
                await adcontrol.handle_update({"callback_query": {
                    "id": "c1", "from": {"id": 42}, "data": "dl:latest:5",
                    "message": {"message_id": 7, "chat": {"id": 42}}}})
                await asyncio.sleep(0)   # let the scheduled task run
                rj.assert_awaited_once()

        asyncio.run(scenario())

    def test_typing_a_range_downloads_that_range(self):
        from server import adcontrol
        job = {"title": "ASURA", "domain": "comizy",
               "chapters": [{"number": float(i), "url": "u%d" % i} for i in range(0, 86)]}
        adcontrol._save_dljob(42, job)

        async def scenario():
            with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_ADMIN_ID": "42"}), \
                    patch.object(adcontrol, "_tg", AsyncMock()), \
                    patch.object(adcontrol.downloader, "run_job", AsyncMock()) as rj:
                await adcontrol.handle_update(
                    {"message": {"from": {"id": 42}, "text": "1 to 5"}})
                await asyncio.sleep(0)
                rj.assert_awaited_once()
                # run_job(job, kind, n, send_message, send_document, lo, hi)
                args = rj.await_args.args
                self.assertEqual(args[1], "range")
                self.assertEqual((args[5], args[6]), (1, 5))

        asyncio.run(scenario())

    def test_a_range_with_no_resolved_series_is_treated_as_a_search(self):
        from server import adcontrol
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_ADMIN_ID": "42"}), \
                patch.object(adcontrol, "_tg", AsyncMock()), \
                patch.object(adcontrol.downloader, "resolve", AsyncMock(return_value=None)) as resolve:
            asyncio.run(adcontrol.handle_update(
                {"message": {"from": {"id": 42}, "text": "1 to 5"}}))
            resolve.assert_awaited_once()   # fell through to a normal search

    def test_a_non_admin_cannot_download(self):
        from server import adcontrol
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_ADMIN_ID": "42"}), \
                patch.object(adcontrol, "_tg", AsyncMock()) as tg, \
                patch.object(adcontrol.downloader, "resolve", AsyncMock()) as resolve:
            asyncio.run(adcontrol.handle_update(
                {"message": {"from": {"id": 9999}, "text": "Solo Leveling"}}))
        resolve.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
