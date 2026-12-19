# Copyright 2021 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from recipe_engine import recipe_test_api

from dataclasses import dataclass
from recipe_engine.recipe_api import RecipeScriptApi
from recipe_engine.recipe_test_api import RecipeTestApi
from RECIPE_MODULES.recipe_engine import (
  cas_input,
  path,
  properties,
)


@dataclass
class DEPS(RecipeScriptApi):
  cas_input: cas_input.API
  path: path.API
  properties: properties.API


@dataclass
class TEST_DEPS(RecipeTestApi):
  properties: properties.TEST_API


from PB.recipe_modules.recipe_engine.cas_input.properties import (  # noqa: E402
  InputProperties,
  CasCache,
)

from recipe_engine.post_process import (  # noqa: E402
  StepSuccess,
  StepCommandContains,
  DropExpectation,
)


def RunSteps(api: DEPS) -> None:
  if dd := api.properties.get('download_dir'):
    download_dir = api.path.abs_to_path(dd)
  else:
    download_dir = api.path.start_dir
  api.cas_input.download_caches(download_dir)


def GenTests(api: TEST_DEPS) -> Iterator[recipe_test_api.TestData]:

  def cas_props(
    input_properties: InputProperties,
    download_dir: str | None = None,
  ) -> recipe_test_api.TestData:
    props: dict[str, Any] = {
      '$recipe_engine/cas_input': input_properties,
    }
    if download_dir:
      props['download_dir'] = download_dir
    return api.properties(**props)

  yield api.test(
    'basic', cas_props(InputProperties(caches=[CasCache(digest='deadbeef')]))
  )

  yield api.test(
    'download_to_directory',
    cas_props(
      InputProperties(caches=[CasCache(digest='deadbeef')]),
      download_dir='[TMP_BASE]',
    ),
    api.post_process(StepSuccess, 'download cache'),
    api.post_process(StepCommandContains, 'download cache', '[TMP_BASE]'),
    api.post_process(DropExpectation),
  )

  yield api.test(
    'rel_path',
    cas_props(
      InputProperties(
        caches=[CasCache(digest='deadbeef', local_relpath='some_path')]
      )
    ),
    api.post_process(StepSuccess, 'download cache'),
    api.post_process(
      StepCommandContains, 'download cache', '[START_DIR]/some_path'
    ),
    api.post_process(DropExpectation),
  )
