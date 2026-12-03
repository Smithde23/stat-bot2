import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import bot


class ExpandedStatsCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cache = patch.object(bot, "_EXPANDED_STATS_CACHE", {})
        self.locks = patch.object(bot, "_EXPANDED_STATS_LOCKS", {})
        self.cache.start()
        self.locks.start()
        self.addCleanup(self.cache.stop)
        self.addCleanup(self.locks.stop)

    async def test_concurrent_lookups_share_fetch_without_sharing_mutable_rows(self):
        read = AsyncMock(return_value=[{"PLAYER": "Example", "PTS": "12"}])
        with patch.object(bot, "_read_expanded_stats", read):
            first, second = await asyncio.gather(
                bot.expanded_stats("Advanced"), bot.expanded_stats("Advanced")
            )
            first[0]["PTS"] = "0"
            self.assertEqual(second[0]["PTS"], "12")
            self.assertEqual((await bot.expanded_stats("Advanced"))[0]["PTS"], "12")
            read.assert_awaited_once_with("Advanced")
            await bot.expanded_stats("Stats+")
            self.assertEqual(read.await_count, 2)

    async def test_expired_rows_and_failures_are_not_served(self):
        read = AsyncMock(side_effect=[RuntimeError("unavailable"), [{"PTS": "13"}]])
        bot._EXPANDED_STATS_CACHE["Advanced"] = (
            bot.time.monotonic() - bot._EXPANDED_STATS_TTL - 1, [{"PTS": "12"}]
        )
        with patch.object(bot, "_read_expanded_stats", read):
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                await bot.expanded_stats("Advanced")
            self.assertEqual(await bot.expanded_stats("Advanced"), [{"PTS": "13"}])
            self.assertEqual(read.await_count, 2)
