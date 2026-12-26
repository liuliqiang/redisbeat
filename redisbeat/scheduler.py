#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright 2014 Kong Luoxing

# Licensed under the Apache License, Version 2.0 (the 'License'); you may not
# use this file except in compliance with the License. You may obtain a copy
# of the License at http://www.apache.org/licenses/LICENSE-2.0
################################################################
# Copyright 2015-2024 Liqiang Liu

# Licensed under the Apache License, Version 2.0 (the 'License'); you may not
# use this file except in compliance with the License. You may obtain a copy
# of the License at http://www.apache.org/licenses/LICENSE-2.0

import sys
import jsonpickle
from calendar import timegm
from time import mktime
import traceback

from celery.beat import Scheduler
from celery import current_app
from celery.utils.log import get_logger
from redis import StrictRedis
from redis.sentinel import Sentinel
from redis.exceptions import LockError, ResponseError, WatchError
try:
    import urllib.parse as urlparse
except ImportError:
    import urlparse

try:
    MAXINT = sys.maxint
except AttributeError:
    # python3
    MAXINT = sys.maxsize

from redisbeat.constants import (
    INIT_POLICIES,
    INIT_POLICY_DEFAULT,
    INIT_POLICY_IMMEDIATELY,
    INIT_POLICY_RESET,
    INIT_POLICY_FAST_FORWARD,
    CONFIG_INIT_POLICY,
    CONFIG_SCORE_CLOCK,
    BROKER_URL,
    BROKER_KEY,
    BROKER_TRANSPORT_OPTIONS,
    MULTI_NODE_MODE,
    LOCK_TTL,
    USE_LUA,
)


logger = get_logger(__name__)
debug, linfo, error, warning = (logger.debug, logger.info, logger.error,
                                logger.warning)

default_transport_options = {
    "master_name": "mymaster",
}
default_broker_key = "celery:beat:order_tasks"

# Swap a schedule entry for its rescheduled version in one atomic step.
# KEYS[1]: schedule key; ARGV: old member, new score, new member.
# Returns 1 if the old member was still there and got replaced. Returns 0
# if it was gone (remove() deleted it in the meantime); then nothing is
# added, so a removed task can't be written back.
REPLACE_ENTRY_SCRIPT = """
if redis.call('ZREM', KEYS[1], ARGV[1]) == 1 then
    redis.call('ZADD', KEYS[1], ARGV[2], ARGV[3])
    return 1
end
return 0
"""

# Substrings of the errors Redis (or a proxy) returns when EVAL itself is
# unavailable: renamed or disabled ("unknown command"), denied by an ACL
# ("NOPERM ... no permissions", with or without the prefix depending on the
# redis-py version), or not implemented. Other errors, such as OOM or
# MISCONF, would hit the WATCH/MULTI path too, so they are raised instead.
NO_SCRIPTING_ERRORS = (
    'unknown command',
    'noperm',
    'no permissions',
    'not supported',
    'unsupported',
)


def scripting_unavailable(exc):
    message = str(exc).lower()
    return any(s in message for s in NO_SCRIPTING_ERRORS)


class EncodeException(Exception):
    pass

class TaskNotExistsException(Exception):
    pass

class Codec(object):
    """
    Codec is used to encode and decode task entry
    The default codec is jsonpickle
    """
    def encode(self, obj):
        encode_obj = jsonpickle.encode(obj)
        if encode_obj is None:
            raise EncodeException("encode obj is None")
        return encode_obj

    def decode(self, obj):
        return jsonpickle.decode(obj)


class RedisScheduler(Scheduler):
    # How many times remove() reads the schedule again when tick() rewrites
    # the entry it is about to delete.
    remove_retries = 5
    # How many times _replace() retries its WATCH/MULTI transaction when
    # another client writes to the schedule key between WATCH and EXEC.
    replace_retries = 10

    def __init__(self, *args, **kwargs):
        app = kwargs['app']
        self.skip_init = kwargs.get('skip_init', False)

        self.codec = Codec()

        self.key = app.conf.get(BROKER_KEY, default_broker_key)
        self.clock_key = self.key + (b':clock' if isinstance(self.key, bytes) else ':clock')
        self.schedule_init_policy = app.conf.get(CONFIG_INIT_POLICY, INIT_POLICY_DEFAULT)
        if self.schedule_init_policy not in INIT_POLICIES:
            raise ValueError(
                "unexpected init policy '{0}', expected one of {1}".format(
                    self.schedule_init_policy, INIT_POLICIES))
        self.max_interval = 2  # default max interval is 2 seconds
        # Reschedule entries with a Lua script (default) or, when False, with
        # a WATCH/MULTI transaction. See _replace().
        self.use_lua = app.conf.get(USE_LUA, True)
        self.schedule_url = app.conf.get(BROKER_URL, "redis://localhost:6379")
        # using sentinels
        # supports 'sentinel://:pass@host:port/db
        if self.schedule_url.startswith('sentinel://'):
            self.broker_transport_options = app.conf.get(BROKER_TRANSPORT_OPTIONS, default_transport_options)
            self.rdb = self.sentinel_connect(
                self.broker_transport_options['master_name'])
        elif self.schedule_url.startswith('rediscluster://'):
            # Redis Cluster: SELECT is not supported, so any db component in
            # the URL is ignored. Format:
            #   rediscluster://[[user]:password@]host1:port1[,host2:port2,...]
            self.rdb = self.cluster_connect()
        else:
            self.rdb = StrictRedis.from_url(self.schedule_url)
        Scheduler.__init__(self, *args, **kwargs)
        app.add_task = self.add

        self.multi_node = app.conf.get(MULTI_NODE_MODE, False)
        # how long we should hold on to the redis lock in seconds
        if self.multi_node:
            self.lock_ttl = app.conf.get(LOCK_TTL, 30)
            self._lock_acquired = False
            self._lock = self.rdb.lock(
                'celery:beat:task_lock', timeout=self.lock_ttl)
            self._lock_acquired = self._lock.acquire(blocking=False)
        
    def _zadd(self, member, score):
        # Issue ZADD as a raw command: redis-py 2.x takes ``zadd(key, score,
        # member)`` while 3.x+ takes ``zadd(key, {member: score})``. celery 3.1
        # / kombu 3.0 need redis-py < 3, so we can't rely on either signature.
        return self.rdb.execute_command('ZADD', self.key, score, member)

    def _replace(self, old_member, new_member, score):
        """Atomically replace ``old_member`` with ``new_member`` at ``score``.

        Returns False, and adds nothing, if ``old_member`` is no longer in
        the schedule because :meth:`remove` deleted it concurrently.

        Uses a Lua script unless ``CELERY_REDIS_SCHEDULER_USE_LUA`` is False.
        If Redis refuses EVAL itself, falls back to WATCH/MULTI for the rest
        of this scheduler's life.
        """
        if self.use_lua:
            try:
                return bool(self.rdb.eval(REPLACE_ENTRY_SCRIPT, 1, self.key,
                                          old_member, score, new_member))
            except ResponseError as exc:
                if not scripting_unavailable(exc):
                    raise
                warning("Redis refused EVAL (%s); rescheduling with "
                        "WATCH/MULTI from now on. Set %s = False to skip "
                        "the Lua attempt.", exc, USE_LUA)
                self.use_lua = False
        return self._replace_with_watch(old_member, new_member, score)

    def _replace_with_watch(self, old_member, new_member, score):
        """:meth:`_replace` as a WATCH/MULTI transaction, for setups where
        Lua is unavailable or unwanted. On Redis Cluster this needs
        redis-py >= 6.1."""
        # transaction=True is the default for a standalone client, but
        # RedisCluster only allows WATCH on a transactional pipeline.
        pipe = self.rdb.pipeline(transaction=True)
        try:
            for _ in range(self.replace_retries):
                try:
                    pipe.watch(self.key)
                    if pipe.zscore(self.key, old_member) is None:
                        return False
                    pipe.multi()
                    pipe.zrem(self.key, old_member)
                    # Raw ZADD for the same reason as _zadd().
                    pipe.execute_command('ZADD', self.key, score, new_member)
                    pipe.execute()
                    return True
                except WatchError:
                    # Another client wrote to the schedule key after WATCH;
                    # check again whether old_member is still there.
                    continue
        finally:
            pipe.reset()
        warning("gave up rescheduling an entry after %d conflicting writes; "
                "the next tick will retry", self.replace_retries)
        return False

    def _remove_db(self):
        linfo("remove db now")
        self.rdb.delete(self.key)
        self.rdb.delete(self.clock_key)

    def _uses_unix_time(self):
        # In a cluster the marker may be in a different slot. Keep it out of
        # the schedule's Lua script and WATCH transaction.
        return self.rdb.get(self.clock_key) in (b'unix', 'unix')

    def _seconds(self, value, unix, custom_clock=False):
        if not unix:
            return mktime(value.timetuple())
        if value.utcoffset() is not None:
            return timegm(value.utctimetuple())
        # Celery 3.1's app.now() returns naive UTC when UTC is enabled.
        # A custom naive nowfun such as datetime.now uses local time.
        if not custom_clock and self.app.conf.get('CELERY_ENABLE_UTC', True):
            return timegm(value.timetuple())
        return mktime(value.timetuple())

    def _when(self, entry, next_run_time, unix=None):
        if unix is None:
            unix = self._uses_unix_time()
        custom_clock = getattr(entry.schedule, 'nowfun', None) is not None
        return (self._seconds(entry.schedule.now(), unix, custom_clock)
                + (self.adjust(next_run_time) or 0))

    def setup_schedule(self):
        debug("setup schedule, skip_init: %s", self.skip_init)
        clock = self.app.conf.get(CONFIG_SCORE_CLOCK)
        if clock not in (None, 'unix', 'local'):
            raise ValueError("%s must be 'unix', 'local' or unset" % CONFIG_SCORE_CLOCK)
        if self.skip_init:
            if clock is not None and (clock == 'unix') != self._uses_unix_time():
                warning("Cannot switch %s to %s with skip_init=True", self.key, clock)
            return

        # Only normal initialization can rescore all existing entries.
        if clock == 'unix':
            self.rdb.set(self.clock_key, 'unix')
        elif clock == 'local':
            self.rdb.delete(self.clock_key)

        # if the tasks in config not exists in db, add it to db
        self.merge_inplace(self.app.conf['CELERYBEAT_SCHEDULE'])

        # init entries
        # entries = [jsonpickle.decode(task) for task in self.rdb.zrange(self.key, 0, -1)]
        entries = self.rdb.zrange(self.key, 0, MAXINT)
        # linfo('Current schedule:\n' + '\n'.join(
            # str('task: ' + entry.task + '; each: ' + repr(entry.schedule))
            # for entry in entries))
        unix = self._uses_unix_time()
        for entry in entries:
            decode_task = self.codec.decode(entry)
            linfo("checking task entry(%s): %s", decode_task.name, decode_task.schedule)
            next_run_interval, new_task = self._calculate_next_run_time_with_init_policy(decode_task)
            next_run_time = self._when(new_task, next_run_interval, unix)

            if not self._replace(entry, self.codec.encode(new_task), next_run_time):
                debug("task entry(%s) was removed or changed during init, "
                      "not re-adding", decode_task.name)
    
    def merge_inplace(self, tasks):
        """Reconcile in-memory schedule config with what's persisted in Redis.

        Strategy:
        - Tasks present in both config and Redis: replace stored payload with the
          one rebuilt from current config (so schedule/args edits take effect),
          but preserve ``last_run_at`` so the init policy can detect missed runs.
        - Tasks new in config: add fresh.
        - Tasks present only in Redis (e.g. added via :meth:`add` at runtime) are
          left alone; we don't have enough information here to decide they are
          stale.
        """
        old_entries = self.rdb.zrangebyscore(self.key, 0, MAXINT, withscores=True)
        old_entries_dict = dict({})
        for task_blob, score in old_entries:
            if not task_blob:
                continue
            debug("ready to load old_entries: %s", task_blob)
            entry = self.codec.decode(task_blob)
            old_entries_dict[entry.name] = (entry, score, task_blob)
        debug("old_entries: %s", old_entries_dict)

        unix = self._uses_unix_time()
        for task_name, task in tasks.items():
            e = self.Entry(**dict(task, name=task_name, app=self.app))
            if task_name in old_entries_dict:
                old_entry, _old_score, old_blob = old_entries_dict[task_name]
                # Preserve last_run_at so init policies can detect missed runs.
                e.last_run_at = old_entry.last_run_at
                # Drop the previous payload; schedule/args may have changed.
                self.rdb.zrem(self.key, old_blob)
            _, next_run_interval = e.is_due()
            next_run_time = self._when(e, next_run_interval, unix)
            linfo("add task entry: %s, next_run_time:%s to db",
                  task_name, next_run_time)
            self._zadd(self.codec.encode(e), next_run_time)

    def _calculate_next_run_time_with_init_policy(self, entry):
        if self.schedule_init_policy == INIT_POLICY_RESET:
            # Pretend the task just ran: next run is one full interval from now.
            entry.last_run_at = entry.default_now()
            _, next_run_time = entry.is_due()
            return next_run_time, entry
        elif self.schedule_init_policy == INIT_POLICY_IMMEDIATELY:
            # Fire every task now and let the post-run advancement take over.
            entry.last_run_at = entry.default_now()
            return 0, entry
        elif self.schedule_init_policy == INIT_POLICY_FAST_FORWARD:
            should_run_now, next_run_time = entry.is_due()
            if not should_run_now:
                return next_run_time, entry
            # Collapse all missed runs into a single immediate run. By setting
            # ``last_run_at`` to one interval ago we guarantee exactly one
            # outstanding run, after which normal cadence resumes.
            run_every = getattr(entry.schedule, 'run_every', None)
            if run_every is not None:
                entry.last_run_at = entry.default_now() - run_every
            return 0, entry
        else:  # INIT_POLICY_DEFAULT
            # Leave ``last_run_at`` untouched; tick() will replay each missed
            # run one interval at a time.
            _, next_run_time = entry.is_due()
            return next_run_time, entry

    def is_due(self, entry):
        return entry.is_due()

    def adjust(self, n, drift=-0.010):
        if n and n > 0:
            return n + drift
        return n

    def add(self, **kwargs):
        e = self.Entry(app=current_app, **kwargs)
        _, next_run_interval = e.is_due()
        next_run_time = self._when(e, next_run_interval)
        self._zadd(self.codec.encode(e), next_run_time)
        return True

    def remove(self, task_key):
        # Delete by member, not by rank: tick() keeps rescheduling entries,
        # so a rank we read may point at another task by the time we delete.
        # If tick() rewrote this very entry in between, ZREM removes nothing;
        # then read the schedule again.
        for _ in range(self.remove_retries):
            blob = self._find_blob(task_key)
            if blob is None:
                return False
            if self.rdb.zrem(self.key, blob):
                return True
        warning("could not remove task %s: its entry kept changing", task_key)
        return False

    def _find_blob(self, task_key):
        for blob in self.rdb.zrange(self.key, 0, MAXINT) or []:
            if self.codec.decode(blob).name == task_key:
                return blob
        return None

    def list(self):
        return [self.codec.decode(entry) for entry in self.rdb.zrange(self.key, 0, MAXINT)]

    def get(self, task_key):
        tasks = self.rdb.zrange(self.key, 0, MAXINT) or []
        for idx, task in enumerate(tasks):
            entry = self.codec.decode(task)
            if entry.name == task_key:
                return entry
        else:
            return None

    def tick(self):
        unix = self._uses_unix_time()
        tasks = self.rdb.zrangebyscore(
            self.key, 0,
            self.adjust(self._seconds(self.app.now(), unix), drift=0.010),
            withscores=True,
        ) or []

        next_times = [self.max_interval, ]

        for task, _ in tasks:
            entry = self.codec.decode(task)
            is_due, next_run_time = self.is_due(entry)

            next_times.append(next_run_time)
            if is_due:
                next_entry = self.reserve(entry)
                # Claim this run by swapping in the rescheduled entry
                # atomically, before sending. If remove() deleted the entry
                # since we read it, the swap does nothing: don't send the
                # task and don't write it back.
                if not self._replace(task, self.codec.encode(next_entry),
                                     self._when(next_entry, next_run_time, unix) or 0):
                    debug("task entry %s was removed or changed, not sending it",
                          entry.name)
                    continue
                try:
                    linfo("add task entry: %s to publisher", entry.name)
                    result = self.apply_async(entry)
                except Exception as exc:
                    error('Message Error: %s\n%s',
                          exc, traceback.format_stack(), exc_info=True)
                else:
                    debug('%s sent. id->%s', entry.task, result)

        next_task = self.rdb.zrangebyscore(self.key, 0, MAXINT, withscores=True, num=1, start=0)
        if not next_task:
            linfo("no next task found")
            return min(next_times)
        entry = self.codec.decode(next_task[0][0])
        next_times.append(self.is_due(entry)[1])

        return min(next_times)

    def close(self):
        # it would be call after cycle end
        if self.multi_node:
            try:
                self._lock.release()
            except LockError:
                pass
        self.sync()

    def cluster_connect(self):
        """Connect to a Redis Cluster.

        Supported URL format::

            rediscluster://[[user]:password@]host1:port1[,host2:port2,...]

        Notes:
        - Cluster only supports DB 0; any path component in the URL is ignored.
        - Requires redis-py >= 4.1, which ships ``redis.cluster.RedisCluster``.
        """
        try:
            from redis.cluster import RedisCluster, ClusterNode
        except ImportError as exc:
            raise ImportError(
                "Redis Cluster support requires redis-py>=4.1; "
                "install with `pip install 'redis>=4.1'`."
            )

        url = urlparse.urlparse(self.schedule_url)

        if '@' in url.netloc:
            auth, hostspec = url.netloc.split('@', 1)
        else:
            auth = None
            hostspec = url.netloc

        username = None
        password = None
        if auth:
            if ':' in auth:
                username, password = auth.split(':', 1)
                username = username or None
                password = password or None
            else:
                password = auth

        def _parse_host(s):
            if ':' in s:
                host, port = s.rsplit(':', 1)
                port = int(port)
            else:
                host = s
                port = 6379
            return host, port

        startup_nodes = [
            ClusterNode(host, port)
            for host, port in (_parse_host(s) for s in hostspec.split(',') if s)
        ]
        if not startup_nodes:
            raise ValueError(
                "rediscluster URL must include at least one host: %s"
                % self.schedule_url)

        kwargs = {}
        if username is not None:
            kwargs['username'] = username
        if password is not None:
            kwargs['password'] = password

        return RedisCluster(startup_nodes=startup_nodes, **kwargs)

    def sentinel_connect(self, master_name):
        url = urlparse.urlparse(self.schedule_url)

        def parse_host(s):
            if ':' in s:
                host, port = s.split(':', 1)
                port = int(port)
            else:
                host = s
                port = 26379

            return host, port

        if '@' in url.netloc:
            auth, hostspec = url.netloc.split('@', 1)
        else:
            auth = None
            hostspec = url.netloc

        if auth and ':' in auth:
            _, password = auth.split(':', 1)
        else:
            password = None
        path = url.path
        if path.startswith('/'):
            path = path[1:]
        hosts = [parse_host(s) for s in hostspec.split(',')]
        sentinel = Sentinel(hosts, password=password, db=path)
        master = sentinel.master_for(master_name)
        return master

    @property
    def info(self):
        # return infomation about Schedule
        return '    . db -> {self.schedule_url}, key -> {self.key}'.format(self=self)