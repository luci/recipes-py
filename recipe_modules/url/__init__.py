# Copyright 2017 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

from __future__ import annotations

from dataclasses import dataclass
from recipe_engine.recipe_api import RecipeScriptApi
from RECIPE_MODULES.recipe_engine import (
  context,
  json,
  path,
  raw_io,
  step,
)


@dataclass
class DEPS(RecipeScriptApi):
  context: context.API
  json: json.API
  path: path.API
  raw_io: raw_io.API
  step: step.API


from .api import UrlApi as API  # noqa: E402, F401
from .test_api import UrlTestApi as TEST_API  # noqa: E402, F401
