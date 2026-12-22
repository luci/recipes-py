# Copyright 2020 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

"""Allows recipe modules to issue warnings in simulation test."""

from __future__ import annotations

from RECIPE_MODULES.recipe_engine import warning

from recipe_engine import recipe_api


class WarningApi(recipe_api.RecipeApi):
  test_api: warning.TEST_API

  def issue(self, name: str) -> None:  # pragma: no cover
    """Issues an execution warning.

    `name` MAY either be a fully qualified "repo_name/WARNING_NAME" or a short
    "WARNING_NAME". If it's a short name, then the "repo_name" will be
    determined from the location of the file issuing the warning (i.e. if the
    issue() comes from a file in repo_X, then "WARNING_NAME" will be
    transformed to "repo_X/WARNING_NAME").

    It is recommended to use the short name if the warning is defined in the
    same repo as the issue() call.
    """
    if self._test_data.enabled:
      recipe_api.record_execution_warning(name, 1)
