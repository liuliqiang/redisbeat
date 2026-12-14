"""Redis scores and the tick cutoff must use the same Unix clock on every host."""
from datetime import datetime, timedelta, timezone
import unittest
import os
import time
from unittest.mock import Mock, call, patch

from celery import Celery

from redisbeat import RedisScheduler


class TestSchedulerClock(unittest.TestCase):
    def test_score_and_tick_use_unix_time(self):
        app = Celery('tasks')
        with patch('redisbeat.scheduler.StrictRedis.from_url'):
            scheduler = RedisScheduler(app=app, skip_init=True)
        scheduler.rdb.zrangebyscore.return_value = []
        entry = Mock()

        original = os.environ.get('TZ')
        self.addCleanup(self._restore_timezone, original)
        os.environ['TZ'] = 'America/Chicago'
        time.tzset()

        # The same instant in three application timezones. Scores retain
        # whole-second resolution before the scheduler applies its drift.
        for offset in (0, 330, -480):
            with self.subTest(offset=offset):
                zone = timezone(timedelta(minutes=offset))
                now = datetime.fromtimestamp(1700000000.75, zone)
                app.now = Mock(return_value=now)
                entry.schedule.now.return_value = now

                self.assertEqual(scheduler._when(entry, 60), 1700000059.99)
                scheduler.rdb.zrangebyscore.reset_mock()
                scheduler.tick()
                self.assertEqual(
                    scheduler.rdb.zrangebyscore.call_args_list[0],
                    call(scheduler.key, 0, 1700000000.01, withscores=True),
                )

    def test_naive_schedule_clock_uses_host_timezone(self):
        original = os.environ.get('TZ')
        self.addCleanup(self._restore_timezone, original)
        os.environ['TZ'] = 'America/Chicago'
        time.tzset()
        app = Celery('tasks')
        with patch('redisbeat.scheduler.StrictRedis.from_url'):
            scheduler = RedisScheduler(app=app, skip_init=True)
        entry = Mock()
        entry.schedule.now.return_value = datetime(2024, 1, 1, 12, 0)
        self.assertEqual(scheduler._when(entry, 0), 1704132000)

    @staticmethod
    def _restore_timezone(original):
        if original is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = original
        time.tzset()
