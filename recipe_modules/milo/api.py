# Copyright 2020 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

"""API for specifying Milo behavior."""

from __future__ import annotations

from RECIPE_MODULES.recipe_engine import milo

import re

from collections.abc import Mapping, Sequence
from typing import Any, TypeVar
from google import protobuf

_MsgT = TypeVar('_MsgT', bound=protobuf.message.Message)
from google.protobuf import json_format  # noqa: E402

from recipe_engine import recipe_api  # noqa: E402

from PB.go.chromium.org.luci.buildbucket.proto import common as common_pb2  # noqa: E402


class MiloApi(recipe_api.RecipeApi):
  """A module for interacting with Milo."""

  m: milo.DEPS

  HOST_PROD = 'https://ci.chromium.org'
  HOST_DEV = 'https://luci-milo-dev.appspot.com'

  @property
  def host(self) -> str:
    """Hostname of Milo instance corresponding to the current build.

    Defaults to the prod instance, but will try to detect when using dev.
    """
    if self.m.buildbucket.host == self.m.buildbucket.HOST_DEV:
      return self.HOST_DEV
    return self.HOST_PROD

  @property
  def current_results_url(self) -> str:
    """Returns a Milo URL to view the current invocation's results.

    eg: https://luci-milo.appspot.com/ui/inv/some-inv-name
    """
    inv_name = self.m.resultdb.current_invocation.removeprefix('invocations/')
    return f'{self.host}/ui/inv/{inv_name}'

  def show_blamelist_for(
    self,
    gitiles_commits: Sequence[common_pb2.GitilesCommit | Mapping[str, Any]],
  ) -> None:
    """Specifies which commits and repos Milo should show a blamelist for.

    If not set, Milo will only show a blamelist for the main repo in which this
    build was run.

    Args:
      gitiles_commits: A list of buildbucket.common_pb2.GitilesCommit messages
        or dicts of the same structure.
        Each commit must have host, project and id.
        ID must match r'^[0-9a-f]{40}$' (git revision).
    """
    gitiles_commits = [
      _as_msg(c, common_pb2.GitilesCommit) for c in gitiles_commits
    ]
    # Validate commit object.
    for c in gitiles_commits:
      assert isinstance(c, common_pb2.GitilesCommit), c

      assert c.host
      assert '/' not in c.host, c.host

      assert c.project
      assert not c.project.startswith('/'), c.project
      assert not c.project.startswith('a/'), c.project
      assert not c.project.endswith('/'), c.project

      assert re.match('^[0-9a-f]{40}$', c.id), c.id

      # position is uint32
      # Does not need extra validation.

    # The fact that it sets a property value is an implementation detail.
    res = self.m.step('set blamelist pins', cmd=None)
    prop_name = '$recipe_engine/milo/blamelist_pins'
    res.presentation.properties[prop_name] = [
      json_format.MessageToDict(c) for c in gitiles_commits
    ]


def _as_msg(value: _MsgT | Mapping[str, Any], typ: type[_MsgT]) -> _MsgT:
  """Converts a dict to the specified proto type if necessary.

  Allows functions to accept either proto messages or dicts of the same
  structure."""
  assert isinstance(value, (dict, protobuf.message.Message)), type(value)
  if isinstance(value, dict):
    value = typ(**value)
  return value
