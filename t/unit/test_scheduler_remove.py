#!/usr/bin/env python
# encoding: utf-8
"""remove() racing beat's own rescheduling (tick() and setup_schedule()),
and the two ways _replace() makes rescheduling atomic: a Lua script or a
WATCH/MULTI transaction.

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
from redis.exceptions import ResponseError
try:
    import urllib.parse as urlparse
except ImportError:
    import urlparse

from redisbeat import RedisScheduler


redis_key = "celery:beat:order_tasks"


class SchedulerTestCase(unittest.TestCase):
    # Value of CELERY_REDIS_SCHEDULER_USE_LUA for the scheduler under test.
    use_lua = True

    def setUp(self):
        super(SchedulerTestCase, self).setUp()
        self.redis_url = os.environ.get('REDIS_URL', 'redis://localhost:6379')
        self.redis_cli = StrictRedis.from_url(self.redis_url)
        self.redis_cli.delete(redis_key)
        self.app = self._make_app(self.redis_url)
        self.scheduler = RedisScheduler(app=self.app, skip_init=True)

    def tearDown(self):
        self.redis_cli.delete(redis_key)
        super(SchedulerTestCase, self).tearDown()

    def _make_app(self, scheduler_url):
        app = Celery('tasks', backend=self.redis_url, broker=self.redis_url)
        app.conf.update(
            CELERY_REDIS_SCHEDULER_URL=scheduler_url,
            CELERY_REDIS_SCHEDULER_USE_LUA=self.use_lua,
            CELERYBEAT_SCHEDULE={},
        )
        return app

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

    def _tick_collecting_sent(self):
        sent = []
        with mock.patch.object(self.scheduler, 'apply_async',
                               side_effect=lambda e, *a, **kw: sent.append(e.name)):
            self.scheduler.tick()
        return sent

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


class TestRemoveRaces(SchedulerTestCase):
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


class TestRemoveRacesWithWatch(TestRemoveRaces):
    """The same races, with CELERY_REDIS_SCHEDULER_USE_LUA = False."""
    use_lua = False

    def setUp(self):
        super(TestRemoveRacesWithWatch, self).setUp()
        eval_patch = mock.patch.object(
            self.scheduler.rdb, 'eval',
            side_effect=AssertionError('EVAL must not be used'))
        eval_patch.start()
        self.addCleanup(eval_patch.stop)


class TestWatchTransaction(SchedulerTestCase):
    use_lua = False

    def _pipeline_writing_before_first_multi(self, write):
        """A pipeline whose first multi() is preceded by ``write``, done on
        another connection, as if another client wrote between WATCH and
        MULTI."""
        real_pipeline = self.scheduler.rdb.pipeline
        multis = []

        def pipeline(*args, **kwargs):
            pipe = real_pipeline(*args, **kwargs)
            real_multi = pipe.multi

            def multi():
                multis.append(1)
                if len(multis) == 1:
                    write()
                return real_multi()
            pipe.multi = multi
            return pipe
        return pipeline, multis

    def test_retries_after_a_conflicting_write(self):
        self._add('task', seconds=1)
        self._add('other', seconds=20)
        self._make_due('task')
        pipeline, multis = self._pipeline_writing_before_first_multi(
            lambda: self.redis_cli.zadd(redis_key, {self._blob('other'): 10 ** 12}))

        with mock.patch.object(self.scheduler.rdb, 'pipeline', side_effect=pipeline):
            sent = self._tick_collecting_sent()

        self.assertEqual(len(multis), 2)  # EXEC aborted once, then succeeded
        self.assertEqual(sent, ['task'])
        entries = {e.name: e for e in self.scheduler.list()}
        self.assertEqual(sorted(entries), ['other', 'task'])
        self.assertEqual(entries['task'].total_run_count, 1)

    def test_entry_removed_between_watch_and_exec_is_not_written_back(self):
        self._add('task', seconds=1)
        self._make_due('task')
        pipeline, multis = self._pipeline_writing_before_first_multi(
            lambda: self.assertTrue(self.scheduler.remove('task')))

        with mock.patch.object(self.scheduler.rdb, 'pipeline', side_effect=pipeline):
            sent = self._tick_collecting_sent()

        self.assertEqual(len(multis), 1)  # retry saw the entry gone
        self.assertEqual(sent, [])
        self.assertEqual(self._names(), [])

    def test_gives_up_after_replace_retries(self):
        self._add('task', seconds=1)
        self._add('other', seconds=20)
        self._make_due('task')
        self.scheduler.replace_retries = 3
        real_pipeline = self.scheduler.rdb.pipeline
        multis = []

        def pipeline(*args, **kwargs):
            pipe = real_pipeline(*args, **kwargs)
            real_multi = pipe.multi

            def multi():
                multis.append(1)
                self.redis_cli.zadd(redis_key,
                                    {self._blob('other'): 10 ** 12 + len(multis)})
                return real_multi()
            pipe.multi = multi
            return pipe

        with mock.patch.object(self.scheduler.rdb, 'pipeline', side_effect=pipeline):
            with self.assertLogs('redisbeat.scheduler', 'WARNING'):
                sent = self._tick_collecting_sent()

        self.assertEqual(len(multis), 3)
        self.assertEqual(sent, [])
        # The due entry is untouched, so the next tick tries again.
        entries = {e.name: e for e in self.scheduler.list()}
        self.assertEqual(entries['task'].total_run_count, 0)


class TestLuaFallback(SchedulerTestCase):
    use_lua = True

    def test_falls_back_to_watch_when_eval_is_an_unknown_command(self):
        self._add('task', seconds=1)
        self._make_due('task')

        with mock.patch.object(
                self.scheduler.rdb, 'eval',
                side_effect=ResponseError("unknown command 'EVAL', with args "
                                          "beginning with: ")) as eval_:
            with self.assertLogs('redisbeat.scheduler', 'WARNING') as logs:
                sent = self._tick_collecting_sent()
                self._make_due('task')
                sent += self._tick_collecting_sent()

        self.assertEqual(sent, ['task', 'task'])
        self.assertFalse(self.scheduler.use_lua)
        self.assertEqual(eval_.call_count, 1)  # not retried after falling back
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(self.scheduler.list()[0].total_run_count, 2)

    def test_other_redis_errors_are_raised(self):
        self._add('task', seconds=1)
        self._make_due('task')
        before = self.redis_cli.zrange(redis_key, 0, -1, withscores=True)

        with mock.patch.object(
                self.scheduler.rdb, 'eval',
                side_effect=ResponseError("OOM command not allowed when used "
                                          "memory > 'maxmemory'.")):
            with self.assertRaises(ResponseError):
                self._tick_collecting_sent()

        self.assertTrue(self.scheduler.use_lua)
        self.assertEqual(self.redis_cli.zrange(redis_key, 0, -1, withscores=True),
                         before)

    def test_falls_back_to_watch_when_an_acl_denies_scripting(self):
        """A real Redis 6+ ACL user without @scripting."""
        user, password = 'redisbeat-test-noscript', 'noscript'
        try:
            self.redis_cli.execute_command(
                'ACL', 'SETUSER', user, 'reset', 'on', '>' + password,
                '~*', '+@all', '-@scripting')
        except ResponseError as exc:
            self.skipTest('Redis without ACL support: %s' % exc)
        self.addCleanup(self.redis_cli.execute_command, 'ACL', 'DELUSER', user)

        url = urlparse.urlparse(self.redis_url)
        acl_url = url._replace(netloc='%s:%s@%s' % (
            user, password, url.netloc.rsplit('@', 1)[-1])).geturl()
        self.scheduler = RedisScheduler(app=self._make_app(acl_url),
                                        skip_init=True)
        with self.assertRaises(ResponseError):
            self.scheduler.rdb.eval('return 1', 0)  # the ACL really applies

        self._add('task', seconds=1)
        self._make_due('task')
        with self.assertLogs('redisbeat.scheduler', 'WARNING'):
            sent = self._tick_collecting_sent()

        self.assertEqual(sent, ['task'])
        self.assertFalse(self.scheduler.use_lua)
        self.assertEqual(self.scheduler.list()[0].total_run_count, 1)


if __name__ == '__main__':
    unittest.main()
