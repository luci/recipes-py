# Copyright 2018 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

from __future__ import annotations

from PB.recipe_modules.recipe_engine.random import properties

PROPERTIES = properties.InputProperties

from .api import RandomApi as API  # noqa: E402, F401
from .test_api import RandomTestApi as TEST_API  # noqa: E402, F401
