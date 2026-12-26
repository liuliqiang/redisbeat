"""Schedule scores and the tick cutoff must use the same clock."""
from datetime import datetime, timedelta, timezone
import os
import time
import unittest
from unittest.mock import Mock, call, patch

from celery import Celery
from redis import StrictRedis

from redisbeat import RedisScheduler


class TestSchedulerClock(unittest.TestCase):
    key = 'redisbeat:test:clock-schedule'
    marker = key + ':clock'

    def setUp(self):
        self.addCleanup(time.tzset)
        tz = patch.dict(os.environ, TZ='America/Chicago')
        tz.start()
        self.addCleanup(tz.stop)
        time.tzset()

        self.app = Celery('tasks')
        url = os.environ.get('REDIS_URL', 'redis://localhost:6379')
        self.app.conf.update(CELERY_REDIS_SCHEDULER_URL=url,
                             CELERY_REDIS_SCHEDULER_KEY=self.key,
                             CELERYBEAT_SCHEDULE={})
        self.rdb = StrictRedis.from_url(url)
        self.rdb.delete(self.key, self.marker)
        self.addCleanup(self.rdb.delete, self.key, self.marker)
        self.now = datetime.fromtimestamp(1700000000.75, timezone.utc)
        clock = patch.object(Celery, 'now', return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def _scores(self):
        return [score for _, score in self.rdb.zrange(self.key, 0, -1, withscores=True)]

    def test_switch_rescores_entries_and_add_follows_the_marker(self):
        writer = RedisScheduler(app=self.app, skip_init=True)
        task = dict(task='tasks.add', schedule=timedelta(seconds=60))
        writer.add(name='dynamic', **task)
        local = time.mktime(self.now.timetuple()) + 59.99
        self.assertNotEqual(local, 1700000059.99)
        self.assertEqual(self._scores(), [local])

        self.app.conf.update(CELERY_REDIS_SCHEDULER_SCORE_CLOCK='unix',
                             CELERYBEAT_SCHEDULE={'static': task})
        beat = RedisScheduler(app=self.app)
        self.assertEqual(self.rdb.get(self.marker), b'unix')
        self.assertEqual(self._scores(), [1700000059.99] * 2)

        self.app.conf.CELERY_REDIS_SCHEDULER_SCORE_CLOCK = None
        with patch.object(writer.rdb, 'get', wraps=writer.rdb.get) as get:
            writer.add(name='another', **task)
            get.assert_called_once_with(self.marker)
        RedisScheduler(app=self.app)  # an unconfigured beat leaves the switch alone
        self.assertEqual(self.rdb.get(self.marker), b'unix')
        self.assertEqual(self._scores(), [1700000059.99] * 3)

        self.app.conf.CELERY_REDIS_SCHEDULER_SCORE_CLOCK = 'local'
        RedisScheduler(app=self.app)
        self.assertIsNone(self.rdb.get(self.marker))
        self.app.conf.CELERY_REDIS_SCHEDULER_SCORE_CLOCK = 'unix'
        beat.add(name='stale', **task)
        self.assertEqual(self._scores(), [local] * 4)

    def test_unknown_clock_leaves_the_marker_alone(self):
        self.rdb.set(self.marker, 'unix')
        self.app.conf.CELERY_REDIS_SCHEDULER_SCORE_CLOCK = 'typo'
        with self.assertRaisesRegex(ValueError, 'CELERY_REDIS_SCHEDULER_SCORE_CLOCK'):
            RedisScheduler(app=self.app)
        self.assertEqual(self.rdb.get(self.marker), b'unix')

    def test_skip_init_only_follows_the_marker(self):
        self.app.conf.CELERY_REDIS_SCHEDULER_SCORE_CLOCK = 'unix'
        with self.assertLogs('redisbeat.scheduler', 'WARNING'):
            RedisScheduler(app=self.app, skip_init=True)
        self.assertIsNone(self.rdb.get(self.marker))
        self.rdb.set(self.marker, 'unix')
        self.app.conf.CELERY_REDIS_SCHEDULER_SCORE_CLOCK = 'local'
        with self.assertLogs('redisbeat.scheduler', 'WARNING'):
            scheduler = RedisScheduler(app=self.app, skip_init=True)
        self.assertEqual(self.rdb.get(self.marker), b'unix')
        scheduler._remove_db()
        self.assertIsNone(self.rdb.get(self.marker))

    def test_tick_uses_one_clock_for_cutoff_and_rescheduling(self):
        scheduler = RedisScheduler(app=self.app, skip_init=True)
        for unix in (False, True):
            with self.subTest(unix=unix):
                if unix:
                    self.rdb.set(self.marker, 'unix')
                now = 1700000000 if unix else time.mktime(self.now.timetuple())
                self.app.now.return_value = self.now - timedelta(seconds=60)
                for name in ('one', 'two'):
                    scheduler.add(name=name, task='tasks.add', schedule=60)
                self.app.now.return_value = self.now
                self.assertEqual(self._scores(), [now - 0.01] * 2)
                with patch.object(scheduler.rdb, 'get', wraps=scheduler.rdb.get) as get, \
                        patch.object(scheduler, 'apply_async') as send:
                    scheduler.tick()
                    get.assert_called_once_with(self.marker)
                    self.assertEqual(send.call_count, 2)
                self.assertEqual(self._scores(), [now + 59.99] * 2)
                self.rdb.delete(self.key)

    def test_unix_scores_and_tick_across_timezones(self):
        scheduler = RedisScheduler(app=self.app, skip_init=True)
        self.rdb.set(self.marker, 'unix')
        entry = Mock()
        entry.schedule.nowfun = None
        for offset in (0, 330, -480, None):
            with self.subTest(offset=offset):
                if offset is None:  # Celery 3.1 app.now() with UTC enabled
                    now = self.now.replace(tzinfo=None)
                else:
                    now = self.now.astimezone(timezone(timedelta(minutes=offset)))
                self.app.now.return_value = entry.schedule.now.return_value = now
                self.assertEqual(scheduler._when(entry, 60), 1700000059.99)
                with patch.object(scheduler.rdb, 'zrangebyscore', return_value=[]) as due:
                    scheduler.tick()
                    self.assertEqual(due.call_args_list[0],
                                     call(self.key, 0, 1700000000.01, withscores=True))

    def test_naive_custom_clock_and_utc_disabled_are_local(self):
        scheduler = RedisScheduler(app=self.app, skip_init=True)
        self.rdb.set(self.marker, 'unix')
        entry = Mock()
        entry.schedule.nowfun = datetime.now
        entry.schedule.now.return_value = datetime(2024, 1, 1, 12, 0)
        self.assertEqual(scheduler._when(entry, 0), 1704132000)
        self.app.conf.CELERY_ENABLE_UTC = False
        entry.schedule.nowfun = None
        self.assertEqual(scheduler._when(entry, 0), 1704132000)
