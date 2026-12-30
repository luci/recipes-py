# Copyright 2019 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

from __future__ import annotations

import argparse
from collections.abc import Mapping
import logging
import os
import sys
from typing import Any

from google.protobuf import json_format as jsonpb
from google.protobuf import text_format as textpb
import psutil
from turboci.utils import ids

from PB.go.chromium.org.luci.buildbucket.proto import build as build_pb

from .... import util
from ....third_party import luci_context

from ... import engine
from ... import global_shutdown
from ...step_runner import subproc
from ...stream import invariants
from ...stream import luci
from ...turboci import common as turboci_common
from ...turboci import fake as turboci_fake
from ...turboci import grpc_client as turboci_grpc
from ...turboci import turboci as turboci_real

from .. import luciexe


LOG = logging.getLogger(__name__)


def _contract_in_env(key: str) -> str:
  if key not in os.environ:
    raise luciexe.RunBuildContractViolation(
      'Expected $%s in environment.' % key
    )
  return os.environ[key]


def _contract_in_luci_context(section_name: str, key: str) -> Any:
  section = luci_context.read(section_name)
  if section is None or key not in section:
    raise luciexe.RunBuildContractViolation(
      'Expected %r in $LUCI_CONTEXT[%r].' % (key, section_name)
    )
  return section[key]


def _synth_properties(
  build: build_pb.Build,
  current_properties: Mapping[str, Any],
) -> dict[str, Any]:
  # TODO(iannucci): expose this data natively as a Build message.
  synth_props: dict[str, Any] = {
    '$recipe_engine/runtime': {
      'is_experimental': build.input.experimental,
    },
    '$recipe_engine/buildbucket': {
      'build': jsonpb.MessageToDict(build),
    },
    '$recipe_engine/path': {
      'temp_dir': _contract_in_env('TMP'),
      'cache_dir': _contract_in_luci_context('luciexe', 'cache_dir'),
    },
  }

  # TODO(iannucci): These are all deprecated and have proper apis.
  #
  # When we have the warnings functionality in recipes, update the properties
  # module to issue warnings for accessing these.
  if 'buildername' not in current_properties and build.builder.builder:
    synth_props['buildername'] = build.builder.builder
  if 'buildnumber' not in current_properties and build.number:
    synth_props['buildnumber'] = build.number
  if 'bot_id' not in current_properties and 'SWARMING_BOT_ID' in os.environ:
    synth_props['bot_id'] = os.environ['SWARMING_BOT_ID']
  LOG.info('Synthesized properties: %r', synth_props)
  return synth_props


def _tweak_env() -> None:
  # These tweaks are recipe-engine-specific tweaks to be compatible with the
  # behavior of `recipes.py run`.
  os.environ['PYTHONUNBUFFERED'] = '1'
  os.environ['PYTHONIOENCODING'] = 'UTF-8'


def main(args: argparse.Namespace) -> int:
  with global_shutdown.install_signal_handlers():
    return _main_impl(args)


def _main_impl(args: argparse.Namespace) -> int:
  LOG.info('luciexe started, parsing Build message from stdin.')
  build = build_pb.Build()
  build.ParseFromString(open(sys.stdin.fileno(), 'rb').read())
  LOG.info('finished parsing Build message')
  LOG.debug('build proto: %s', jsonpb.MessageToJson(build))

  turboci_experiment = (
    "luci.buildbucket.run_in_turboci" in build.input.experiments
  )
  turboci_grpc_experiment = (
    "luci.buildbucket.run_in_turboci.grpc_client" in build.input.experiments
  )
  turboci_endpoint = build.infra.turboci.hostname
  turboci_stage_attempt_id = build.infra.turboci.stage_attempt_id
  wpid = None
  if turboci_stage_attempt_id:
    wpid, _, _ = ids.root(ids.from_string(turboci_stage_attempt_id))
  turboci_ctx = luci_context.read('turboci')
  turboci_token = turboci_ctx.get('token') if turboci_ctx else None
  if turboci_experiment and turboci_endpoint:
    if turboci_grpc_experiment:
      assert wpid is not None
      LOG.info('TurboCI: Initializing gRPC client.')
      turboci_common.CLIENT = turboci_grpc.TurboCIGRPCClient(
        turboci_endpoint, wpid=wpid, token=turboci_token
      )
    else:
      LOG.info('TurboCI: Initializing CLI subprocess client.')
      turboci_common.CLIENT = turboci_real.TurboCIOrchestrator(turboci_endpoint)
  else:
    turboci_common.CLIENT = turboci_fake.FakeTurboCIOrchestrator(
      test_mode=False
    )

  properties = jsonpb.MessageToDict(build.input.properties)
  properties.update(_synth_properties(build, properties))
  properties = util.fix_json_object(properties)

  _tweak_env()

  luciexe_engine = luci.LUCIStreamEngine(args.build_proto_stream_jsonpb)

  raw_result = None
  with invariants.StreamEngineInvariants.wrap(luciexe_engine) as stream_engine:
    try:
      raw_result, _ = engine.RecipeEngine.run_steps(
        args.recipe_deps,
        properties,
        stream_engine,
        subproc.SubprocessStepRunner(),
        os.environ,
        os.getcwd(),
        luci_context.read_full(),
        psutil.cpu_count() or 1,
        psutil.virtual_memory().total,
      )
      stream_engine.write_result(raw_result)
    except:
      LOG.exception("RecipeEngine.run_steps uncaught exception.")
      raise

  if args.output:
    try:
      final_build = luciexe_engine.current_build_proto
      if args.output.endswith('.pb'):
        out = final_build.SerializeToString(deterministic=True)
      elif args.output.endswith('.json'):
        out = jsonpb.MessageToJson(
          final_build,
          preserving_proto_field_name=True,
          sort_keys=True,
          indent=2,
        ).encode('utf-8')
      elif args.output.endswith('.textpb'):
        out = textpb.MessageToString(final_build).encode('utf-8')
      else:
        raise ValueError('unknown output file extension: %r' % args.output)

      with open(args.output, 'wb') as f:
        f.write(out)
    except:
      LOG.exception("Error while writing final build to output file.")
      raise

  return 0 if luciexe_engine.was_successful else 1
