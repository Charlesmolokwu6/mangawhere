import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch

from server import keepalive


class KeepAliveTests(unittest.TestCase):
    def tearDown(self):
        keepalive._task = None

    def test_target_is_empty_off_render(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RENDER_EXTERNAL_URL", None)
            self.assertEqual(keepalive._target(), "")

    def test_target_points_at_own_config_url(self):
        with patch.dict(os.environ, {"RENDER_EXTERNAL_URL": "https://x.onrender.com/"}):
            self.assertEqual(keepalive._target(), "https://x.onrender.com/api/config")

    def test_start_is_a_no_op_off_render(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RENDER_EXTERNAL_URL", None)
            keepalive.start()
            self.assertIsNone(keepalive._task)

    def test_start_is_a_no_op_when_disabled(self):
        with patch.dict(os.environ, {"RENDER_EXTERNAL_URL": "https://x.onrender.com",
                                     "KEEPALIVE_DISABLED": "1"}):
            keepalive.start()
            self.assertIsNone(keepalive._task)

    def test_loop_pings_its_own_url_then_stops(self):
        get = AsyncMock()
        fake_client = AsyncMock()
        fake_client.__aenter__.return_value.get = get

        async def scenario():
            with patch.dict(os.environ, {"RENDER_EXTERNAL_URL": "https://x.onrender.com"}),\
                 patch.object(keepalive, "_EVERY", 0.01),\
                 patch.object(keepalive.httpx, "AsyncClient", return_value=fake_client):
                keepalive.start()
                self.assertIsNotNone(keepalive._task)
                await asyncio.sleep(0.05)      # let it tick a few times
                await keepalive.stop()

        asyncio.run(scenario())
        self.assertIsNone(keepalive._task)
        self.assertGreaterEqual(get.await_count, 1)
        self.assertTrue(get.await_args.args[0].endswith("/api/config"))


if __name__ == "__main__":
    unittest.main()
