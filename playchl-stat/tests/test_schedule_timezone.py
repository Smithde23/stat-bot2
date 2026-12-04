from datetime import datetime, timezone
import unittest

import bot


class ScheduleTimezoneTests(unittest.TestCase):
    now = datetime(2026, 12, 4, 15, tzinfo=timezone.utc)

    def parse(self, text, now=None):
        return bot.parse_schedule_card(text, now=now or self.now)

    def test_published_card_converts_both_date_and_time(self):
        row = self.parse("Dec 5\n1:00 AM UTC\nWSH Away\nvs\nMIN Home\nSched")
        self.assertEqual((row["DATE"], row["TIME"]), ("2026-12-04", "8:00 PM ET"))
        self.assertIn("Dec 4 8:00 PM ET | WSH @ MIN", bot.schedule_lines([row], "WSH")[1])

    def test_elapsed_slot_and_postponed_do_not_displace_next_game(self):
        now = datetime(2026, 12, 5, 1, 10, tzinfo=timezone.utc)
        elapsed = self.parse("Dec 5 1:00 AM UTC WSH Away vs MIN Home Sched", now)
        next_game = self.parse("Dec 5 1:35 AM UTC MIN Away vs WSH Home Sched", now)
        later = self.parse("Dec 5 2:10 AM UTC WSH Away vs MIN Home Sched", now)
        postponed = dict(later, STATUS="Postponed")
        self.assertEqual(bot.upcoming([later, elapsed, postponed, next_game], now=now), [next_game, later])

    def test_year_boundary_and_summer_time(self):
        new_year = datetime(2026, 12, 31, 20, tzinfo=timezone.utc)
        row = self.parse("Jan 1 1:00 AM UTC BUF Away vs WSH Home Sched", new_year)
        self.assertEqual((row["DATE"], row["TIME"]), ("2026-12-31", "8:00 PM ET"))
        summer = self.parse("Aug 5, 2026 12:00 AM UTC WSH Away vs BUF Home Final")
        self.assertEqual((summer["DATE"], summer["TIME"]), ("2026-08-04", "8:00 PM ET"))

    def test_explicit_eastern_stays_eastern_and_unknown_zone_is_not_guessed(self):
        eastern = self.parse("Dec 4 8:00 PM EST WSH Away vs MIN Home Sched")
        unknown = self.parse("Dec 4 8:00 PM WSH Away vs MIN Home Sched")
        self.assertEqual(eastern["START_AT"], "2026-12-05T01:00:00+00:00")
        self.assertEqual(unknown["TIME"], "Time zone unverified")
        self.assertEqual(bot.upcoming([unknown], now=self.now), [])
