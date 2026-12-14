# Copyright 2017 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

from __future__ import annotations

from PB.recipe_modules.recipe_engine.step import properties as properties_pb

PROPERTIES = properties_pb.InputProperties

from dataclasses import dataclass  # noqa: E402
from recipe_engine.recipe_api import RecipeScriptApi  # noqa: E402
from RECIPE_MODULES.recipe_engine import (  # noqa: E402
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
