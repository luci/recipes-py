# Copyright 2017 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

from __future__ import annotations

from dataclasses import dataclass
from recipe_engine.recipe_api import RecipeScriptApi
from RECIPE_MODULES.recipe_engine import (
  context,
  path,
  platform,
  proto,
  warning,
)


@dataclass
class DEPS(RecipeScriptApi):
  context: context.API
  path: path.API
  platform: platform.API
  proto: proto.API
  warning: warning.API


from .api import StepApi as API  # noqa: E402, F401
from .test_api import StepTestApi as TEST_API  # noqa: E402, F401
