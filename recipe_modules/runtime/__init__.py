# Copyright 2017 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

from __future__ import annotations

from PB.recipe_modules.recipe_engine.runtime import properties

PROPERTIES = properties.InputProperties

from .api import RuntimeApi as API  # noqa: E402, F401
from .test_api import RuntimeTestApi as TEST_API  # noqa: E402, F401
