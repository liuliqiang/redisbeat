#!/usr/bin/env python
# encoding: utf-8
"""remove() racing beat's own rescheduling (tick() and setup_schedule()).

These tests require a live Redis at ``$REDIS_URL`` (default
``redis://localhost:6379``). Each race is made deterministic by doing the
other side's write from inside a patched call, at the exact point where a
concurrent process could interleave.
"""
from datetime import timedelta
import os
import unittest
from unittest import mock

from celery import Celery
from redis import StrictRedis

from redisbeat import RedisScheduler


redis_key = "celery:beat:order_tasks"


class TestRemoveRaces(unittest.TestCase):
    def setUp(self):
        super(TestRemoveRaces, self).setUp()
        self.redis_url = os.environ.get('REDIS_URL', 'redis://localhost:6379')
        self.redis_cli = StrictRedis.from_url(self.redis_url)
        self.redis_cli.delete(redis_key)

        self.app = Celery('tasks', backend=self.redis_url, broker=self.redis_url)
        self.app.conf.update(
            CELERY_REDIS_SCHEDULER_URL=self.redis_url,
            CELERYBEAT_SCHEDULE={},
        )
        self.scheduler = RedisScheduler(app=self.app, skip_init=True)

    def tearDown(self):
        self.redis_cli.delete(redis_key)
        super(TestRemoveRaces, self).tearDown()

    # ------------------------------------------------------------------ helpers

    def _add(self, name, seconds=10, **kwargs):
        self.scheduler.add(name=name, task='tasks.add',
                           schedule=timedelta(seconds=seconds), args=(1, 1),
                           **kwargs)

    def _blob(self, name):
        for blob in self.redis_cli.zrange(redis_key, 0, -1):
            if self.scheduler.codec.decode(blob).name == name:
                return blob
        self.fail("no entry named %s" % name)

    def _names(self):
        return sorted(e.name for e in self.scheduler.list())

    def _make_due(self, name):
        """Rewrite ``name`` so that the next tick() sends it."""
        blob = self._blob(name)
        entry = self.scheduler.codec.decode(blob)
        entry.last_run_at = self.app.now() - timedelta(seconds=60)
        self.redis_cli.zrem(redis_key, blob)
        self.redis_cli.zadd(redis_key, {self.scheduler.codec.encode(entry): 0})

    def _zrange_returning_first(self, stale):
        """A zrange whose first call returns ``stale``, as if the schedule
        changed right after remove() read it."""
        real_zrange = self.scheduler.rdb.zrange
        calls = []

        def zrange(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                return stale
            return real_zrange(*args, **kwargs)
        return zrange

    # ---------------------------------------------------------------- remove()

    def test_remove_missing_task(self):
        self._add('keep')
        self.assertFalse(self.scheduler.remove('missing'))
        self.assertEqual(self._names(), ['keep'])

    def test_remove_deletes_the_named_task_when_ranks_shift(self):
        """tick() reschedules another entry between remove()'s read and its
        delete, so ranks shift. remove() must still delete the right task."""
        self._add('first', seconds=10)
        self._add('second', seconds=20)
        stale = self.redis_cli.zrange(redis_key, 0, -1)
        self.assertEqual(
            [self.scheduler.codec.decode(b).name for b in stale],
            ['first', 'second'])
        # 'first' moves behind 'second'; same member, new score.
        self.redis_cli.zadd(redis_key, {self._blob('first'): 10 ** 12})

        with mock.patch.object(self.scheduler.rdb, 'zrange',
                               side_effect=self._zrange_returning_first(stale)):
            self.assertTrue(self.scheduler.remove('first'))

        self.assertEqual(self._names(), ['second'])

    def test_remove_retries_when_entry_is_rewritten(self):
        """tick() swaps the entry for its rescheduled version between
        remove()'s read and its delete. remove() must find the new version."""
        self._add('task')
        stale = self.redis_cli.zrange(redis_key, 0, -1)
        old_blob = stale[0]
        new_entry = next(self.scheduler.codec.decode(old_blob))
        new_blob = self.scheduler.codec.encode(new_entry)
        self.assertNotEqual(new_blob, old_blob)
        self.redis_cli.zrem(redis_key, old_blob)
        self.redis_cli.zadd(redis_key, {new_blob: 10 ** 12})

        with mock.patch.object(self.scheduler.rdb, 'zrange',
                               side_effect=self._zrange_returning_first(stale)):
            self.assertTrue(self.scheduler.remove('task'))

        self.assertEqual(self._names(), [])

    # ------------------------------------------------------------------ tick()

    def test_tick_reschedules_a_due_task(self):
        self._add('task', seconds=1)
        self._make_due('task')
        sent = []

        with mock.patch.object(self.scheduler, 'apply_async',
                               side_effect=lambda e, *a, **kw: sent.append(e.name)):
            self.scheduler.tick()

        self.assertEqual(sent, ['task'])
        entries = self.scheduler.list()
        self.assertEqual([e.name for e in entries], ['task'])
        self.assertEqual(entries[0].total_run_count, 1)

    def test_tick_does_not_write_back_a_task_removed_mid_tick(self):
        """remove() lands after tick() read the due entry but before it wrote
        the rescheduled one back. The task must stay removed, and tick()
        must not send it."""
        self._add('task', seconds=1)
        self._make_due('task')
        real_reserve = self.scheduler.reserve
        sent = []

        def reserve(entry):
            self.assertTrue(self.scheduler.remove('task'))
            return real_reserve(entry)

        with mock.patch.object(self.scheduler, 'reserve', side_effect=reserve), \
                mock.patch.object(self.scheduler, 'apply_async',
                                  side_effect=lambda e, *a, **kw: sent.append(e.name)):
            self.scheduler.tick()

        self.assertEqual(self._names(), [])
        self.assertEqual(sent, [])

    # -------------------------------------------------------- setup_schedule()

    def test_init_does_not_write_back_a_task_removed_during_init(self):
        """remove() lands while a starting beat re-scores existing entries."""
        self._add('task')
        real_calc = RedisScheduler._calculate_next_run_time_with_init_policy

        def calc(sched, entry):
            self.assertTrue(self.scheduler.remove('task'))
            return real_calc(sched, entry)

        with mock.patch.object(RedisScheduler,
                               '_calculate_next_run_time_with_init_policy',
                               autospec=True, side_effect=calc):
            RedisScheduler(app=self.app)

        self.assertEqual(self._names(), [])


if __name__ == '__main__':
    unittest.main()
