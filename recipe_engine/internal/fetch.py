# Copyright 2017 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

from __future__ import annotations

import collections
import contextlib
import errno
import functools
import logging
import os
import re
import sys
from collections.abc import Callable
from collections.abc import Iterator
from typing import Concatenate
from typing import ParamSpec
from typing import TypeVar

import gevent
import gevent.lock
from gevent import subprocess

from . import exceptions
from . import gitattr_checker
from . import simple_cfg

if sys.platform == 'win32':
  import msvcrt

  def _flock(fd: int) -> bool:
    try:
      os.lseek(fd, 0, os.SEEK_SET)
      msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
      return True
    except OSError as exc:
      if exc.errno != errno.EACCES:
        raise
      return False

  def _funlock(fd: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
  import fcntl

  _LOCK_RETRY_ERRNOS = (
    errno.EAGAIN,
    getattr(errno, 'EWOULDBLOCK', errno.EAGAIN),
  )

  def _flock(fd: int) -> bool:
    try:
      fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
      return True
    except OSError as exc:
      if exc.errno not in _LOCK_RETRY_ERRNOS:
        raise
      return False

  def _funlock(fd: int) -> None:
    fcntl.flock(fd, fcntl.LOCK_UN)


LOGGER = logging.getLogger(__name__)


@contextlib.contextmanager
def repo_lock(checkout_dir: str) -> Iterator[None]:
  """Acquires an exclusive advisory file lock for checkout_dir.

  Uses a sibling `<checkout_dir>.lock` file so the lock exists before `git init`
  and is not removed by `git clean` inside checkout_dir.

  Must stay in sync with `_repo_lock` in `recipes.py` (especially the
  `<abspath(path)>.lock` path convention) so standalone `recipes.py` and
  `GitBackend` serialize `recipe_engine` checkouts.
  """
  lock_path = os.path.abspath(checkout_dir) + '.lock'
  os.makedirs(os.path.dirname(lock_path), exist_ok=True)
  fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o666)
  try:
    if not _flock(fd):
      LOGGER.warning('Waiting for lock %s', lock_path)
      gevent.sleep(0.1)
      while not _flock(fd):
        gevent.sleep(0.1)
    try:
      yield
    finally:
      _funlock(fd)
  finally:
    os.close(fd)


_P = ParamSpec('_P')
_R = TypeVar('_R')


def _locked(
  fn: Callable[Concatenate[GitBackend, _P], _R],
) -> Callable[Concatenate[GitBackend, _P], _R]:
  @functools.wraps(fn)
  def wrapper(self: GitBackend, *args: _P.args, **kwargs: _P.kwargs) -> _R:
    with self._lock():
      return fn(self, *args, **kwargs)

  return wrapper


# revision (str): the revision of this commit (i.e. hash)
# author_email (str|None): the email of the author of this commit
# commit_timestamp (int): the unix commit timestamp for this commit
# message_lines (tuple(str)): the message of this commit
# spec (SimpleRecipesCfg): the parsed infra/config/recipes.cfg file or None.
# roll_candidate (bool): if this commit contains changes which are known to
#   affect the behavior of the recipes (i.e. modifications within recipe_path
#   and/or modifications to recipes.cfg)
CommitMetadata = collections.namedtuple(
  '_CommitMetadata',
  'revision author_email commit_timestamp message_lines spec roll_candidate',
)


class Backend:
  def __init__(self, checkout_dir: str, repo_url: str | None) -> None:
    """
    Args:
      checkout_dir (str): native absolute path to local directory that this
        Backend will manage.
      repo_url (str|None): url to remote repository that this Backend will
        connect to. If None, then the repo will be assumed to exist at
        checkout_dir and all write operations will be disabled.
    """
    self.checkout_dir = checkout_dir
    self.repo_url = repo_url

  ### shared public implementations, do not override

  # This is a simple mapping of
  #   repo_url -> git_revision -> commit_metadata()
  # It only holds cache entries for git commits (e.g. sha1 hashes)
  _GIT_METADATA_CACHE: dict[str, dict[str, CommitMetadata]] = {}

  # This matches git commit hashes.
  _COMMIT_RE = re.compile(r'^[a-fA-F0-9]{40}$')

  def commit_metadata(self, refspec: str) -> CommitMetadata:
    """Cached version of _commit_metadata_impl.

    The refspec will be resolved if it's not absolute.

    Returns (CommitMetadata).
    """
    revision = self.resolve_refspec(refspec)
    key = self.repo_url
    if key is None:
      key = self.checkout_dir
    cache = self._GIT_METADATA_CACHE.setdefault(key, {})
    if revision not in cache:
      cache[revision] = self._commit_metadata_impl(revision)
    return cache[revision]

  @classmethod
  def is_resolved_revision(cls, revision: str) -> re.Match[str] | None:
    return cls._COMMIT_RE.match(revision)

  @classmethod
  def assert_resolved(cls, revision: str) -> None:
    if not cls.is_resolved_revision(revision):
      raise exceptions.UnresolvedRefspec('unresolved refspec %r' % revision)

  def resolve_refspec(self, refspec: str) -> str:
    if self.is_resolved_revision(refspec):
      return refspec
    return self._resolve_refspec_impl(refspec)

  def updates(self, refspec: str, revision: str) -> list[CommitMetadata]:
    """Returns a list of revisions contained in |refspec| starting after
    |revision|.

    Returns list(CommitMetadata) - The commit metadata in the range
      (revision,refspec].
    """
    assert not self.is_resolved_revision(refspec)
    self.assert_resolved(revision)
    return self._updates_impl(refspec, revision)

  ### direct overrides. These are public methods which must be overridden.

  def fetch(self, refspec: str) -> None:
    """Does a fetch for the provided refspec (e.g. get all data from remote), if
    this backend supports it. Otherwise does nothing.

    Args:
      refspec (str) - a git refspec which is resolvable on the
        remote git repo, e.g. 'refs/heads/main', 'deadbeef...face', etc.
    """
    raise NotImplementedError()

  def checkout(self, refspec: str, revision: str | None = None) -> None:
    """Checks out given |repo| at |refspec| to |checkout_dir|.

    Args:
      refspec (str) - a git refspec which is resolvable on the
        remote git repo, e.g. 'refs/heads/main', etc. This will be used to
        fetch if the local git repo doesn't have `revision`.
      revision (str|None) - The git revision to checkout. If None, fetch will
        do an ls-remote operation to resolve `refspec` to its current revision.
    """
    # TODO(iannucci): Alter the contract for this method so that it only checks
    # out the files referred to according to the rules that the bundle
    # subcommand uses.
    raise NotImplementedError()

  def cat_file(self, revision: str, file_path: str) -> str:
    """Returns the bytes of the given |file_path| in |revision|.

    Args:
      revision (str) - The revision to cat the file from.
      file_path (str) - The git path for the file (from the root of the repo).

    Returns the file contents as a str.
    """
    raise NotImplementedError()

  def ls_files(self, *args: str) -> str:
    """Returns the stdout from `git ls-files *args` in this repo.

    Args:
      args (List[str]) - Additional arguments to pass to ls_files.

    Returns the stdout of the command.
    """
    raise NotImplementedError()

  ### private overrides. Override these in the implementations, but don't call
  ### externally.

  def _updates_impl(
    self,
    revision: str,
    other_revision: str,
  ) -> list[CommitMetadata]:
    """Returns a list of revisions |revision| through |other_revision|. This
    includes |revision| and |other_revision|.

    Args:
      revision (str) - the first git commit
      other_revision (str) - the second git commit

    Returns list(CommitMetadata) - The commit metadata in the range
      [revision,other_revision].
    """
    raise NotImplementedError()

  def _resolve_refspec_impl(self, refspec: str) -> str:
    """Resolves the refspec to it's current REMOTE value.

    This must resolve to the remote value even when using a local clone (i.e.
    GitBackend).

    Args:
      refspec (str) - a git refspec which is resolvable on the
        remote git repo, e.g. 'refs/heads/main', 'deadbeef...face', etc.

    Returns (str) - The git commit for the given refspec.
    """
    raise NotImplementedError()

  def _commit_metadata_impl(self, revision: str) -> CommitMetadata:
    """Returns CommitMetadata for commit |revision|."""
    raise NotImplementedError()


class GitBackend(Backend):
  """GitBackend uses a local git checkout."""

  if sys.platform.startswith(('win', 'cygwin')):
    GIT_BINARY = 'git.bat'
  else:
    GIT_BINARY = 'git'

  def __init__(self, checkout_dir: str, repo_url: str | None) -> None:
    super().__init__(checkout_dir, repo_url)
    self._did_ensure = False
    self._rlock = gevent.lock.RLock()
    self._lock_depth = 0
    self._resolved_refspecs: dict[str, str] = {}
    self._gitattr_checker = gitattr_checker.AttrChecker(self.checkout_dir)

  @contextlib.contextmanager
  def _lock(self) -> Iterator[None]:
    if self.repo_url is None:
      yield
      return
    with self._rlock:
      self._lock_depth += 1
      try:
        if self._lock_depth == 1:
          with repo_lock(self.checkout_dir):
            yield
        else:
          yield
      finally:
        self._lock_depth -= 1

  def _git(self, *args: str) -> str:
    """Runs a git command.

    Will automatically set low speed limit/time, and cd into the checkout_dir.

    Args:
      *args (str) - The list of command arguments to pass to git.

    Raises GitFetchError on failure.
    """
    if self.GIT_BINARY.endswith('.bat'):
      # On the esteemed Windows Operating System, '^' is an escape character.
      # Since .bat files are running cmd.exe under the hood, they interpret this
      # escape character. We need to ultimately get a single ^, so we need two
      # ^'s for when we invoke the .bat, and each of those needs to be escaped
      # when the bat ultimately invokes the git.exe binary. This leaves us with
      # a total of 4x the ^'s that we originally wanted. Hooray.
      cmd_args = [a.replace('^', '^^^^') for a in args]
    else:
      cmd_args = list(args)

    cmd = [
      self.GIT_BINARY,
      '-c',
      'advice.detachedHead=false',  # to avoid spamming logs
      '-C',
      self.checkout_dir,
    ] + cmd_args

    try:
      return self._execute(*cmd)
    except subprocess.CalledProcessError as e:
      raise exceptions.GitFetchError('%r failed: %s: %s' % (cmd, e, e.output))

  def _execute(self, *args: str) -> str:
    """Runs a raw command. Separate so it's easily mockable."""
    LOGGER.info('Running: %s', args)

    process = subprocess.Popen(
      args, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    output, stderr = process.communicate()
    retcode = process.poll()
    if retcode:
      if output and stderr:
        new_output = 'STDOUT\n%s\nSTDERR\n%s' % (output, stderr)
      else:
        new_output = output or stderr
      raise subprocess.CalledProcessError(retcode, args, new_output)
    return output.decode('utf-8')

  def _ensure_local_repo_exists(self) -> None:
    """Ensures that self.checkout_dir is a valid git repository.

    Safe to call multiple times. If this is successful, the GitBackend will not
    try to re-initialize the checkout_dir again.

    Raises GitFetchError if it detected that checkout_dir is likely not a valid
    git repo.
    """
    if self._did_ensure:
      return
    if not os.path.isdir(os.path.join(self.checkout_dir, '.git')):
      try:
        # Note that it's safe to re-init an existing git repo. This should allow
        # us to switch between GitBackend and other Backends.
        self._execute(self.GIT_BINARY, 'init', self.checkout_dir)
        self._did_ensure = True
      except subprocess.CalledProcessError as e:
        raise exceptions.GitFetchError(False, 'Git "init" failed: %s' % e)

  def _is_shallow(self) -> bool:
    """Returns True iff the on-disk repo is a shallow clone."""
    return os.path.isfile(os.path.join(self.checkout_dir, '.git', 'shallow'))

  def _has_rev(self, revision: str) -> bool:
    """Returns True iff the on-disk repo has the given revision."""
    self.assert_resolved(revision)
    try:
      self._git('cat-file', '-e', '%s^{commit}' % revision)
      return True
    except exceptions.GitFetchError:
      return False

  def _fetch_shallow(self, revision: str) -> None:
    if self.repo_url is None:
      raise ValueError(
        'cannot call GitBackend._fetch_shallow without a `repo_url`'
      )
    self._ensure_local_repo_exists()
    self.assert_resolved(revision)

    LOGGER.info('shallow fetching %s @ %s', self.repo_url, revision)
    self._git('fetch', '--depth=1', self.repo_url, revision)

  ### Backend implementations

  @_locked
  def fetch(self, refspec: str) -> None:
    if self.repo_url is None:
      raise ValueError('cannot call GitBackend.fetch without a `repo_url`')
    self._ensure_local_repo_exists()

    was_shallow = self._is_shallow()
    args = ['fetch']
    if was_shallow:
      args.append('--unshallow')
    args.append(self.repo_url)

    LOGGER.info('fetching %s', self.repo_url)
    if not self.is_resolved_revision(refspec):
      self._git(*args, refspec)
    elif was_shallow:
      try:
        self._git(*args, refspec)
      except exceptions.GitFetchError:
        self._git(*args)
    else:
      self._git(*args)

    if was_shallow:
      if (cache := Backend._GIT_METADATA_CACHE.get(self.repo_url)) is not None:
        cache.clear()

  @_locked
  def checkout(self, refspec: str, revision: str | None = None) -> None:
    if not revision:
      revision = self.resolve_refspec(refspec)

    LOGGER.info(
      'Checking out %r in %s (%s)', revision, self.checkout_dir, self.repo_url
    )
    self._ensure_local_repo_exists()

    if not self._has_rev(revision):
      try:
        self._fetch_shallow(revision)
      except exceptions.GitFetchError:
        self.fetch(refspec)

    # reset touches index.lock which is problematic when multiple processes are
    # accessing the recipes at the same time. To allieviate this, we do a quick
    # diff, which will exit if `revision` is not already checked out.
    try:
      self._git('diff', '--quiet', revision)
    except exceptions.GitFetchError:
      # Locked recipes.py / GitBackend callers are serialized by repo_lock, so
      # a leftover index.lock here is either from a killed prior attempt or an
      # external process not using repo_lock. Removing it unblocks recovery
      # after a crashed git reset (though it may still fail on Windows).
      index_lock = os.path.join(self.checkout_dir, '.git', 'index.lock')
      try:
        os.remove(index_lock)
      except OSError as exc:
        if exc.errno != errno.ENOENT:
          LOGGER.warning(
            'failed to remove %r, reset will fail: %s', index_lock, exc
          )
      self._git('reset', '-q', '--hard', revision)

  def cat_file(self, revision: str, file_path: str) -> str:
    self.assert_resolved(revision)
    return self._git('cat-file', 'blob', '%s:%s' % (revision, file_path))

  def ls_files(self, *args: str) -> str:
    return self._git('ls-files', *args)

  @_locked
  def _updates_impl(self, refspec: str, revision: str) -> list[CommitMetadata]:
    other_revision = self._resolve_refspec_impl(refspec)
    if self._is_shallow() or not self._has_rev(other_revision):
      self.fetch(refspec)
    args = [
      'rev-list',
      '--reverse',
      '--topo-order',
      '%s..%s' % (revision, other_revision),
    ]
    return [
      self.commit_metadata(rev)
      for rev in self._git(*args).strip().split('\n')
      if bool(rev)
    ]

  @_locked
  def _resolve_refspec_impl(self, refspec: str) -> str:
    self._ensure_local_repo_exists()
    rslt = self._resolved_refspecs.get(refspec)
    if rslt is None:
      # Can return e.g.
      #
      #   b4a1b1365895c5962fb3654aff61290be2a492ed	HEAD
      #   39bbb4e3749b0a9ebc6cb36d8b679b147e4ed270	refs/remotes/origin/HEAD
      #
      # So we need the 'splitlines' bit too.
      source = self.repo_url if self.repo_url is not None else '.'
      mapping = {
        ref: csum
        for csum, ref in (
          l.split()
          for l in self._git('ls-remote', source, refspec).splitlines()  # noqa: E741
        )
      }
      rslt = mapping[refspec]
      assert self.is_resolved_revision(rslt), repr(rslt)
      # Cache the refspec so that the candidate algorithm isn't repeatedly doing
      # network traffic for the same ref. If there's no repo URL, this is either
      # a local override and doesn't require network traffic or it's a fake
      # backend for tests, which would intentionally be mutating the remote
      # state.
      if self.repo_url is not None:
        self._resolved_refspecs[refspec] = rslt
    return rslt

  @_locked
  def _commit_metadata_impl(self, revision: str) -> CommitMetadata:
    self.assert_resolved(revision)
    if self._is_shallow() and self.repo_url is not None:
      self.fetch(revision)

    # show
    #   %`author Email`
    #   %`newline`
    #   %`commit time`
    #   %`newline`
    #   %`Body`
    meta = (
      self._git('show', '-s', '--format=%aE%n%ct%n%B', revision)
      .rstrip('\n')
      .splitlines()
    )

    try:
      spec = simple_cfg.SimpleRecipesCfg.from_json_string(
        self.cat_file(revision, simple_cfg.RECIPES_CFG_LOCATION_REL)
      )
    except exceptions.GitFetchError:
      spec = None
    except ValueError:  # commit with unparsable recipes.cfg
      spec = None

    # check diff to see if it touches anything interesting.
    changed_files = set(
      self._git(
        'diff-tree', '-r', '--no-commit-id', '--name-only', '%s^!' % revision
      ).splitlines()
    )

    recipes_path = spec.recipes_path if spec else ''

    has_interesting_changes = (
      simple_cfg.RECIPES_CFG_LOCATION_REL in changed_files
      or any(f.startswith(recipes_path) for f in changed_files)
      or any(f.split('/')[-1] == '.gitattributes' for f in changed_files)
      or self._gitattr_checker.check_files(revision, changed_files)
    )

    return CommitMetadata(
      revision,
      meta[0],
      int(meta[1]),
      tuple(meta[2:]),
      spec,
      has_interesting_changes,
    )
