# Copyright 2021 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

from __future__ import annotations

from collections.abc import Iterator
from recipe_engine import recipe_test_api

from PB.go.chromium.org.luci.buildbucket.proto import build as build_pb2

from dataclasses import dataclass
from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi
from RECIPE_MODULES.recipe_engine import step


@dataclass
class DEPS(RecipeScriptApi):
  step: step.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  pass


def RunSteps(api: DEPS) -> None:
  try:
    api.step('normal step', ['missing_cmd0'])
  except:  # noqa: E722
    step_text = api.step.active_result.presentation.step_text
    assert step_text == "cmd0 'missing_cmd0' not found", step_text
  else:
    assert False, 'step must fail due to cmd0 not found'

  try:
    api.step.sub_build('merge step', ['missing_luciexe'], build_pb2.Build())
  except:  # noqa: E722
    step_text = api.step.active_result.presentation.step_text
    assert step_text == "cmd0 'missing_luciexe' not found", step_text
  else:
    assert False, 'step must fail due to cmd0 not found'


def GenTests(_api: TEST_DEPS) -> Iterator[recipe_test_api.TestData]:
  # step_runner for simulation test will always resolve cmd0 because its lack
  # of filesystem support. This test will be executed using prod step_runner
  # in //unittests/run_test.py.
  # TODO(yiwzhang): use `yield from ()` after python2 support is fully dropped.
  return
  yield
