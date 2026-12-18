#!/usr/bin/env vpython3
# Copyright 2016 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
import contextlib
import errno
import json
import os
import subprocess
import sys
import time
from typing import Any
from unittest import mock

import attr
import gevent
import gevent.event

import test_env

import recipes

from recipe_engine.internal import exceptions
from recipe_engine.internal import fetch
from recipe_engine.internal import simple_cfg


CPE = subprocess.CalledProcessError
IRC = simple_cfg.RECIPES_CFG_LOCATION_REL

FETCH_MOD = fetch.__name__


class NoMoreExpectatedCalls(ValueError):
  pass


def multi(
  *side_effect_funcs: Callable[..., Any],
) -> Callable[..., Any]:
  l = len(side_effect_funcs)  # noqa: E741
  it = iter(side_effect_funcs)

  def _inner(*args: Any, **kwargs: Any) -> Any:
    try:
      return next(it)(*args, **kwargs)
    except StopIteration:
      raise NoMoreExpectatedCalls(
        'multi() ran out of values (i=%d): f(*%r, **%r)' % (l, args, kwargs)
      )

  return _inner


class TestGit(test_env.RecipeEngineUnitTest):
  def setUp(self) -> None:
    super().setUp()
    fetch.Backend._GIT_METADATA_CACHE = {}
    mock.patch(fetch.__name__ + '.GitBackend.GIT_BINARY', 'GIT').start()
    # TestGit passes a dummy relative 'dir' path and mocks os.path.isdir;
    # bypass _lock to avoid creating dir.lock in cwd or touching the filesystem.
    mock.patch(
      fetch.__name__ + '.GitBackend._lock',
      return_value=contextlib.nullcontext(),
    ).start()
    self.is_shallow = mock.patch(
      fetch.__name__ + '.GitBackend._is_shallow',
      return_value=False,
    ).start()
    self.addCleanup(mock.patch.stopall)

  def assertMultiDone(self, mocked_call: Callable[[], Any]) -> None:
    with self.assertRaises(NoMoreExpectatedCalls):
      mocked_call()

  def g(
    self,
    args: Sequence[str],
    data_or_exception: str | Exception = '',
  ) -> Callable[..., str]:
    full_args = ['GIT']
    if args[0] != 'init':  # init is special
      full_args += ['-c', 'advice.detachedHead=false']
    full_args += args

    if isinstance(data_or_exception, Exception):

      def _inner(*real_args: str) -> str:
        self.assertListEqual(list(real_args), full_args)
        raise data_or_exception
    else:

      def _inner(*real_args: str) -> str:
        self.assertListEqual(list(real_args), full_args)
        return data_or_exception

    return _inner

  @property
  def default_spec(self) -> simple_cfg.SimpleRecipesCfg:
    return simple_cfg.SimpleRecipesCfg.from_dict(
      {
        'api_version': 2,
        'repo_name': 'main',
        'deps': {
          'recipe_engine': {
            'url': 'https://test.example.com/recipe_engine.git',
            'branch': 'refs/heads/main',
            'revision': 'b' * 40,
          }
        },
      }
    )

  def g_metadata_calls(
    self,
    dirname: str = 'dir',
    commit: str = 'a' * 40,
    email: str = 'foo@example.com',
    msg: str = 'hello\nworld',
    commit_timestamp: int = 1492131405,
    config: simple_cfg.SimpleRecipesCfg | None = None,
    diff: Sequence[str] = ('foo', 'bar'),
  ) -> list[Callable[..., str]]:
    config = config or self.default_spec

    return [
      self.g(
        ['-C', dirname, 'show', '-s', '--format=%aE%n%ct%n%B', commit],
        '%s\n%d\n%s\n' % (email, commit_timestamp, msg),
      ),
      self.g(
        ['-C', dirname, 'cat-file', 'blob', commit + ':' + IRC],
        json.dumps(config.asdict()),
      ),
      self.g(
        [
          '-C',
          dirname,
          'diff-tree',
          '-r',
          '--no-commit-id',
          '--name-only',
          commit + '^!',
        ],
        '\n'.join(diff),
      ),
    ]

  def g_ls_remote(self) -> Callable[..., str]:
    return self.g(['-C', 'dir', 'ls-remote', 'repo', 'ref'], 'a' * 40 + '\tref')

  def g_has_rev(
    self,
    dirname: str = 'dir',
    commit: str = 'a' * 40,
    exists: bool = True,
  ) -> Callable[..., str]:
    result: str | Exception = '' if exists else CPE(1, 'nope')
    return self.g(
      ['-C', dirname, 'cat-file', '-e', commit + '^{commit}'], result
    )

  def g_unshallow(
    self,
    refspec: str | None = None,
  ) -> Callable[..., str]:
    args = ['-C', 'dir', 'fetch', '--unshallow', 'repo']
    if refspec is not None:
      args.append(refspec)
    call = self.g(args)

    def _inner(*real_args: str) -> str:
      ret = call(*real_args)
      self.is_shallow.return_value = False
      return ret

    return _inner

  @mock.patch('os.path.isdir')
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_fresh_clone(
    self,
    git: mock.MagicMock,
    isdir: mock.MagicMock,
  ) -> None:
    isdir.return_value = False
    git.side_effect = multi(
      self.g(['init', 'dir']),
      self.g_has_rev(),
      self.g(['-C', 'dir', 'diff', '--quiet', 'a' * 40], CPE(1, 'bad stuff')),
      self.g(['-C', 'dir', 'reset', '-q', '--hard', 'a' * 40]),
    )

    fetch.GitBackend('dir', 'repo').checkout('ref', 'a' * 40)

    self.assertMultiDone(git)

  @mock.patch('os.path.isdir')
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_existing_checkout(
    self,
    git: mock.MagicMock,
    isdir: mock.MagicMock,
  ) -> None:
    isdir.return_value = True
    git.side_effect = multi(
      self.g_ls_remote(),
      self.g_has_rev(),
      self.g(['-C', 'dir', 'diff', '--quiet', 'a' * 40], CPE(1, 'bad stuff')),
      self.g(['-C', 'dir', 'reset', '-q', '--hard', 'a' * 40]),
    )

    fetch.GitBackend('dir', 'repo').checkout('ref')

    self.assertMultiDone(git)
    isdir.assert_has_calls(
      [
        mock.call('dir/.git'),
      ]
    )

  @mock.patch('os.path.isdir')
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_existing_checkout_same_revision(
    self,
    git: mock.MagicMock,
    isdir: mock.MagicMock,
  ) -> None:
    isdir.return_value = True
    git.side_effect = multi(
      self.g_has_rev(),
      self.g(['-C', 'dir', 'diff', '--quiet', 'a' * 40]),
    )

    fetch.GitBackend('dir', 'repo').checkout('ref', 'a' * 40)

    self.assertMultiDone(git)
    isdir.assert_has_calls(
      [
        mock.call('dir/.git'),
      ]
    )

  @mock.patch('os.path.isdir')
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_unclean_filesystem(
    self,
    git: mock.MagicMock,
    isdir: mock.MagicMock,
  ) -> None:
    isdir.return_value = False

    def _mock_execute(*_args: Any) -> None:
      raise CPE(1, 'bad stuff')

    git.side_effect = _mock_execute

    with self.assertRaises(exceptions.GitFetchError):
      fetch.GitBackend('dir', 'repo').checkout('ref', 'a' * 40)

    git.assert_called_once_with('GIT', 'init', 'dir')

  @mock.patch('os.path.isdir')
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_checkout_shallow_fetch(
    self,
    git: mock.MagicMock,
    isdir: mock.MagicMock,
  ) -> None:
    isdir.return_value = True
    git.side_effect = multi(
      self.g_has_rev(exists=False),
      self.g(['-C', 'dir', 'fetch', '--depth=1', 'repo', 'a' * 40]),
      self.g(['-C', 'dir', 'diff', '--quiet', 'a' * 40], CPE(1, 'bad stuff')),
      self.g(['-C', 'dir', 'reset', '-q', '--hard', 'a' * 40]),
    )

    fetch.GitBackend('dir', 'repo').checkout('ref', 'a' * 40)

    self.assertMultiDone(git)

  @mock.patch('os.path.isdir')
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_checkout_shallow_fetch_fallback(
    self,
    git: mock.MagicMock,
    isdir: mock.MagicMock,
  ) -> None:
    isdir.return_value = True
    git.side_effect = multi(
      self.g_has_rev(exists=False),
      self.g(
        ['-C', 'dir', 'fetch', '--depth=1', 'repo', 'a' * 40],
        CPE(1, 'shallow not supported'),
      ),
      self.g(['-C', 'dir', 'fetch', 'repo', 'ref']),
      self.g(['-C', 'dir', 'diff', '--quiet', 'a' * 40], CPE(1, 'bad stuff')),
      self.g(['-C', 'dir', 'reset', '-q', '--hard', 'a' * 40]),
    )

    fetch.GitBackend('dir', 'repo').checkout('ref', 'a' * 40)

    self.assertMultiDone(git)

  @mock.patch('os.path.isdir', return_value=True)
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_fetch_unshallows(
    self,
    git: mock.MagicMock,
    _isdir: mock.MagicMock,
  ) -> None:
    self.is_shallow.return_value = True
    cache = {'a' * 40: mock.MagicMock()}
    fetch.Backend._GIT_METADATA_CACHE['repo'] = cache
    git.side_effect = multi(
      self.g_unshallow('ref'),
    )

    fetch.GitBackend('dir', 'repo').fetch('ref')

    self.assertMultiDone(git)
    self.assertEqual(cache, {})
    self.assertIs(fetch.Backend._GIT_METADATA_CACHE['repo'], cache)

  @mock.patch('os.path.isdir', return_value=True)
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_fetch_non_shallow_resolved_preserves_cache(
    self,
    git: mock.MagicMock,
    _isdir: mock.MagicMock,
  ) -> None:
    entry = mock.MagicMock()
    cache = {'b' * 40: entry}
    fetch.Backend._GIT_METADATA_CACHE['repo'] = cache
    git.side_effect = multi(
      self.g(['-C', 'dir', 'fetch', 'repo']),
    )

    fetch.GitBackend('dir', 'repo').fetch('a' * 40)

    self.assertMultiDone(git)
    self.assertEqual(cache, {'b' * 40: entry})
    self.assertIs(fetch.Backend._GIT_METADATA_CACHE['repo'], cache)

  @mock.patch('os.path.isdir', return_value=True)
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_fetch_unshallow_error_preserves_cache(
    self,
    git: mock.MagicMock,
    _isdir: mock.MagicMock,
  ) -> None:
    self.is_shallow.return_value = True
    entry = mock.MagicMock()
    cache = {'a' * 40: entry}
    fetch.Backend._GIT_METADATA_CACHE['repo'] = cache
    git.side_effect = multi(
      self.g(
        ['-C', 'dir', 'fetch', '--unshallow', 'repo', 'ref'],
        CPE(1, 'network error'),
      ),
    )

    with self.assertRaises(exceptions.GitFetchError):
      fetch.GitBackend('dir', 'repo').fetch('ref')

    self.assertMultiDone(git)
    self.assertEqual(cache, {'a' * 40: entry})
    self.assertIs(fetch.Backend._GIT_METADATA_CACHE['repo'], cache)

  @mock.patch('os.path.isdir', return_value=True)
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_updates_unshallows(
    self,
    git: mock.MagicMock,
    _isdir: mock.MagicMock,
  ) -> None:
    self.is_shallow.return_value = True
    rev1 = '1' * 40
    rev2 = 'a' * 40
    git.side_effect = multi(
      *(
        [
          self.g_ls_remote(),
          self.g_unshallow('ref'),
          self.g(
            [
              '-C',
              'dir',
              'rev-list',
              '--reverse',
              '--topo-order',
              '%s..%s' % (rev1, rev2),
            ],
            rev2 + '\n',
          ),
        ]
        + self.g_metadata_calls(commit=rev2)
      )
    )

    result = fetch.GitBackend('dir', 'repo').updates('ref', rev1)

    self.assertEqual(len(result), 1)
    self.assertEqual(result[0].revision, rev2)
    self.assertMultiDone(git)

  @mock.patch('os.path.isdir', return_value=True)
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_commit_metadata_unshallows(
    self,
    git: mock.MagicMock,
    _isdir: mock.MagicMock,
  ) -> None:
    self.is_shallow.return_value = True
    fetch.Backend._GIT_METADATA_CACHE['repo'] = {'b' * 40: mock.MagicMock()}
    git.side_effect = multi(
      *([self.g_unshallow('a' * 40)] + self.g_metadata_calls())
    )

    backend = fetch.GitBackend('dir', 'repo')
    result = backend.commit_metadata('a' * 40)
    cached = backend.commit_metadata('a' * 40)

    self.assertEqual(result.revision, 'a' * 40)
    self.assertEqual(cached, result)
    self.assertEqual(set(fetch.Backend._GIT_METADATA_CACHE['repo']), {'a' * 40})
    self.assertMultiDone(git)

  @mock.patch('os.path.isdir', return_value=True)
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_commit_metadata_unshallows_fallback(
    self,
    git: mock.MagicMock,
    _isdir: mock.MagicMock,
  ) -> None:
    self.is_shallow.return_value = True
    git.side_effect = multi(
      *(
        [
          self.g(
            ['-C', 'dir', 'fetch', '--unshallow', 'repo', 'a' * 40],
            CPE(1, 'raw sha not allowed'),
          ),
          self.g_unshallow(),
        ]
        + self.g_metadata_calls()
      )
    )

    result = fetch.GitBackend('dir', 'repo').commit_metadata('a' * 40)

    self.assertEqual(result.revision, 'a' * 40)
    self.assertMultiDone(git)

  @mock.patch('os.path.isdir', return_value=True)
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_commit_metadata_shallow_no_repo_url(
    self,
    git: mock.MagicMock,
    _isdir: mock.MagicMock,
  ) -> None:
    self.is_shallow.return_value = True
    git.side_effect = multi(*self.g_metadata_calls())

    result = fetch.GitBackend('dir', None).commit_metadata('a' * 40)

    self.assertEqual(result.revision, 'a' * 40)
    self.assertMultiDone(git)

  @mock.patch('os.path.isdir')
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_commit_metadata_empty_recipes_path(
    self,
    git: mock.MagicMock,
    isdir: mock.MagicMock,
  ) -> None:
    isdir.return_value = False
    git.side_effect = multi(
      *(
        [
          self.g(['init', 'dir']),
          self.g_ls_remote(),
        ]
        + self.g_metadata_calls()
      )
    )

    result = fetch.GitBackend('dir', 'repo').commit_metadata('ref')
    self.assertEqual(
      result,
      fetch.CommitMetadata(
        revision='a' * 40,
        author_email='foo@example.com',
        commit_timestamp=1492131405,
        message_lines=('hello', 'world'),
        spec=self.default_spec,
        roll_candidate=True,
      ),
    )
    self.assertMultiDone(git)

  @mock.patch('os.path.isdir')
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  @mock.patch(fetch.__name__ + '.gitattr_checker.AttrChecker.check_files')
  def test_commit_metadata_not_interesting(
    self,
    attr_checker: mock.MagicMock,
    git: mock.MagicMock,
    isdir: mock.MagicMock,
  ) -> None:
    attr_checker.side_effect = [False]
    isdir.return_value = False
    spec = attr.evolve(self.default_spec, recipes_path='recipes')

    git.side_effect = multi(
      *(
        [
          self.g(['init', 'dir']),
          self.g_ls_remote(),
        ]
        + self.g_metadata_calls(config=spec)
      )
    )

    result = fetch.GitBackend('dir', 'repo').commit_metadata('ref')
    self.assertEqual(
      result,
      fetch.CommitMetadata(
        revision='a' * 40,
        author_email='foo@example.com',
        commit_timestamp=1492131405,
        message_lines=('hello', 'world'),
        spec=spec,
        roll_candidate=False,
      ),
    )
    self.assertMultiDone(git)
    attr_checker.assert_called_with('a' * 40, set(['foo', 'bar']))

  @mock.patch('os.path.isdir')
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_commit_metadata_IRC_change(
    self,
    git: mock.MagicMock,
    isdir: mock.MagicMock,
  ) -> None:
    isdir.return_value = False
    spec = attr.evolve(self.default_spec, recipes_path='recipes')

    git.side_effect = multi(
      *(
        [
          self.g(['init', 'dir']),
          self.g_ls_remote(),
        ]
        + self.g_metadata_calls(config=spec, diff=tuple([IRC]))
      )
    )

    result = fetch.GitBackend('dir', 'repo').commit_metadata('ref')
    self.assertEqual(
      result,
      fetch.CommitMetadata(
        revision='a' * 40,
        author_email='foo@example.com',
        commit_timestamp=1492131405,
        message_lines=('hello', 'world'),
        spec=spec,
        roll_candidate=True,
      ),
    )
    self.assertMultiDone(git)

  @mock.patch('os.path.isdir')
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_commit_metadata_recipes_change(
    self,
    git: mock.MagicMock,
    isdir: mock.MagicMock,
  ) -> None:
    isdir.return_value = False
    spec = attr.evolve(self.default_spec, recipes_path='recipes')

    git.side_effect = multi(
      *(
        [self.g(['init', 'dir']), self.g_ls_remote()]
        + self.g_metadata_calls(config=spec, diff=tuple(['recipes/foo']))
      )
    )

    result = fetch.GitBackend('dir', 'repo').commit_metadata('ref')
    self.assertEqual(
      result,
      fetch.CommitMetadata(
        revision='a' * 40,
        author_email='foo@example.com',
        commit_timestamp=1492131405,
        message_lines=('hello', 'world'),
        spec=spec,
        roll_candidate=True,
      ),
    )
    self.assertMultiDone(git)

  @mock.patch('os.path.isdir')
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  @mock.patch(fetch.__name__ + '.gitattr_checker.AttrChecker.check_files')
  def test_commit_metadata_tagged_change(
    self,
    attr_checker: mock.MagicMock,
    git: mock.MagicMock,
    isdir: mock.MagicMock,
  ) -> None:
    attr_checker.side_effect = [True]
    isdir.return_value = False
    spec = attr.evolve(self.default_spec, recipes_path='recipes')

    git.side_effect = multi(
      *(
        [self.g(['init', 'dir']), self.g_ls_remote()]
        + self.g_metadata_calls(config=spec)
      )
    )

    result = fetch.GitBackend('dir', 'repo').commit_metadata('ref')
    self.assertEqual(
      result,
      fetch.CommitMetadata(
        revision='a' * 40,
        author_email='foo@example.com',
        commit_timestamp=1492131405,
        message_lines=('hello', 'world'),
        spec=spec,
        roll_candidate=True,
      ),
    )
    self.assertMultiDone(git)
    attr_checker.assert_called_with('a' * 40, set(['foo', 'bar']))

  @mock.patch('os.path.isdir')
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_commit_metadata_only_gitattributes_file(
    self,
    git: mock.MagicMock,
    isdir: mock.MagicMock,
  ) -> None:
    isdir.return_value = False
    spec = attr.evolve(self.default_spec, recipes_path='recipes')

    git.side_effect = multi(
      *(
        [self.g(['init', 'dir']), self.g_ls_remote()]
        + self.g_metadata_calls(config=spec, diff=['.gitattributes'])
      )
    )

    result = fetch.GitBackend('dir', 'repo').commit_metadata('ref')
    self.assertEqual(
      result,
      fetch.CommitMetadata(
        revision='a' * 40,
        author_email='foo@example.com',
        commit_timestamp=1492131405,
        message_lines=('hello', 'world'),
        spec=spec,
        roll_candidate=True,
      ),
    )
    self.assertMultiDone(git)

  @mock.patch('os.path.isdir')
  @mock.patch(fetch.__name__ + '.GitBackend._execute')
  def test_commit_metadata_only_gitattributes_file_2(
    self,
    git: mock.MagicMock,
    isdir: mock.MagicMock,
  ) -> None:
    isdir.return_value = False
    spec = attr.evolve(self.default_spec, recipes_path='recipes')

    git.side_effect = multi(
      *(
        [self.g(['init', 'dir']), self.g_ls_remote()]
        + self.g_metadata_calls(config=spec, diff=['subdir/.gitattributes'])
      )
    )

    result = fetch.GitBackend('dir', 'repo').commit_metadata('ref')
    self.assertEqual(
      result,
      fetch.CommitMetadata(
        revision='a' * 40,
        author_email='foo@example.com',
        commit_timestamp=1492131405,
        message_lines=('hello', 'world'),
        spec=spec,
        roll_candidate=True,
      ),
    )
    self.assertMultiDone(git)


class TestRepoLock(test_env.RecipeEngineUnitTest):
  def _assert_serializes_processes(
    self,
    holder_lock: Callable[[str], contextlib.AbstractContextManager[None]],
    waiter_module: str,
    waiter_attr: str,
  ) -> None:
    tmp = self.tempdir()
    repo_dir = os.path.join(tmp, 'missing', 'dep')
    waiter_dir = repo_dir + os.sep
    log_file = os.path.join(tmp, 'waiter.log')
    acquired_file = os.path.join(tmp, 'acquired')

    waiter_code = f'''
import importlib, logging, sys
sys.path.insert(0, {test_env.ROOT_DIR!r})
logging.basicConfig(filename={log_file!r}, level=logging.WARNING, force=True)
lock_fn = getattr(importlib.import_module({waiter_module!r}), {waiter_attr!r})
with lock_fn({waiter_dir!r}):
  with open({acquired_file!r}, 'w', encoding='utf-8') as f:
    f.write('waiter_acquired\\n')
'''
    with holder_lock(repo_dir):
      waiter = subprocess.Popen([sys.executable, '-c', waiter_code])
      try:
        deadline = time.monotonic() + 10.0
        while True:
          self.assertLess(
            time.monotonic(), deadline, 'waiter did not log lock contention'
          )
          self.assertIsNone(
            waiter.poll(), 'waiter exited while lock was still held'
          )
          self.assertFalse(os.path.exists(acquired_file))
          if os.path.exists(log_file):
            with open(log_file, encoding='utf-8') as f:
              if 'Waiting for lock' in f.read():
                break
          time.sleep(0.05)

        self.assertIsNone(waiter.poll())
        self.assertFalse(os.path.exists(acquired_file))
      except BaseException:
        if waiter.poll() is None:
          waiter.kill()
          waiter.wait()
        raise

    try:
      self.assertEqual(waiter.wait(timeout=10), 0)
    finally:
      if waiter.poll() is None:
        waiter.kill()
        waiter.wait()

    with open(acquired_file, encoding='utf-8') as f:
      self.assertEqual(f.read().splitlines(), ['waiter_acquired'])

  def test_fetch_holds_recipes_py_waits(self) -> None:
    self._assert_serializes_processes(fetch.repo_lock, 'recipes', '_repo_lock')

  def test_recipes_py_holds_fetch_waits(self) -> None:
    self._assert_serializes_processes(
      recipes._repo_lock, 'recipe_engine.internal.fetch', 'repo_lock'
    )

  def test_repo_lock_retry_and_error_handling(self) -> None:
    tmp = self.tempdir()
    repo_dir = os.path.join(tmp, 'dep')
    if sys.platform == 'win32':
      lock_target = 'msvcrt.locking'
      retry_errno = errno.EACCES
      non_retry_errnos = (errno.EPERM,)
    else:
      lock_target = 'fcntl.flock'
      retry_errno = errno.EAGAIN
      non_retry_errnos = (errno.EPERM, errno.EACCES)

    helpers: list[tuple[str, Callable[[str], Any], str, Any]] = [
      (
        'fetch.repo_lock',
        fetch.repo_lock,
        fetch.__name__ + '.gevent.sleep',
        fetch.LOGGER,
      ),
      (
        'recipes._repo_lock',
        recipes._repo_lock,
        'recipes.time.sleep',
        recipes.logging,
      ),
    ]
    for name, lock_fn, sleep_target, log_obj in helpers:
      for err_num in non_retry_errnos:
        with self.subTest(helper=name, case='non_retryable', errno=err_num):
          with (
            mock.patch('os.makedirs'),
            mock.patch('os.open', return_value=999) as m_open,
            mock.patch('os.close') as m_close,
            mock.patch('os.lseek'),
            mock.patch(
              lock_target, side_effect=OSError(err_num, 'fatal')
            ) as m_lock,
            mock.patch(sleep_target) as m_sleep,
          ):
            with self.assertRaises(OSError) as ctx:
              with lock_fn(repo_dir):
                self.fail('should not enter body')
            self.assertEqual(ctx.exception.errno, err_num)
            m_open.assert_called_once_with(
              os.path.abspath(repo_dir) + '.lock',
              os.O_CREAT | os.O_RDWR,
              0o666,
            )
            self.assertEqual(m_lock.call_count, 1)
            m_sleep.assert_not_called()
            m_close.assert_called_once_with(999)

      with self.subTest(helper=name, case='retry_then_succeed'):
        with (
          mock.patch('os.makedirs'),
          mock.patch('os.open', return_value=999),
          mock.patch('os.close') as m_close,
          mock.patch('os.lseek'),
          mock.patch(
            lock_target,
            side_effect=[
              OSError(retry_errno, 'busy 1'),
              OSError(retry_errno, 'busy 2'),
              None,
              None,
            ],
          ) as m_lock,
          mock.patch(sleep_target) as m_sleep,
          mock.patch.object(log_obj, 'warning') as m_log,
        ):
          entered = False
          with lock_fn(repo_dir):
            entered = True
          self.assertTrue(entered)
          self.assertEqual(m_lock.call_count, 4)
          self.assertEqual(m_sleep.call_args_list, [mock.call(0.1)] * 2)
          waiting_logs = [
            c
            for c in m_log.call_args_list
            if c.args and 'Waiting for lock' in str(c.args[0])
          ]
          self.assertEqual(len(waiting_logs), 1)
          m_close.assert_called_once_with(999)

      with self.subTest(helper=name, case='body_exception_unlocks'):
        with (
          mock.patch('os.makedirs'),
          mock.patch('os.open', return_value=999),
          mock.patch('os.close') as m_close,
          mock.patch('os.lseek'),
          mock.patch(lock_target) as m_lock,
        ):
          with self.assertRaisesRegex(RuntimeError, 'boom'):
            with lock_fn(repo_dir):
              raise RuntimeError('boom')
          self.assertEqual(m_lock.call_count, 2)
          m_close.assert_called_once_with(999)

  def test_git_backend_lock_reentrant_and_exception_cleanup(self) -> None:
    tmp = self.tempdir()
    repo_dir = os.path.join(tmp, 'dep')
    backend = fetch.GitBackend(repo_dir, 'https://example.com/dep.git')

    real_repo_lock = fetch.repo_lock
    enters = 0
    exits = 0

    @contextlib.contextmanager
    def spy_lock(path: str) -> Iterator[None]:
      nonlocal enters, exits
      enters += 1
      with real_repo_lock(path):
        try:
          yield
        finally:
          exits += 1

    with mock.patch.object(fetch, 'repo_lock', side_effect=spy_lock):
      with backend._lock():
        self.assertEqual((enters, exits), (1, 0))
        with backend._lock():
          self.assertEqual((enters, exits), (1, 0))
        self.assertEqual((enters, exits), (1, 0))
      self.assertEqual((enters, exits), (1, 1))
      self.assertEqual(backend._lock_depth, 0)

      with self.assertRaisesRegex(RuntimeError, 'single'):
        with backend._lock():
          self.assertEqual((enters, exits), (2, 1))
          raise RuntimeError('single')
      self.assertEqual((enters, exits), (2, 2))
      self.assertEqual(backend._lock_depth, 0)

      with self.assertRaisesRegex(RuntimeError, 'nested'):
        with backend._lock():
          with backend._lock():
            self.assertEqual((enters, exits), (3, 2))
            raise RuntimeError('nested')
      self.assertEqual((enters, exits), (3, 3))
      self.assertEqual(backend._lock_depth, 0)

      with backend._lock():
        self.assertEqual((enters, exits), (4, 3))
      self.assertEqual((enters, exits), (4, 4))

  def test_git_backend_lock_skips_none_url(self) -> None:
    tmp = self.tempdir()
    local_dir = os.path.join(tmp, 'local')
    local_backend = fetch.GitBackend(local_dir, None)
    with local_backend._lock():
      self.assertFalse(os.path.exists(local_dir + '.lock'))
      self.assertEqual(local_backend._lock_depth, 0)

  def test_git_backend_lock_greenlet_safe(self) -> None:
    tmp = self.tempdir()
    repo_dir = os.path.join(tmp, 'dep')
    backend = fetch.GitBackend(repo_dir, 'https://example.com/dep.git')

    # Two greenlets sharing one GitBackend instance serialize via _rlock.
    events: list[str] = []
    g1_entered = gevent.event.Event()

    def g1() -> None:
      with backend._lock():
        events.append('g1_enter')
        g1_entered.set()
        gevent.sleep(0.05)
        events.append('g1_exit')

    def g2() -> None:
      g1_entered.wait()
      with backend._lock():
        events.append('g2_enter')
        events.append('g2_exit')

    gevent.joinall([gevent.spawn(g1), gevent.spawn(g2)], raise_error=True)
    self.assertEqual(events, ['g1_enter', 'g1_exit', 'g2_enter', 'g2_exit'])

    # Two separate GitBackend instances on the same checkout_dir yield to the
    # gevent hub while waiting on repo_lock without deadlocking.
    b1 = fetch.GitBackend(repo_dir, 'https://example.com/dep.git')
    b2 = fetch.GitBackend(repo_dir, 'https://example.com/dep.git')
    cross_events: list[str] = []
    b1_entered = gevent.event.Event()

    def run_b1() -> None:
      with b1._lock():
        b1_entered.set()
        gevent.sleep(0.15)
        cross_events.append('b1_exit')

    def run_b2() -> None:
      b1_entered.wait()
      with b2._lock():
        cross_events.append('b2_enter')

    gevent.joinall(
      [gevent.spawn(run_b1), gevent.spawn(run_b2)], raise_error=True
    )
    self.assertEqual(cross_events, ['b1_exit', 'b2_enter'])

  def test_checkout_engine_holds_repo_lock(self) -> None:
    tmp = self.tempdir()
    recipes_path = os.path.join(tmp, 'infra', 'recipes')
    expected_engine_path = os.path.join(
      recipes_path, '.recipe_deps', 'recipe_engine'
    )
    locked_paths: list[str] = []
    git_calls: list[list[str]] = []
    is_locked = False

    @contextlib.contextmanager
    def fake_lock(path: str) -> Iterator[None]:
      nonlocal is_locked
      locked_paths.append(path)
      is_locked = True
      try:
        yield
      finally:
        is_locked = False

    def fake_git(args: list[str], **_kwargs: object) -> None:
      self.assertTrue(is_locked, f'git called without _repo_lock: {args}')
      git_calls.append(args)

    dep = recipes.EngineDep(
      url='https://example.googlesource.com/recipes-py',
      revision='a' * 40,
      branch='refs/heads/main',
    )
    with (
      mock.patch.object(recipes, 'parse', return_value=(dep, recipes_path)),
      mock.patch.object(recipes, '_repo_lock', side_effect=fake_lock),
      mock.patch.object(recipes, '_git_check_call', side_effect=fake_git),
    ):
      result = recipes.checkout_engine(
        None, tmp, os.path.join(tmp, 'infra', 'config', 'recipes.cfg')
      )

    self.assertEqual(result, expected_engine_path)
    self.assertEqual(locked_paths, [expected_engine_path])
    self.assertFalse(is_locked)
    self.assertGreater(len(git_calls), 0)


class TestGitShallowIntegration(test_env.RecipeEngineUnitTest):
  def setUp(self) -> None:
    super().setUp()
    fetch.Backend._GIT_METADATA_CACHE = {}

  def _git(self, repo: str, *args: str) -> str:
    return subprocess.check_output(
      ['git', '-C', repo, *args], text=True
    ).strip()

  def _commit(self, repo: str, msg: str) -> str:
    self._git(repo, 'add', '.')
    self._git(repo, 'commit', '-q', '-m', msg)
    return self._git(repo, 'rev-parse', 'HEAD')

  def _make_upstream_with_recipe_commit(self) -> tuple[str, str, str, str]:
    tmp = self.tempdir()
    upstream = os.path.join(tmp, 'upstream')
    client = os.path.join(tmp, 'client')
    subprocess.check_call(['git', 'init', '-q', '-b', 'main', upstream])
    self._git(upstream, 'config', 'user.email', 'test@example.com')
    self._git(upstream, 'config', 'user.name', 'Test User')
    self._git(upstream, 'config', 'uploadpack.allowAnySHA1InWant', 'true')

    cfg_path = os.path.join(upstream, IRC)
    os.makedirs(os.path.dirname(cfg_path))
    with open(cfg_path, 'w', encoding='utf-8') as f:
      json.dump(
        {'api_version': 2, 'repo_name': 'dep', 'recipes_path': 'recipes'},
        f,
      )
    rev1 = self._commit(upstream, 'c1')

    # Touch a file inside recipes_path so rev2 IS a roll candidate. Without
    # unshallowing, rev2 is a shallow boundary commit (parentless), so
    # `git diff-tree` without `--root` outputs nothing and roll_candidate would
    # erroneously be False.
    os.makedirs(os.path.join(upstream, 'recipes'))
    with open(
      os.path.join(upstream, 'recipes', 'foo.py'), 'w', encoding='utf-8'
    ) as f:
      f.write('# hello\n')
    rev2 = self._commit(upstream, 'c2')
    return upstream, client, rev1, rev2

  def test_shallow_checkout_and_unshallow_updates(self) -> None:
    upstream, client, rev1, rev2 = self._make_upstream_with_recipe_commit()
    with open(
      os.path.join(upstream, 'recipes', 'foo.py'), 'w', encoding='utf-8'
    ) as f:
      f.write('# hello again\n')
    rev3 = self._commit(upstream, 'c3')

    backend = fetch.GitBackend(client, 'file://' + upstream)
    backend.checkout('refs/heads/main', rev1)
    self.assertTrue(os.path.isfile(os.path.join(client, '.git', 'shallow')))

    # Switching the existing shallow checkout to rev3 stays shallow and puts
    # the remote tip rev3 locally without rev2, so updates() must unshallow via
    # `self._is_shallow()` even though `self._has_rev(rev3)` is True.
    backend.checkout('refs/heads/main', rev3)
    self.assertTrue(os.path.isfile(os.path.join(client, '.git', 'shallow')))

    updates = backend.updates('refs/heads/main', rev1)
    self.assertFalse(os.path.isfile(os.path.join(client, '.git', 'shallow')))
    self.assertEqual([u.revision for u in updates], [rev2, rev3])
    self.assertTrue(all(u.roll_candidate for u in updates))

  def test_shallow_commit_metadata_unshallows_with_unborn_head(self) -> None:
    upstream, client, _, rev2 = self._make_upstream_with_recipe_commit()

    # Point remote HEAD to a nonexistent branch to exercise unborn HEAD.
    self._git(upstream, 'symbolic-ref', 'HEAD', 'refs/heads/unborn')

    repo_url = 'file://' + upstream
    backend = fetch.GitBackend(client, repo_url)
    backend.checkout('refs/heads/main', rev2)
    self.assertTrue(os.path.isfile(os.path.join(client, '.git', 'shallow')))

    meta = backend.commit_metadata(rev2)
    self.assertFalse(os.path.isfile(os.path.join(client, '.git', 'shallow')))
    self.assertEqual(meta.revision, rev2)
    self.assertTrue(meta.roll_candidate)
    self.assertIn(rev2, fetch.Backend._GIT_METADATA_CACHE[repo_url])


class TestCheckoutEngine(test_env.RecipeEngineUnitTest):
  _URL = 'https://example.googlesource.com/recipes-py'

  def _write_cfg(self, repo_root: str, revision: str) -> str:
    cfg_path = os.path.join(repo_root, IRC)
    os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
    with open(cfg_path, 'w', encoding='utf-8') as f:
      json.dump(
        {
          'api_version': 2,
          'repo_name': 'main',
          'deps': {
            'recipe_engine': {
              'url': self._URL,
              'branch': 'refs/heads/main',
              'revision': revision,
            }
          },
        },
        f,
      )
    return cfg_path

  def _run_checkout_engine(
    self,
    revision: str,
    *,
    shallow: bool = False,
    fail_shallow: bool = False,
    fail_diff: bool = False,
  ) -> tuple[str, list[list[str]]]:
    tmp = self.tempdir()
    cfg_path = self._write_cfg(tmp, revision)
    engine_path = os.path.join(tmp, '.recipe_deps', 'recipe_engine')
    if shallow:
      engine_git_dir = os.path.join(engine_path, '.git')
      os.makedirs(engine_git_dir)
      with open(
        os.path.join(engine_git_dir, 'shallow'), 'w', encoding='utf-8'
      ) as f:
        f.write('b' * 40 + '\n')

    calls: list[list[str]] = []

    def fake_git(args: list[str], **_kwargs: object) -> None:
      calls.append(args)
      if args[0] == 'rev-parse':
        raise CPE(1, 'git')
      if fail_shallow and args[:3] == ['fetch', '--quiet', '--depth=1']:
        raise CPE(128, 'git')
      if fail_diff and args[0] == 'diff':
        raise CPE(1, 'git')

    with mock.patch.object(recipes, '_git_check_call', side_effect=fake_git):
      recipes.checkout_engine(None, tmp, cfg_path)

    return engine_path, calls

  def test_shallow_fetch_and_clean_qxdf(self) -> None:
    engine_path, calls = self._run_checkout_engine('a' * 40, fail_diff=True)
    self.assertEqual(
      calls,
      [
        ['init', engine_path],
        ['rev-parse', '--verify', 'a' * 40 + '^{commit}'],
        ['fetch', '--quiet', '--depth=1', self._URL, 'a' * 40],
        ['diff', '--quiet', 'a' * 40],
        ['reset', '-q', '--hard', 'a' * 40],
        ['clean', '-qxdf'],
      ],
    )

  def test_fallback_unshallows_when_shallow(self) -> None:
    engine_path, calls = self._run_checkout_engine(
      'a' * 40, shallow=True, fail_shallow=True
    )
    self.assertEqual(
      calls,
      [
        ['init', engine_path],
        ['rev-parse', '--verify', 'a' * 40 + '^{commit}'],
        ['fetch', '--quiet', '--depth=1', self._URL, 'a' * 40],
        ['fetch', '--quiet', '--unshallow', self._URL, 'refs/heads/main'],
        ['diff', '--quiet', 'a' * 40],
      ],
    )

  def test_fallback_non_shallow_omits_unshallow(self) -> None:
    engine_path, calls = self._run_checkout_engine('a' * 40, fail_shallow=True)
    self.assertEqual(
      calls,
      [
        ['init', engine_path],
        ['rev-parse', '--verify', 'a' * 40 + '^{commit}'],
        ['fetch', '--quiet', '--depth=1', self._URL, 'a' * 40],
        ['fetch', '--quiet', self._URL, 'refs/heads/main'],
        ['diff', '--quiet', 'a' * 40],
      ],
    )

  def test_empty_revision_skips_shallow_fetch(self) -> None:
    engine_path, calls = self._run_checkout_engine('')
    self.assertEqual(
      calls,
      [
        ['init', engine_path],
        ['rev-parse', '--verify', '^{commit}'],
        ['fetch', '--quiet', self._URL, 'refs/heads/main'],
        ['diff', '--quiet', ''],
      ],
    )


if __name__ == '__main__':
  test_env.main()
