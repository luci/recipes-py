# Copyright 2023 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

"""Test to assert that sort_keys=False preserves insertion order."""

from __future__ import annotations

from recipe_engine import post_process
from recipe_engine.internal.test import magic_check_fn

from collections.abc import Iterator
from recipe_engine import recipe_test_api

import string

BACKWARDS = ''.join(reversed(string.ascii_lowercase))


from dataclasses import dataclass  # noqa: E402
from recipe_engine.recipe_api import RecipeScriptApi  # noqa: E402
from recipe_engine.recipe_test_api import RecipeTestApi  # noqa: E402
from RECIPE_MODULES.recipe_engine import (  # noqa: E402
  json,
  step,
)


@dataclass
class DEPS(RecipeScriptApi):
  json: json.API
  step: step.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  pass


def RunSteps(api: DEPS) -> None:
  d = {}
  for i, letter in enumerate(BACKWARDS):
    d[letter] = i

  api.step('sorted', ['echo', api.json.input(d)])
  api.step('unsorted', ['echo', api.json.input(d, sort_keys=False)])


def GenTests(api: TEST_DEPS) -> Iterator[recipe_test_api.TestData]:
  # We assert here that 'sorted' is in alphabetical order and 'unsorted' is in
  # reverse order. If python is randomizing dictionary order (which it does not
  # after python 3.7), then this test should catch it.
  def check_order(
    check: magic_check_fn.Checker,
    steps: post_process.StepODict,
    stepname: str,
    alphabet: str,
  ) -> None:
    step = steps[stepname]
    filtered = ''.join(letter for letter in step.cmd[1] if letter in alphabet)
    check(filtered == alphabet)

  yield api.test(
    'basic',
    api.post_process(check_order, 'sorted', string.ascii_lowercase),
    api.post_process(check_order, 'unsorted', BACKWARDS),
  )
