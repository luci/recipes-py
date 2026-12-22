# Copyright 2018 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

"""Allows randomness in recipes.

This module sets up an internal instance of 'random.Random'. In tests, this is
seeded with `1234`, or a seed of your choosing (using the test_api's `seed()`
method)

All members of `random.Random` are exposed via this API with getattr.

NOTE: This is based on the python `random` module, and so all caveats which
apply there also apply to this (i.e. don't use it for anything resembling
crypto).

Example:

    def RunSteps(api):
      my_list = range(100)
      api.random.shuffle(my_list)
      # my_list is now random!
"""

from __future__ import annotations

from typing import Any
from PB.recipe_modules.recipe_engine.random import properties as properties_pb

from RECIPE_MODULES.recipe_engine import random as random_mod

import random

from recipe_engine import recipe_api


class RandomApi(recipe_api.RecipeApi):
  test_api: random_mod.TEST_API

  def __init__(
    self, props: properties_pb.InputProperties, **kwargs: Any
  ) -> None:
    super().__init__(**kwargs)

    seed: int | None = None
    if props.HasField('seed'):
      seed = props.seed
    if not seed and self._test_data.enabled:
      seed = 1234

    self._random = random.Random(seed)

  def __getattr__(self, name: str) -> Any:
    """Access a member of `random.Random`."""
    return getattr(self._random, name)
