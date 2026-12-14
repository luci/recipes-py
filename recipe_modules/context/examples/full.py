# Copyright 2017 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

from __future__ import annotations

from collections.abc import Iterator
from recipe_engine import recipe_test_api

from recipe_engine import recipe_api, config  # noqa: F401

from PB.go.chromium.org.luci.lucictx.sections import Deadline

from dataclasses import dataclass
from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi
from RECIPE_MODULES.recipe_engine import (
  context,
  path,
  raw_io,
  step,
  time,
)


@dataclass
class DEPS(RecipeScriptApi):
  context: context.API
  path: path.API
  raw_io: raw_io.API
  step: step.API
  time: time.API


def RunSteps(api: DEPS) -> None:
  api.step('default step', ['bash', '-c', 'echo default!'])

  noop_context = {}
  with api.context(**noop_context):
    # nothing happens! this is exactly the same as above, but this optimization
    # is helpful when recipes need to calculate contextual values.
    api.step('default step', ['bash', '-c', 'echo default!'])

  # can change cwd
  api.step('mk subdir', ['mkdir', '-p', 'subdir'])
  with api.context(cwd=api.path.start_dir / 'subdir'):
    api.step('subdir step', ['bash', '-c', 'pwd'])
    api.step('other subdir step', ['bash', '-c', 'echo hi again!'])

  # can set envvars, and path prefix.
  pants = api.path.start_dir / 'pants'
  shirt = api.path.start_dir / 'shirt'
  with api.context(env={'FOO': 'bar'}):
    api.step('env step', ['bash', '-c', 'echo $FOO'])

    with api.context(env_prefixes={'FOO': [pants, shirt]}):
      api.step('env step with prefix', ['bash', '-c', 'echo $FOO'])

  # Path prefix won't append empty environment variables.
  with api.context(env={'FOO': ''}, env_prefixes={'FOO': [pants, shirt]}):
    result = api.step(  # noqa: F841
      'env prefixes with empty value', ['bash', '-c', 'echo $FOO']
    )

  # %-formats are errors (for now). Double-% escape them.
  bad_examples = ['%format', '%s']
  for example in bad_examples:
    try:
      with api.context(env={'BAD': example}):
        assert False  # pragma: no cover
    except ValueError:
      pass

  # this is fine though:
  with api.context(env={'FINE': '%%format'}):
    pass

  # Adjusting deadlines; default is "0" deadline in tests, 30s grace period.
  # Tests display timeout==deadline.

  # low-level method
  now = api.time.time()
  with api.context(deadline=Deadline(soft_deadline=now + 20, grace_period=30)):
    api.step('20 sec deadline', ['bash', '-c', 'echo default!'])

    try:
      with api.context(
        deadline=Deadline(soft_deadline=now + 30, grace_period=30)
      ):
        assert False  # pragma: no cover
    except ValueError:
      # cannot increase grace_period
      pass

    with api.context(
      deadline=Deadline(soft_deadline=now + 20, grace_period=10)
    ):
      api.step('and 10 sec grace_period', ['bash', '-c', 'echo default!'])

      try:
        with api.context(
          deadline=Deadline(soft_deadline=now + 20, grace_period=30)
        ):
          assert False  # pragma: no cover
      except ValueError:
        # cannot increase grace_period
        pass


def GenTests(api: RecipeTestApi) -> Iterator[recipe_test_api.TestData]:
  yield api.test('basic')
