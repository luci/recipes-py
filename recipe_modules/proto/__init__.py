# Copyright 2020 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

from __future__ import annotations

from dataclasses import dataclass
from recipe_engine.recipe_api import RecipeScriptApi
from RECIPE_MODULES.recipe_engine import raw_io


@dataclass
class DEPS(RecipeScriptApi):
  raw_io: raw_io.API


from .api import ProtoApi as API  # noqa: E402, F401
from .test_api import ProtoTestApi as TEST_API  # noqa: E402, F401
