# -*- coding: utf-8 -*-
# Copyright 2021 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

from __future__ import annotations

import argparse
from collections.abc import Iterable, Iterator
import sys
from typing import TextIO

from google.protobuf import json_format as jsonpb

from PB.recipe_engine.internal.commands.deps import deps as deps_pb

from ... import exceptions
from ... import recipe_deps as recipe_deps_mod


def extract_module_names(
  obj: recipe_deps_mod.Recipe | recipe_deps_mod.RecipeModule,
) -> Iterator[str]:
  for repo, name in obj.normalized_DEPS.values():
    yield '%s/%s' % (repo, name)


def load_recipes_modules(
  rd: recipe_deps_mod.RecipeDeps,
  target: str,
  include_test_recipes: bool,
  include_dependants: bool,
) -> tuple[list[recipe_deps_mod.Recipe], set[str]]:
  recipes: list[recipe_deps_mod.Recipe] = []
  mod_names: set[str] = set()

  if target == '*':
    recipes = list(rd.main_repo.recipes.values())
    for mod in rd.main_repo.modules.values():
      recipes.extend(mod.recipes.values())
    mod_name = set(rd.main_repo.modules.keys())  # noqa: F841
  else:
    is_module = False
    if '::' in target:
      target_repo, target_name = target.split('::', 1)
    else:
      is_module = True
      target_repo, target_name = target.split('/', 1)
    if not target_repo:
      target_repo = rd.main_repo_id

    if not is_module:
      base = rd.repos[target_repo]
      if ':' in target_name:
        mod, target_name = target_name.split(':', 1)
        base = base.modules[mod]
      recipes.append(base.recipes[target_name])
    else:
      # Check that this module actually exists. This raises
      # UnknownRecipeModule if target_name doesn't exist.
      _ = rd.repos[target_repo].modules[target_name]
      mod_names.add('%s/%s' % (target_repo, target_name))

      if include_dependants:
        mod_key = (target_repo, target_name)
        for repo in rd.repos.values():
          if repo.name == target_repo or target_repo in repo.simple_cfg.deps:
            for recipe in repo.recipes.values():
              if not include_test_recipes and (
                ':examples/' in recipe.name or ':tests/' in recipe.name
              ):
                continue

              if mod_key in recipe.normalized_DEPS.values():
                recipes.append(recipe)

  for recipe in recipes:
    mod_names.update(extract_module_names(recipe))

  return recipes, mod_names


def process_modules(
  ret: deps_pb.Deps,
  rd: recipe_deps_mod.RecipeDeps,
  mod_names: set[str],
) -> None:
  processed_mod_names: set[str] = set()
  while mod_names:
    full_mod_name = mod_names.pop()
    processed_mod_names.add(full_mod_name)

    repo, mod_name = full_mod_name.split('/', 1)
    mod = rd.repos[repo].modules[mod_name]

    mRecord = ret.modules[full_mod_name]
    mRecord.repo = repo
    mRecord.name = mod_name

    mods = set(extract_module_names(mod))
    mRecord.deps.extend(mods)
    mod_names.update(mods - processed_mod_names)

    cfg = mod.repo.recipes_cfg_pb2
    if cfg.canonical_repo_url:
      mRecord.url = '%s/+/HEAD/%s' % (
        cfg.canonical_repo_url,
        mod.relpath,
      )


def process_recipes(
  ret: deps_pb.Deps,
  recipes: Iterable[recipe_deps_mod.Recipe],
) -> None:
  for recipe in recipes:
    rRecord = ret.recipes[recipe.full_name]
    rRecord.repo = recipe.repo.name
    rRecord.name = recipe.name
    rRecord.is_recipe = True
    rRecord.deps.extend(extract_module_names(recipe))

    cfg = recipe.repo.recipes_cfg_pb2
    if cfg.canonical_repo_url:
      rRecord.url = '%s/+/HEAD/%s' % (
        cfg.canonical_repo_url,
        recipe.relpath,
      )


def output_cli(ret: deps_pb.Deps) -> None:
  print("recipes:")
  for _, recipe in sorted(ret.recipes.items()):
    print("  %s::%s - %s" % (recipe.repo, recipe.name, recipe.url))

  print()
  print("modules:")
  for _, module in sorted(ret.modules.items()):
    print("  %s/%s - %s" % (module.repo, module.name, module.url))


def output_json(fd: TextIO, ret: deps_pb.Deps) -> None:
  fd.write(
    jsonpb.MessageToJson(
      ret,
      preserving_proto_field_name=True,
      indent=2,
      sort_keys=True,
    )
  )
  fd.write('\n')


def main(args: argparse.Namespace) -> int | None:
  rd: recipe_deps_mod.RecipeDeps = args.recipe_deps

  try:
    recipes, mod_names = load_recipes_modules(
      rd,
      args.recipe_or_module,
      args.include_test_recipes,
      args.include_dependants,
    )
  except exceptions.RecipeUsageError as ex:
    print('{}: {}'.format(type(ex).__name__, ex), file=sys.stderr)
    return 1

  ret = deps_pb.Deps()

  process_recipes(ret, recipes)
  process_modules(ret, rd, mod_names)

  if not args.json_output:
    output_cli(ret)
    return None

  if args.json_output:
    out = args.json_output
    output_json(
      sys.stdout if out == '-' else open(out, 'w', encoding='utf-8'), ret
    )
  return None
