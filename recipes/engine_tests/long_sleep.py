# Copyright 2021 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

"""Simple recipe which sleeps in a subprocess forever to facilitate early
termination tests."""

from __future__ import annotations

from collections.abc import Iterator
from recipe_engine import recipe_test_api

from dataclasses import dataclass
from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi
from RECIPE_MODULES.recipe_engine import (
  futures,
  properties,
  step,
)


@dataclass
class DEPS(RecipeScriptApi):
  futures: futures.API
  properties: properties.API
  step: step.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  properties: properties.TEST_API


from recipe_engine import recipe_api  # noqa: E402
from recipe_engine.post_process import DropExpectation  # noqa: E402
from recipe_engine.internal import exceptions  # noqa: E402

from PB.recipes.recipe_engine.engine_tests import long_sleep  # noqa: E402

PROPERTIES = long_sleep.InputProperties


def RunSteps(api: DEPS, props: long_sleep.InputProperties) -> None:
  def _inner() -> None:
    try:
      api.step('sleep a bit', ['sleep', '360'], timeout=5)
    except api.step.StepFailure as ex:
      assert ex.had_timeout

  fut = api.futures.spawn_immediate(_inner)
  try:
    try:
      api.step('sleep forever', ['sleep', '360'])
    except (api.step.StepFailure, exceptions.CancelledBuild) as ex:
      assert recipe_api.was_cancelled(ex)
      if props.HasField('check_retcode'):
        assert isinstance(ex, recipe_api.StepFailure)
        check_retcode = props.check_retcode
        expected = (
          check_retcode.retcode if check_retcode.HasField('retcode') else None
        )
        assert ex.retcode == expected, f'expected {expected}, got {ex.retcode}'
      if not props.recover:
        raise
  finally:
    fut.exception()


def GenTests(api: TEST_DEPS) -> Iterator[recipe_test_api.TestData]:
  yield api.test(
    'basic',
    api.properties(check_retcode={}),
    api.step_data('sleep a bit', times_out_after=10),
    api.step_data('sleep forever', cancel=True),
    api.post_process(DropExpectation),
    status='INFRA_FAILURE',
  )

  yield api.test(
    'recover',
    api.properties(recover=True, check_retcode={'retcode': 1}),
    api.step_data('sleep a bit', times_out_after=10),
    api.step_data('sleep forever', cancel=True, retcode=1),
    api.post_process(DropExpectation),
  )
