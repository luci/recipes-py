# Copyright 2013 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

"""Mockable system platform identity functions."""

from __future__ import annotations

from RECIPE_MODULES.recipe_engine import platform as platform_mod

import platform
import sys

import psutil

from recipe_engine import recipe_api


def norm_bits(arch: str | int) -> int:
  return 64 if '64' in str(arch) else 32


def get_arch() -> str:
  arch = platform.machine()
  return 'arm' if ('arm' in arch or 'aarch' in arch) else 'intel'


class PlatformApi(recipe_api.RecipeApi):
  """
  Provides host-platform-detection properties.

  Mocks:
    * name (str): A value equivalent to something that might be returned by
      sys.platform.
    * bits (int): Either 32 or 64.
  """

  test_api: platform_mod.TEST_API

  def initialize(self) -> None:
    self._name = PlatformApi.normalize_platform_name(sys.platform)

    self._arch = get_arch()
    self._bits = norm_bits(platform.machine())

    if self._test_data.enabled:
      assert isinstance(self._test_data, recipe_api.ModuleTestData)
      # Default to linux/64, unless test case says otherwise.
      self._name = PlatformApi.normalize_platform_name(
        self._test_data.get('name', 'linux')
      )
      self._bits = norm_bits(self._test_data.get('bits', 64))
      self._arch = self._test_data.get('arch', 'intel')

      # cpu_count, memory_bytes should match the values in
      #  recipe_engine/internal/test/execute_test_case.py
      self._num_logical_cores = 8
      self._memory_bytes = 16 * (1024**3)
    else:  # pragma: no cover
      # platform.machine is based on running kernel. It's possible to use 64-bit
      # kernel with 32-bit userland, e.g. to give linker slightly more memory.
      # Distinguish between different userland bitness by querying
      # the python binary.
      if (
        self._name == 'linux'
        and self._bits == 64
        and platform.architecture()[0] == '32bit'
      ):
        self._bits = 32
      # On Mac, the inverse of the above is true: the kernel is 32-bit but the
      # CPU and userspace both are capable of running 64-bit programs.
      elif (
        self._name == 'mac'
        and self._bits == 32
        and platform.architecture()[0] == '64bit'
      ):
        self._bits = 64

      self._num_logical_cores = psutil.cpu_count(True)
      self._memory_bytes = psutil.virtual_memory().total

  @property
  def is_win(self) -> bool:
    """Returns True iff the recipe is running on Windows."""
    return self.name == 'win'

  @property
  def is_mac(self) -> bool:
    """Returns True iff the recipe is running on OS X."""
    return self.name == 'mac'

  @property
  def is_linux(self) -> bool:
    """Returns True iff the recipe is running on Linux."""
    return self.name == 'linux'

  @property
  def name(self) -> str:
    """Returns the current platform name which will be in:
    * win
    * mac
    * linux
    """
    return self._name

  @property
  def bits(self) -> int:
    """Returns the bitness of the userland for the current system (either 32 or
    64 bit).

    TODO: If anyone needs to query for the kernel bitness, another accessor
    should be added.
    """
    return self._bits

  @property
  def arch(self) -> str:
    """Returns the current CPU architecture.

    Can return "arm" or "intel".
    """
    return self._arch

  @property
  def total_memory(self) -> int:
    """The total physical memory in MiB.

    Return type is int.
    This is equivalent to `psutil.virtual_memory().total / (1024 ** 2)`.
    """
    return self._memory_bytes // (1024**2)

  @property
  def cpu_count(self) -> int:
    """The number of logical CPU cores (i.e. including hyper-threaded cores),
    according to `psutil.cpu_count(True)`."""
    assert self._num_logical_cores is not None
    return self._num_logical_cores

  @staticmethod
  def normalize_platform_name(plat: str) -> str:
    """One of python's sys.platform values -> 'win', 'linux' or 'mac'."""
    if plat.startswith('linux'):
      return 'linux'
    elif plat.startswith(('win', 'cygwin')):
      return 'win'
    elif plat.startswith(('darwin', 'mac')):
      return 'mac'
    else:  # pragma: no cover
      raise ValueError(f"Don't understand platform {plat!r}")
