# Copyright 2019 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

"""Contains all logic related to the management of recipe dependencies.

The classes in this module form a hierarchy:

  RecipeDeps
    RecipeRepo
      Recipe
      RecipeModule
        Recipe

RecipeDeps - Manages the entire `.recipe_deps` folder, which includes bringing
  all dependencies up to date (with git), and also loading those repos (finding
  all recipes and recipe modules in them).

RecipeRepo - The files from a single recipe repository. This object exists after
  all git operations have been finished, and forms the interface for a single
  recipe repository.

RecipeModule - Represents a single recipe module. These can contain recipes. The
  recipes they contain are also visible on their containing repository.

Recipe - Represents a single recipe.


The RecipeModule and Recipe objects will not import code from disk until you
call one of their appropriate methods (e.g. `do_import` or `global_symbols`,
respectively).

All DEPS evaluation is also handled in this file.
"""

from __future__ import annotations

import bdb
from collections.abc import Callable, Iterator, Mapping, Sequence
import dataclasses
import functools
import importlib
import inspect
import logging
import os
import re
import sys
import types
import typing
from typing import Any, TYPE_CHECKING, TypeVar, cast

import attr
import future.utils
from google.protobuf import json_format as jsonpb
import google.protobuf.message

from .. import config_types
from .. import engine_types
from .. import recipe_api
from .. import recipe_test_api

from . import attr_util
from . import dev_support
from . import exceptions
from . import fetch
from . import proto_support
from . import simple_cfg as simple_cfg_mod
from .test import test_util
from .warn import definition as warn_def

if TYPE_CHECKING:
  from PB.recipe_engine import recipes_cfg as recipes_cfg_pb
  from PB.recipe_engine import warning as warning_pb

  from .. import config
  from . import engine as engine_mod


LOG = logging.getLogger(__name__)

# Subdirectories of a recipe module that may contain recipes.
MODULE_RECIPE_SUBDIRS = ('tests', 'examples', 'run')


@attr.s(frozen=True)
class RecipeDeps:
  """Holds all of the dependency repos for the current recipe execution.

  If no '-O' override options were passed on the command line, you'll see a 1:1
  mapping of repo names here and the subfolders of the `.recipe_deps` folder
  that the engine creates in your repo (hence the name of this class).
  """

  # The mapping of repo_name -> RecipeRepo for all known repos.
  repos: engine_types.FrozenDict[str, RecipeRepo] = attr.ib(
    converter=engine_types.freeze
  )

  @repos.validator
  def check(self, attrib: Any, value: Any) -> None:
    # This is a separate function (as opposed to the `validator=` kwarg),
    # to avoid need for forward declaration of `RecipeRepo`.
    attr_util.attr_type(engine_types.FrozenDict)(self, attrib, value)
    attr_util.attr_dict_type(str, RecipeRepo)(self, attrib, value)

  # The repo_name for the 'entry point' repo for the current process. All
  # recipe names on the command line will be resolved relative to this repo, and
  # this repo's recipes_cfg is the one that the engine loaded to create this
  # RecipeDeps.
  #
  # This repo is guaranteed to be a member of `repos`.
  main_repo_id: str = attr.ib(validator=attr_util.attr_type(str))

  def __attrs_post_init__(self) -> None:
    def _raise_unknown_rname(repo_name: str) -> None:
      raise exceptions.UnknownRepoName(
        'No repo with repo_name {repo_name!r}. Add it to recipes.cfg?'.format(
          repo_name=repo_name
        )
      )

    self.repos.on_missing = _raise_unknown_rname

  @property
  def main_repo(self) -> RecipeRepo:
    """Returns the RecipeRepo corresponding to the main repo name."""
    return self.repos[self.main_repo_id]

  @functools.cached_property
  def recipe_deps_path(self) -> str:
    """Returns the location of the .recipe_deps directory."""
    return os.path.join(self.main_repo.recipes_root_path, '.recipe_deps')

  @functools.cached_property
  def protos_path(self) -> str:
    """Returns the location of the .recipe_deps/_pb3 directory."""
    return os.path.join(self.recipe_deps_path, '_pb3')

  @functools.cached_property
  def previous_test_failures_path(self) -> str:
    """Returns the location of the .previous_failures file."""
    return os.path.join(self.recipe_deps_path, '.previous_test_failures')

  @functools.cached_property
  def warning_definitions(self) -> dict[str, warning_pb.Definition]:
    """Returns warning definitions for all repos in this RecipeDeps.

    Key is fully-qualified warning name (i.e. `$repo_name/WARNING_NAME`).
    """
    return {
      '/'.join((repo_name, warning_name)): definition
      for repo_name, repo in self.repos.items()
      for warning_name, definition in repo.warning_definitions.items()
    }

  @classmethod
  def create(
    cls,
    main_repo_path: str,
    overrides: Mapping[str, str],
    proto_override: str | None,
    minimal_protoc: bool = False,
  ) -> RecipeDeps:
    """Creates a RecipeDeps.

    This will possibly do network operations to fetch recipe repos from git if
    the main repo depends on other repos which are not in overrides.

    Args:
      * main_repo_path (str) - Absolute path to the root of the main (entry
        point) repo. This repo determines (via its recipes.cfg file) what other
        dependency repos are fetched, as well as what namespace we use to
        resolve recipe names to run.
      * overrides (Dict[str, str]) - A map of repo_name to absolute path to
        the root of the repo which should be used to satisfy this dependency.
      * proto_override (None|str) - The path to the compiled protobuf tree (if
        any).
      * minimal_protoc (bool) - If True, skips all proto compiliation. This is used
        for subcommands (like manual_roll) where we don't need this, and it can
        actively interfere with the subcommand's functionality.

    Returns a RecipeDeps.
    """
    simple_cfg = simple_cfg_mod.SimpleRecipesCfg.from_json_file(
      os.path.join(main_repo_path, simple_cfg_mod.RECIPES_CFG_LOCATION_REL)
    )

    extra = set(overrides) - set(simple_cfg.deps)
    if extra:
      raise ValueError(
        'attempted to override %r, which do not appear in recipes.cfg'
        % (extra,)
      )

    # A bit hacky; RecipeRepo objects have a backreference to the RecipeDeps, so
    # we have to create it first.
    ret = cls({}, simple_cfg.repo_name)

    # Check that our repo doesn't depend on itself.
    if ret.main_repo_id in simple_cfg.deps:
      raise exceptions.RecipeLoadError(
        'recipes.cfg: cannot depend on self (repo %r)' % ((ret.main_repo,))
      )

    repos = {}
    main_backend = None
    if os.path.isdir(os.path.join(main_repo_path, '.git')):
      main_backend = fetch.GitBackend(main_repo_path, None)
    repos[ret.main_repo_id] = RecipeRepo.create(
      ret, main_repo_path, simple_cfg=simple_cfg, backend=main_backend
    )

    for project_id, path in overrides.items():
      backend = None
      if os.path.isdir(os.path.join(path, '.git')):
        backend = fetch.GitBackend(path, None)
      repos[project_id] = RecipeRepo.create(ret, path, backend=backend)

    recipe_deps_path = os.path.join(
      main_repo_path, simple_cfg.recipes_path, '.recipe_deps'
    )
    for repo_name, dep in simple_cfg.deps.items():
      if repo_name in repos:
        continue

      dep_path = os.path.join(recipe_deps_path, repo_name)
      backend = fetch.GitBackend(dep_path, dep.url)
      backend.checkout(dep.branch, dep.revision)
      repos[repo_name] = RecipeRepo.create(ret, dep_path, backend=backend)

      # Assert that any dependencies of `repo_name` are included (by name) in
      # our own simple_cfg. Otherwise the transitive dependency set is not
      # specified here, which is an error.
      #
      # Additionally, catch if one of the missing dependencies is a reference
      # to our own repo!
      missing_deps = set(repos[repo_name].simple_cfg.deps)
      missing_deps.difference_update(simple_cfg.deps)
      if ret.main_repo_id in missing_deps:
        raise exceptions.RecipeLoadError(
          'recipes.cfg: Dependency %r has circular dependency on %r'
          % (repo_name, ret.main_repo_id)
        )

      if missing_deps:
        raise exceptions.RecipeLoadError(
          'recipes.cfg: Repo %r depends on %r, which %s missing'
          % (
            repo_name,
            sorted(missing_deps),
            ('is' if len(missing_deps) == 1 else 'are'),
          )
        )

    # This makes `repos` unmodifiable. object.__setattr__ is needed to get
    # around attrs' frozen attributes.
    repos = engine_types.freeze(repos)
    repos.on_missing = ret.repos.on_missing
    object.__setattr__(ret, 'repos', repos)

    protoc_deps = ret
    if minimal_protoc:
      protoc_deps = RecipeDeps(
        {
          'recipe_engine': ret.repos['recipe_engine'],
        },
        'recipe_engine',
      )

    proto_support.append_to_syspath(
      proto_support.ensure_compiled(protoc_deps, proto_override)
    )

    # Add the _venv link, if we can.
    dev_support.ensure_venv(ret)

    # Add the _path directory for IDE support.
    dev_support.ensure_pathdir(ret)

    return ret


@attr.s(frozen=True)
class RecipeRepo:
  """This represents a 'recipe repo', i.e. a folder on disk which contains all
  of the requirements of a recipe repo:
    * an infra/config/recipes.cfg file
    * a `recipes` and/or `recipe_modules` folder
    * a recipes.py script

  A RecipeRepo may or MAY NOT be a git repo. If the RecipeRepo is a git repo,
  the `backend` field will be populated with a GitBackend instance. Once
  a RecipeRepo is constructed, nothing should assume that any git write
  operations are available (i.e. all network fetches, checkout, clean, etc. have
  already been done).
  """

  recipe_deps: RecipeDeps = attr.ib(validator=attr_util.attr_type(RecipeDeps))

  # Absolute path to the root of this repository.
  path: str = attr.ib(
    validator=[
      attr_util.attr_type(str),
      attr_util.attr_value_is('an absolute path', os.path.isabs),
    ]
  )

  # The SimpleRecipesCfg for this repo.
  simple_cfg: simple_cfg_mod.SimpleRecipesCfg = attr.ib(
    validator=attr_util.attr_type(simple_cfg_mod.SimpleRecipesCfg)
  )

  # Mapping of module name -> RecipeModule for all recipe modules in this repo.
  modules: engine_types.FrozenDict[str, RecipeModule] = attr.ib(
    converter=engine_types.freeze
  )

  @modules.validator
  def check(self, attrib: Any, value: Any) -> None:
    # This is a separate function (as opposed to the `validator=` kwarg),
    # to avoid need for forward declaration of `RecipeModule`.
    attr_util.attr_type(engine_types.FrozenDict)(self, attrib, value)
    attr_util.attr_dict_type(str, RecipeModule)(self, attrib, value)

  # Mapping of recipe name -> Recipe for all recipes in this repo.
  recipes: engine_types.FrozenDict[str, Recipe] = attr.ib(
    converter=engine_types.freeze
  )

  @recipes.validator
  def check(self, attrib: Any, value: Any) -> None:  # noqa: F811
    # This is a separate function (as opposed to the `validator=` kwarg),
    # to avoid need for forward declaration of `Recipe`.
    attr_util.attr_type(engine_types.FrozenDict)(self, attrib, value)
    attr_util.attr_dict_type(str, Recipe)(self, attrib, value)

  # The fetch.Backend, or None (if this repo was overridden on the command
  # line), for this repo.
  backend: fetch.Backend | None = attr.ib(
    validator=attr_util.attr_type((type(None), fetch.Backend))
  )

  def __attrs_post_init__(self) -> None:
    suffix = ' in repo {name!r}.'.format(name=self.name)

    def _raise_missing_module(module: str) -> None:
      raise exceptions.UnknownRecipeModule(
        'No module named {module!r}'.format(module=module) + suffix
      )

    self.modules.on_missing = _raise_missing_module

    def _raise_missing_recipe(recipe: str) -> None:
      raise exceptions.UnknownRecipe(
        'No recipe named {recipe!r}'.format(recipe=recipe) + suffix
      )

    self.recipes.on_missing = _raise_missing_recipe

  @functools.cached_property
  def recipes_cfg_pb2(self) -> recipes_cfg_pb.RepoSpec:
    """Read recipes.cfg as a recipes_cfg_pb2.RepoSpec proto message.

    If successful, the return value is cached.
    """
    from PB.recipe_engine import recipes_cfg as recipes_cfg_pb

    recipes_cfg = os.path.join(
      self.path, simple_cfg_mod.RECIPES_CFG_LOCATION_REL
    )
    with open(recipes_cfg, 'rb') as cfg_file:
      return jsonpb.Parse(
        cfg_file.read(), recipes_cfg_pb.RepoSpec(), ignore_unknown_fields=True
      )

  @functools.cached_property
  def recipes_root_path(self) -> str:
    """The absolute path to the directory containing the `recipes`,
    `recipe_modules`, etc. directories."""
    # Normalize because self.simple_cfg.recipes_path is always POSIX-style.
    return os.path.normpath(
      os.path.join(self.path, self.simple_cfg.recipes_path)
    )

  @functools.cached_property
  def readme_path(self) -> str:
    """The absolute path for the 'README.recipes.md' file."""
    return os.path.join(self.recipes_root_path, 'README.recipes.md')

  @functools.cached_property
  def warning_definitions(self) -> dict[str, warning_pb.Definition]:
    """The warnings defined (a dict of warning name to warning.Definition proto
    message) in this repo. Empty dict if not defined.
    """
    return warn_def.parse_warning_definitions(
      os.path.join(
        self.recipes_root_path, warn_def.RECIPE_WARNING_DEFINITIONS_REL
      )
    )

  @property
  def name(self) -> str:
    """Shorthand for `RecipeRepo.simple_cfg.repo_name`."""
    return self.simple_cfg.repo_name

  @functools.cached_property
  def sloppy_coverage_patterns(self) -> frozenset[str]:
    """Returns a frozenset of patterns (fnmatch absolute paths) for files which
    are covered in this repo by `DISABLE_STRICT_COVERAGE=True`."""
    patterns = []
    for mod in self.modules.values():
      if mod.uses_sloppy_coverage:
        patterns.append(os.path.join(mod.path, '*.py'))
    return frozenset(patterns)

  @functools.cached_property
  def recipes_dir(self) -> str:
    """Returns the absolute path to this repo's recipes directory."""
    return os.path.join(self.recipes_root_path, 'recipes')

  @functools.cached_property
  def modules_dir(self) -> str:
    """Returns the absolute path to this repo's recipe modules directory."""
    return os.path.join(self.recipes_root_path, 'recipe_modules')

  @property
  def expectation_paths(self) -> list[str]:
    """Returns absolute paths to all expectation files.

    Includes even unused expectation files that don't have an associated
    test case or recipe.
    """

    # This can be replaced by glob.glob(..., recursive=True) in Python 3.
    def find_expectations(directory: str, pattern: str) -> Iterator[str]:
      regex = re.compile(pattern)
      for path, dirs, files in os.walk(
        os.path.abspath(directory), topdown=True
      ):
        dirs[:] = [d for d in dirs if not d.endswith('.resources')]
        for basename in files:
          abspath = os.path.join(path, basename)
          relpath = os.path.relpath(abspath, directory)
          if regex.match(relpath):
            yield abspath

    paths = []
    sep = re.escape(os.path.sep)
    recipe_expectation_pattern = sep.join(
      [
        # Recipes can lie at any nesting level.
        r'.+\.expected',
        # Expectation files must be in the root of a '*.expected' directory.
        r'[^%s]+\.json$' % sep,
      ]
    )
    paths.extend(
      find_expectations(self.recipes_dir, recipe_expectation_pattern)
    )
    paths.extend(
      find_expectations(
        self.modules_dir,
        sep.join(
          [
            r'[^%s]+' % sep,
            r'(%s)' % r'|'.join(MODULE_RECIPE_SUBDIRS),
            recipe_expectation_pattern,
          ]
        ),
      )
    )
    return paths

  @classmethod
  def create(
    cls,
    recipe_deps: RecipeDeps,
    path: str,
    backend: fetch.Backend | None = None,
    simple_cfg: simple_cfg_mod.SimpleRecipesCfg | None = None,
  ) -> RecipeRepo:
    """Creates a RecipeRepo.

    Args:
      * recipe_deps (RecipeDeps) - The RecipeDeps that this repo is part of.
      * path (str) - The path on disk where this recipe repo is checked out.
      * backend (None|fetch.Backend) - The git backend used to fetch this repo,
        if any. Overridden recipe repos will have this set to None.
      * simple_cfg (SimpleRecipesCfg) - If provided, will be taken as the
        SimpleRecipesCfg object for this repo. Only used as a minor optimization
        by RecipeDeps.create for the main repo to avoid parsing the file twice.

    Returns a RecipeRepo.
    """
    if not simple_cfg:
      simple_cfg = simple_cfg_mod.SimpleRecipesCfg.from_json_file(
        os.path.join(path, simple_cfg_mod.RECIPES_CFG_LOCATION_REL)
      )

    # A bit hacky; Recipe and RecipeModule objects have a backreference to the
    # RecipeRepo, so we have to create it first.
    ret = cls(recipe_deps, path, simple_cfg, {}, {}, backend)

    modules = {}
    recipes = {}

    if not os.path.exists(ret.modules_dir):
      LOG.info('ignoring %r: does not exist', ret.modules_dir)
    elif not os.path.isdir(ret.modules_dir):
      LOG.warning('ignoring %r: not a directory', ret.modules_dir)
    else:
      for entry_name in os.listdir(ret.modules_dir):
        possible_mod_path = os.path.join(ret.modules_dir, entry_name)
        if not os.path.isdir(possible_mod_path):
          LOG.info('ignoring %r: not a directory', possible_mod_path)
        elif os.path.isfile(os.path.join(possible_mod_path, '__init__.py')):
          mod = RecipeModule.create(ret, entry_name)
          modules[entry_name] = mod
          for recipe in mod.recipes.values():
            recipes[recipe.name] = recipe
        else:
          # Only emit this log if the module directory is non-empty. If the
          # module directory is empty then it goes without saying that it will
          # be ignored. Ignore '__pycache__' subdirectories.
          for entry in os.scandir(possible_mod_path):
            if entry.name == '__pycache__':
              continue

            LOG.warning('ignoring %r: missing __init__.py', possible_mod_path)
            break

    for recipe_name in _scan_recipe_directory(ret.recipes_dir):
      recipes[recipe_name] = Recipe(
        ret,
        recipe_name,
        None,
      )

    # This makes `modules` and `recipes` unmodifiable. object.__setattr__ is
    # needed to get around attrs' frozen attributes.
    recipes = engine_types.freeze(recipes)
    recipes.on_missing = ret.recipes.on_missing
    object.__setattr__(ret, 'recipes', recipes)
    modules = engine_types.freeze(modules)
    modules.on_missing = ret.modules.on_missing
    object.__setattr__(ret, 'modules', modules)

    return ret


@attr.s(frozen=True)
class RecipeModule:
  repo: RecipeRepo = attr.ib(validator=attr_util.attr_type(RecipeRepo))
  name: str = attr.ib(validator=attr_util.attr_type(str))

  # Maps from all recipe names under this module to the Recipe object.
  #
  # Note: the names of these will be e.g. `examples\full`. Use the Recipe's
  # .name field to get the repo-importable name `module:examples\full`.
  recipes: engine_types.FrozenDict[str, Recipe] = attr.ib(
    converter=engine_types.freeze
  )

  @recipes.validator
  def check(self, attrib: Any, value: Any) -> None:
    # This is a separate function (as opposed to the `validator=` kwarg),
    # to avoid need for forward declaration of `Recipe`.
    attr_util.attr_type(engine_types.FrozenDict)(self, attrib, value)
    attr_util.attr_dict_type(str, Recipe)(self, attrib, value)

  def __attrs_post_init__(self) -> None:
    def _raise_missing_recipe(recipe: str) -> None:
      raise exceptions.UnknownRecipe(
        'No such recipe {recipe!r} in module {module!r} in repo {repo!r}.'.format(
          recipe=recipe, module=self.name, repo=self.repo.name
        )
      )

    self.recipes.on_missing = _raise_missing_recipe

  @functools.cached_property
  def full_name(self) -> str:
    """The fully qualified name of the recipe module (e.g. `repo/module`)."""
    return '%s/%s' % (self.repo.name, self.name)

  @functools.cached_property
  def path(self) -> str:
    """The absolute path to the directory for this recipe module."""
    return os.path.join(self.repo.modules_dir, self.name)

  @functools.cached_property
  def relpath(self) -> str:
    """The path to the directory for this recipe module relative to the repo
    root."""
    return os.path.relpath(self.path, self.repo.path)

  @functools.cached_property
  def normalized_DEPS(self) -> dict[str, tuple[str, str]]:
    """Returns a normalized form of the DEPS specification for this object.

    The normalized form looks like:

       {"local_name": ("repo_name", "module_name")}

    This imports the module code.
    """
    mod = self.do_import()
    DEPS = getattr(mod, 'DEPS', ())
    return parse_deps_spec(self.repo.name, DEPS, mod.__dict__, source=self.path)

  @functools.cached_property
  def warnings(self) -> tuple[str, ...]:
    """Returns a tuple of warnings issued against this recipe module."""
    WARNINGS = getattr(self.do_import(), 'WARNINGS', ())
    return tuple(WARNINGS)

  @functools.cached_property
  def _cumulative_import_warnings(self) -> tuple[tuple[str, RecipeModule], ...]:
    """Returns all import warnings as a tuple that this module and its
    dependent modules hit. Each element of the tuple is a tuple of
    (fully-qualified warning name, importer RecipeModule).
    """
    return tuple(_collect_import_warnings(self))

  def do_import(self) -> types.ModuleType:
    """Imports the raw recipe module (i.e. python module).

    Does NOT instantiate the module's RecipeApi or RecipeTestApi classes.

    See module_importer.py for how RECIPE_MODULES importing works.

    Returns the raw imported python module for the given recipe module.
    """
    # note: see module_importer.py for this
    return importlib.import_module(
      'RECIPE_MODULES.%s.%s' % (self.repo.name, self.name)
    )

  @functools.cached_property
  def PROPERTIES(
    self,
  ) -> (
    type[google.protobuf.message.Message] | dict[str, recipe_api.BoundProperty]
  ):
    """Will return either a protobuf message, or an dictionary for config-style
    properties.

    When Config-style properties are gone, this should be removed.
    """
    properties_def = getattr(self.do_import(), 'PROPERTIES', {})
    if proto_support.is_message_class(properties_def):
      return properties_def

    # If PROPERTIES isn't a protobuf Message, it must be a legacy Property dict.
    # Let each property object know about the property name.
    full_decl_name = f'{self.repo.name}::{self.name}'
    return {
      prop_name: value.bind(
        prop_name, recipe_api.BoundProperty.MODULE_PROPERTY, full_decl_name
      )
      for prop_name, value in properties_def.items()
    }

  @functools.cached_property
  def TEST_API(self) -> type[recipe_test_api.RecipeTestApi]:
    """Returns this module's TestApi subclass, if this recipe module has one.

    This will prefer an explicitly exported TEST_API object in the module's
    __init__ file, falling back to importing `test_api.py` and looking for
    a RecipeTestApi subclass.
    """
    imported_module = self.do_import()

    ret = getattr(imported_module, 'TEST_API', None)
    if ret:
      if issubclass(ret, recipe_test_api.RecipeTestApi):
        # This module explicitly exports TEST_API, return it.
        return ret
      raise exceptions.MalformedModuleError(
        f'Module "{self.repo.name}/{self.name}" exports '
        'TEST_API which is not a subclass of RecipeTestApi.'
      )

    # Fall back to finding the (optional) RecipeTestApi subclass.
    test_module = None
    if os.path.isfile(os.path.join(self.path, 'test_api.py')):
      test_module = importlib.import_module(
        f'RECIPE_MODULES.{self.repo.name}.{self.name}.test_api'
      )

    if not test_module:
      return recipe_test_api.RecipeTestApi

    for v in test_module.__dict__.values():
      # If the recipe has literally imported the RecipeTestApi, we don't want
      # to consider that to be the real RecipeTestApi :)
      if v is recipe_test_api.RecipeTestApi:
        continue
      if inspect.isclass(v) and issubclass(v, recipe_test_api.RecipeTestApi):
        return v

    return recipe_test_api.RecipeTestApi

  @functools.cached_property
  def API(self) -> type[recipe_api.RecipeApi]:
    """Returns this module's RecipeApi subclass, which is required.

    This will prefer an explicitly exported API object in the module's
    __init__ file, falling back to importing `api.py` and looking for a
    RecipeApi subclass.

    Raises MalformedModuleError if an RecipeApi subclass was not found.
    """
    # Identify the RecipeApi subclass as this module's API.
    ret = getattr(self.do_import(), 'API', None)
    if ret:
      if issubclass(ret, recipe_api.RecipeApi):
        # This module explicitly explicitly exports API, return it.
        return ret
      raise exceptions.MalformedModuleError(
        f'Module "{self.repo.name}/{self.name}" exports '
        'API which is not a subclass of RecipeApi.'
      )

    # Fall back to trying to find it implicitly.
    api_module = importlib.import_module(
      f'RECIPE_MODULES.{self.repo.name}.{self.name}.api'
    )

    for v in api_module.__dict__.values():
      # skip RecipeApi class
      if v is recipe_api.RecipeApi:
        continue

      if inspect.isclass(v) and issubclass(v, recipe_api.RecipeApi):
        return v

    raise exceptions.MalformedModuleError(
      f'Recipe module "{self.repo.name}/{self.name}" is missing API.'
    )

  @functools.cached_property
  def CONFIG_CTX(self) -> config.ConfigContext | None:
    # The current config system relies on implicitly importing all the
    # *_config.py files... ugh.
    for fname in os.listdir(self.path):
      if fname.endswith('_config.py'):
        importlib.import_module(
          f'RECIPE_MODULES.{self.repo.name}.{self.name}.{fname.strip(".py")}'
        )

    # NOTE: late import for protobuf reasons
    from .. import config as config_mod

    if CONFIG_CTX := getattr(self.do_import(), 'CONFIG_CTX', None):
      if not isinstance(CONFIG_CTX, config_mod.ConfigContext):
        raise exceptions.MalformedModuleError(
          'Module defines CONFIG_CTX but it is not an instance of ConfigContext?'
        )
      return CONFIG_CTX

    # If CONFIG_CTX is not explicitly exported, try to discover it.... currently
    # this is ONLY used for `recipe_engine/path`.
    #
    # TODO(iannucci): fix recipe_engine/path to not use config.
    if os.path.isfile(os.path.join(self.path, 'config.py')):
      cfg_module = importlib.import_module(
        f'RECIPE_MODULES.{self.repo.name}.{self.name}.config'
      )

      for v in cfg_module.__dict__.values():
        if isinstance(v, config_mod.ConfigContext):
          return v
    return None

  @functools.cached_property
  def uses_sloppy_coverage(self) -> bool:
    """Returns True if this module has DISABLE_STRICT_COVERAGE set.

    This implies that ANY recipe code in the whole repo should count towards the
    coverage report on this module. This is the slowest way to do coverage
    calculation (especially for large modules), but there are still modules
    which have this set.

    crbug.com/693058,crbug.com/965278 - Get rid of this feature.
    """
    return getattr(self.do_import(), 'DISABLE_STRICT_COVERAGE', False)

  @classmethod
  def create(cls, repo: RecipeRepo, name: str) -> RecipeModule:
    """Creates a RecipeModule.

    Args:
      * repo (RecipeRepo) - The recipe repo to which this module belongs.
      * name (str) - The name of this recipe module.

    Returns a RecipeModule.
    """
    # A bit hacky; Recipe objects have a backreference to the module, so we
    # have to create it first.
    ret = cls(repo, name, {})

    recipes = {}

    for subdir_name in MODULE_RECIPE_SUBDIRS:
      subdir = os.path.join(ret.path, subdir_name)
      if os.path.isdir(subdir):
        for recipe_name in _scan_recipe_directory(subdir):
          mod_scoped_name = '%s/%s' % (subdir_name, recipe_name)
          recipes[mod_scoped_name] = Recipe(
            repo, '%s:%s' % (name, mod_scoped_name), ret
          )

    # This makes `recipes` unmodifiable. object.__setattr__ is needed to get
    # around attrs' frozen attributes.
    recipes = engine_types.freeze(recipes)
    recipes.on_missing = ret.recipes.on_missing
    object.__setattr__(ret, 'recipes', recipes)

    return ret


@attr.s(frozen=True)
class Recipe:
  # The repo in which this recipe is located.
  repo: RecipeRepo = attr.ib(validator=attr_util.attr_type(RecipeRepo))

  # The name of the recipe (e.g. `path/to/recipe` or 'module:run/recipe').
  name: str = attr.ib(validator=attr_util.attr_type(str))

  # The RecipeModule, if any, to which this Recipe belongs.
  module: RecipeModule | None = attr.ib(
    validator=attr.validators.optional(attr_util.attr_type(RecipeModule))
  )

  def __attrs_post_init__(self) -> None:
    if self.module:
      if not self.name.startswith(self.module.name + ':'):
        raise ValueError(
          'recipe belongs to module {mod_name!r}, but does not start with'
          'module name: {recipe_name!r}'.format(
            mod_name=self.module.name, recipe_name=self.name
          )
        )
    elif ':' in self.name:
      raise ValueError(
        'recipe name contains ":" but does not belong to a module: '
        '{recipe_name!r}'.format(recipe_name=self.name)
      )

  @functools.cached_property
  def path(self) -> str:
    """The absolute path of the recipe script."""
    native_name = self.name.replace('/', os.path.sep)
    if self.module:
      ret = os.path.join(self.module.path, native_name.split(':', 1)[1])
    else:
      ret = os.path.join(self.repo.recipes_dir, native_name)
    return ret + '.py'

  @functools.cached_property
  def expectation_dir(self) -> str:
    """Returns the directory where this recipe's expectation JSON files live."""
    # TODO(iannucci): move expectation tree outside of the recipe tree.
    return os.path.splitext(self.path)[0] + '.expected'

  @functools.cached_property
  def resources_dir(self) -> str:
    """Returns the directory where this recipe's resource files live."""
    return os.path.splitext(self.path)[0] + '.resources'

  @functools.cached_property
  def relpath(self) -> str:
    """The path to the recipe relative to the repo root."""
    return os.path.relpath(self.path, self.repo.path)

  @functools.cached_property
  def expectation_paths(self) -> set[str]:
    """Get all existing expectation file paths for this recipe.

    Returns a set of absolute paths to all discovered expectation files.
    """
    ret = set()

    if os.path.isdir(self.expectation_dir):
      ret.update(
        [
          os.path.join(self.expectation_dir, fname)
          for fname in os.listdir(self.expectation_dir)
          if fname.endswith('.json')
        ]
      )

    return ret

  @functools.cached_property
  def coverage_patterns(self) -> frozenset[str]:
    """Returns a frozenset of patterns (fnmatch absolute paths) for files which
    are covered by this recipe.

    Includes any sloppily covered files in this repo.
    """
    patterns = [self.path]
    if self.module:
      patterns.append(os.path.join(self.module.path, '*.py'))
    return self.repo.sloppy_coverage_patterns | frozenset(patterns)

  @functools.cached_property
  def global_symbols(self) -> dict[str, Any]:
    """Returns the global symbols for this recipe.

    This will exec the recipe's code (at most once) and return the dict
    containing all the recipe's global symbols (e.g. RunSteps, GenTests, etc.).

    This does NOT instantiate the recipe's DEPS or otherwise run the recipe.

    Returns a dictionary of names to python objects, as defined by the recipe
    script file.
    """
    recipe_globals: dict[str, Any] = {}
    recipe_globals['__file__'] = self.path

    orig_path = sys.path[:]
    try:
      with open(self.path, 'rb') as f:
        exec(compile(f.read(), self.path, 'exec'), recipe_globals)
    except SyntaxError as ex:
      # Keep the SyntaxError details and traceback, but change the message from
      # 'invalid syntax'
      args = list(ex.args)
      args[0] = (
        "While loading recipe {recipe!r} in repo {repo!r}: {err}".format(
          recipe=self.name,
          repo=self.repo.name,
          err=ex,
        )
      )
      future.utils.raise_(
        exceptions.RecipeSyntaxError, tuple(args), sys.exc_info()[2]
      )
    except bdb.BdbQuit:
      raise
    except Exception as ex:
      # Keep the error details and traceback, but change the message.
      args = list(ex.args or [''])
      args[0] = (
        "While loading recipe {recipe!r} in repo {repo!r}: {err!r}".format(
          recipe=self.name,
          repo=self.repo.name,
          err=ex,
        )
      )
      future.utils.raise_(
        exceptions.RecipeLoadError, tuple(args), sys.exc_info()[2]
      )
    finally:
      sys.path = orig_path

    if 'RunSteps' not in recipe_globals:
      raise exceptions.MalformedRecipeError(
        'Missing or misspelled RunSteps function in recipe %r.' % self.path
      )

    if 'GenTests' not in recipe_globals:
      raise exceptions.MalformedRecipeError(
        'Missing or misspelled GenTests function in recipe %r.' % self.path
      )

    properties_def = recipe_globals.get('PROPERTIES', {})

    # If PROPERTIES isn't a protobuf Message, it must be a legacy Property dict.
    if not proto_support.is_message_class(properties_def):
      # Let each property object know about the fully qualified property name.
      recipe_globals['PROPERTIES'] = {
        name: value.bind(
          name, recipe_api.BoundProperty.RECIPE_PROPERTY, self.full_name
        )
        for name, value in properties_def.items()
      }

    return recipe_globals

  @functools.cached_property
  def full_name(self) -> str:
    """The fully qualified name of the recipe (e.g. `repo::path/to/recipe`, or
    `repo::module:run/recipe`)."""
    return '%s::%s' % (self.repo.name, self.name)

  def gen_tests(self) -> Iterator[recipe_test_api.TestData]:
    """Runs this recipe's GenTests function.

    Yields all TestData fixtures for this recipe. Fills in the .expect_file
    property on each with an absolute path to the expectation file.
    """
    resolved_deps = _resolve(
      self.repo.recipe_deps, self.normalized_TEST_DEPS, 'TEST_API', None, None
    )
    filtered_deps = {
      local_name: resolved_dep
      for local_name, resolved_dep in resolved_deps.items()
      if resolved_dep is not None
    }

    test_deps_cls = self.global_symbols.get('TEST_DEPS')
    if isinstance(test_deps_cls, type) and dataclasses.is_dataclass(
      test_deps_cls
    ):
      api = test_deps_cls(**filtered_deps)
    else:
      api = recipe_test_api.RecipeTestApi(module=None)
      api.__dict__.update(filtered_deps)

    for test_data in self.global_symbols['GenTests'](api):
      test_data.expect_file = (
        os.path.join(
          self.expectation_dir,
          test_util.filesystem_safe(test_data.name),
        )
        + '.json'
      )
      yield test_data

  @functools.cached_property
  def normalized_DEPS(self) -> dict[str, tuple[str, str]]:
    """Returns a normalized form of the DEPS specification for this object.

    The normalized form looks like:

       {"local_name": ("repo_name", "module_name")}

    This reads the recipe code.
    """
    return parse_deps_spec(
      self.repo.name,
      self.global_symbols.get('DEPS', ()),
      self.global_symbols,
      source=self.path,
    )

  @functools.cached_property
  def normalized_TEST_DEPS(self) -> dict[str, tuple[str, str]]:
    """Returns a normalized form of the TEST_DEPS specification for GenTests."""
    test_deps_spec = self.global_symbols.get(
      'TEST_DEPS'
    ) or self.global_symbols.get('DEPS', ())
    return parse_deps_spec(
      self.repo.name, test_deps_spec, self.global_symbols, source=self.path
    )

  def mk_api(
    self,
    engine: engine_mod.RecipeEngine,
    test_data: (
      recipe_test_api.TestData | recipe_test_api.DisabledTestData | None
    ) = None,
  ) -> recipe_api.RecipeScriptApi:
    """Makes a RecipeScriptApi, suitable for use with run_steps.

      * engine (RecipeEngine) - The engine to use for running.
      * test_data (BaseTestData) - The test data to build the api with.

    Returns RecipeScriptApi.
    """
    test_data = test_data or recipe_test_api.DisabledTestData()

    resolved_deps = _resolve(
      self.repo.recipe_deps, self.normalized_DEPS, 'API', engine, test_data
    )
    for _, (warning, importer) in enumerate(_collect_import_warnings(self)):
      from .warn import record

      record.GLOBAL.record_import_warning(warning, importer)

    test_data_inst = test_data.get_module_test_data(None)
    resource_path = config_types.Path(
      config_types.ResolvedBasePath.for_recipe_script_resources(
        test_data.enabled, self
      )
    )
    repo_path = config_types.Path(
      config_types.ResolvedBasePath.for_bundled_repo(
        test_data.enabled, self.repo
      )
    )
    deps = {k: v for k, v in resolved_deps.items() if v is not None}

    deps_cls = self.global_symbols.get('DEPS')
    if isinstance(deps_cls, type) and dataclasses.is_dataclass(deps_cls):
      return cast(Callable[..., recipe_api.RecipeScriptApi], deps_cls)(
        test_data_inst, resource_path, repo_path, **deps
      )

    api = recipe_api.RecipeScriptApi(test_data_inst, resource_path, repo_path)
    api.__dict__.update(deps)
    return api

  def run_steps(
    self, api: recipe_api.RecipeScriptApi, engine: engine_mod.RecipeEngine
  ) -> Any:
    """Runs this recipe's RunSteps function.

    Args:
      * api (RecipeScriptApi) - The api object corresponding to this recipe
        (built with mk_api.)
      * engine (RecipeEngine) - The engine to use for running.

    Returns the result of RunSteps.
    """
    properties_def = self.global_symbols['PROPERTIES']
    env_properties_def = self.global_symbols.get('ENV_PROPERTIES')

    if properties_def and env_properties_def:
      if not proto_support.is_message_class(properties_def):
        raise ValueError(
          'Recipe has ENV_PROPERTIES with old-style PROPERTIES. '
          'Use a proto message for both, or use the old-style envvar '
          'support.'
        )

    # ENV_PROPERTIES only supported in protobuf mode.
    if proto_support.is_message_class(properties_def) or env_properties_def:
      args: list[
        recipe_api.RecipeScriptApi | google.protobuf.message.Message
      ] = [api]

      if properties_def:
        # New-style Protobuf PROPERTIES.
        args.append(_parse_input_properties(engine.properties, properties_def))

      if env_properties_def:
        args.append(
          jsonpb.ParseDict(
            {k.upper(): v for k, v in engine.environ.items()},
            env_properties_def(),
            ignore_unknown_fields=True,
          )
        )

      recipe_result = self.global_symbols['RunSteps'](*args)
    else:
      # Old-style Property dict.
      # NOTE: late import to avoid early protobuf import
      from . import property_invoker

      recipe_result = property_invoker.invoke_with_properties(
        self.global_symbols['RunSteps'],
        engine.properties,
        cast(Mapping[str, str], engine.environ),
        properties_def,
        api=api,
      )
    return recipe_result


def _parse_input_properties(
  properties: Mapping[str, Any],
  properties_def: type[google.protobuf.message.Message],
) -> google.protobuf.message.Message:
  """Decodes input properties as JSONPB into a new `properties_def` message.

  Keys beginning with '$' are reserved for the recipe engine and recipe modules,
  and are not decoded.

  Args:
    * properties - The input properties of the recipe engine.
    * properties_def - The protobuf message class to decode into.

  Raises jsonpb.ParseError as _parse_properties_message does.
  """
  return _parse_properties_message(
    {k: v for k, v in properties.items() if not k.startswith('$')},
    properties_def,
  )


def _parse_properties_message(
  properties: Any,
  properties_def: type[google.protobuf.message.Message],
) -> google.protobuf.message.Message:
  """Decodes a JSON object as JSONPB into a new `properties_def` message.

  JSONPB accepts every field under up to two keys: its proto field name (e.g.
  `some_field`) and its JSON name (e.g. `someField`), which may be the same.
  If they are distinct property keys, `properties` can contain both. The decoded
  value would then depend on the order of the keys, so this is rejected instead.

  Only the fields of `properties_def` itself are checked this way, not the
  fields of messages nested in it.

  Args:
    * properties - The JSON object to decode.
    * properties_def - The protobuf message class to decode into.

  Raises jsonpb.ParseError if `properties` cannot be decoded, including when
  two of its keys refer to the same field.
  """
  # Anything but a JSON object is left for jsonpb.ParseDict to deal with.
  if isinstance(properties, Mapping):
    for field in properties_def.DESCRIPTOR.fields:
      if (
        field.name != field.json_name
        and field.name in properties
        and field.json_name in properties
      ):
        raise jsonpb.ParseError(
          f'Keys {field.name!r} and {field.json_name!r} both set field '
          f'{field.full_name!r}; only one of them may be given.'
        )

  return jsonpb.ParseDict(
    properties, properties_def(), ignore_unknown_fields=True
  )


def _scan_recipe_directory(path: str) -> Iterator[str]:
  """Internal helper to yield recipe names for all recipe files under a path."""
  for root, dirs, files in os.walk(path):
    dirs[:] = [x for x in dirs if not x.endswith(('.expected', '.resources'))]
    for file_name in files:
      if not file_name.endswith('.py'):
        continue
      file_path = os.path.join(root, file_name)
      # raw_recipe_name has native path separators (e.g. '\\' on windows)
      raw_recipe_name = file_path[len(path) + 1 : -len('.py')]
      yield raw_recipe_name.replace(os.path.sep, '/')


# Field names from base API classes that should not be treated as DEPS recipe modules.
_BASE_API_FIELDS: frozenset[str] = frozenset(
  set(typing.get_type_hints(recipe_api.RecipeScriptApi))
  | set(typing.get_type_hints(recipe_test_api.RecipeTestApi))
)


def parse_deps_spec(
  repo_name: str,
  deps_spec: Sequence[str] | Mapping[str, str] | object,
  globalns: Mapping[str, Any] | None = None,
  *,
  source: str,
) -> dict[str, tuple[str, str]]:
  """Parses a DEPS mapping from inside a recipe or recipe module's __init__.py,
  and returns a deps map in the form of:

      {localname: (repo_name, module_name)}

  Note that this is a purely lexical transformation; no dependencies are looked
  up or verified to exist.

  Accepts:

     DEPS = ['module', 'repo/other_module']
     DEPS = {'local_name': 'module', 'other_name': 'repo/module'}
     or @dataclass class DEPS

  Args:
    * repo_name - Repo that unscoped dependencies should be resolved against.
    * deps_spec - The deps specification.
    * globalns: The global namespace dictionary used to resolve annotations.
    * source - Source file where DEPS lives, for errors.

  Returns fully qualified deps dict of {localname: (repo_name, module_name)}
  """

  def _parse_dep_name(name: str) -> tuple[str, str]:
    # dependencies can look like:
    #  * name            # uses current repo_name
    #  * repo_name/name  # explicit repo_name
    head, sep, tail = name.partition('/')
    return (head, tail) if sep else (repo_name, name)

  # Sequence declaration
  if isinstance(deps_spec, (list, tuple)):
    deps = {}
    for dep_name in deps_spec:
      d_repo_name, d_module = _parse_dep_name(dep_name)
      if d_module in deps:
        raise ValueError(
          f'You specified two dependencies with the name {d_module} in {source}'
        )
      deps[d_module] = (d_repo_name, d_module)

  # Dict declaration
  elif isinstance(deps_spec, dict):
    deps = {
      local_name: _parse_dep_name(dep_name)
      for local_name, dep_name in deps_spec.items()
    }

  # Dataclass declaration
  elif isinstance(deps_spec, type) and dataclasses.is_dataclass(deps_spec):
    deps = _parse_deps_class(deps_spec, source, globalns)

  elif not deps_spec:
    return {}

  else:
    raise ValueError(
      f'Unknown DEPS type {type(deps_spec).__name__} in {source}'
    )

  return deps


def _parse_deps_class(
  deps_spec: type[object],
  source: str,
  globalns: Mapping[str, Any] | None = None,
) -> dict[str, tuple[str, str]]:
  """Validates that a DEPS or TEST_DEPS class has no custom methods and returns deps."""
  for name, member in deps_spec.__dict__.items():
    if name.startswith('__') and name.endswith('__'):
      continue
    if (
      inspect.isfunction(member)
      or inspect.ismethod(member)
      or isinstance(member, (classmethod, staticmethod, property))
    ):
      raise ValueError(
        f"Cannot define custom method '{name}' on {deps_spec.__name__} in"
        f" {source}. {deps_spec.__name__} is only used for type hinting and"
        " custom methods will not be available at runtime."
      )

  deps = {}
  hints = typing.get_type_hints(deps_spec, localns=globalns)
  for field_name, ann in hints.items():
    if field_name in _BASE_API_FIELDS:  # Don't process base class type hints.
      continue
    parts = ann.__module__.split('.')
    if len(parts) >= 3 and parts[0] == 'RECIPE_MODULES':
      deps[field_name] = (parts[1], parts[2])
    else:
      raise ValueError(
        f"Cannot infer DEPS path from {ann!r} in field '{field_name}'"
      )
  return deps


_WarningRootT = TypeVar('_WarningRootT', bound=RecipeModule | Recipe)


def _collect_import_warnings(
  root: _WarningRootT,
) -> set[tuple[str, _WarningRootT | RecipeModule]]:
  """Traverses the dependency tree from root and collects all import warnings.

  Returns a set of (fully-qualified warning name, importing recipe or
  recipe module) tuple.
  """
  ret: set[tuple[str, _WarningRootT | RecipeModule]] = set()
  recipe_deps = root.repo.recipe_deps
  for _, (repo_name, module_name) in root.normalized_DEPS.items():
    module = recipe_deps.repos[repo_name].modules[module_name]
    for warning in module.warnings:
      if '/' not in warning:
        warning = '/'.join((repo_name, warning))
      ret.add((warning, root))
    ret.update(module._cumulative_import_warnings)
  return ret


def _instantiate_test_api(
  module: RecipeModule,
  resolved_deps: Mapping[str, recipe_test_api.RecipeTestApi | None],
) -> recipe_test_api.RecipeTestApi:
  """Instantiates the RecipeTestApi class from the given imported recipe module.

  Args:
    * resolved_deps ({local_name: None|instantiated recipe test api}) - The
      resolved RecipeTestApi instances which this module has in its DEPS. Deps
      whose value is None will be omitted. These deps will all be populated on
      `retval.m` (the ModuleInjectionSite).

  Returns the instantiated RecipeTestApi subclass.
  """
  inst = module.TEST_API(module)
  assert isinstance(inst, recipe_test_api.RecipeTestApi)
  inst.m.__dict__.update(
    {
      local_name: resolved_dep
      for local_name, resolved_dep in resolved_deps.items()
      if resolved_dep is not None
    }
  )
  setattr(inst.m, module.name, inst)
  return inst


def _instantiate_api(
  engine: engine_mod.RecipeEngine,
  test_data: recipe_test_api.TestData | recipe_test_api.DisabledTestData,
  fqname: str,
  module: RecipeModule,
  test_api: recipe_test_api.RecipeTestApi,
  resolved_deps: Mapping[str, recipe_api.RecipeApi | None],
) -> recipe_api.RecipeApi:
  """Instantiates the RecipeApi subclass from the given imported recipe
  module.

  Args:
    * engine (run.RecipeEngine) - The recipe engine we're going to use to run
      the recipe.
    * test_data (TestData) - The test data for this run.
    * fqname (string) - The fully qualified 'repo_name/module_name' of the
      module we're instantiating.
    * test_api (RecipeTestApi) - The instantiated recipe test api object for
      this module.
    * resolved_deps ({local_name: None|instantiated recipe api}) - The resolved
      RecipeApi instances which this module has in its DEPS. Deps whose
      value is None will be omitted. These deps will all be populated on
      `retval.m` (the ModuleInjectionSite).

  Returns the instantiated RecipeApi subclass.
  """
  shortname = module.name
  kwargs = {
    'module': module,
    # BUG(crbug.com/1508497): test_data will need to use canonical unique names.
    'test_data': test_data.get_module_test_data(shortname),
  }

  imported_module = module.do_import()

  properties_def = module.PROPERTIES
  global_properties_def = getattr(imported_module, 'GLOBAL_PROPERTIES', None)
  env_properties_def = getattr(imported_module, 'ENV_PROPERTIES', None)

  if properties_def and (env_properties_def or global_properties_def):
    if not proto_support.is_message_class(properties_def):
      raise ValueError(
        'Recipe has ENV_PROPERTIES/GLOBAL_PROPERTIES with old-style '
        'PROPERTIES. Use a proto message for all, or use the old-style '
        'envvar support.'
      )

  if (
    proto_support.is_message_class(properties_def)
    or env_properties_def
    or global_properties_def
  ):
    # New-style Protobuf PROPERTIES.
    args = []

    # TODO(iannucci): deduplicate this with recipe invocation code.
    if properties_def:
      assert isinstance(properties_def, type)
      args.append(
        _parse_properties_message(
          engine.properties.get('$' + fqname, {}), properties_def
        )
      )

    if global_properties_def:
      args.append(
        _parse_input_properties(engine.properties, global_properties_def)
      )

    if env_properties_def:
      args.append(
        jsonpb.ParseDict(
          {k.upper(): v for k, v in engine.environ.items()},
          env_properties_def(),
          ignore_unknown_fields=True,
        )
      )

    inst = module.API(*args, **kwargs)
  else:
    # Old-style Property dict.
    assert isinstance(properties_def, dict)
    # NOTE: late import to avoid early protobuf import
    from . import property_invoker

    inst = property_invoker.invoke_with_properties(
      module.API,
      engine.properties,
      cast(Mapping[str, str], engine.environ),
      properties_def,
      **kwargs,
    )

  inst.test_api = test_api

  inst.m.__dict__.update(resolved_deps)
  # For awful legacy reasons, we must also load the moudles CONFIG_CTX in order
  # to have the side-effect of importing all of it's *_config.py files
  # implicitly, because doing so will modify the config of other modules.
  _ = module.CONFIG_CTX

  setattr(inst.m, shortname, inst)

  # Replace class-level Requirements placeholders in the recipe API with
  # their instance-level real values.
  for k, v in module.API.__dict__.items():
    if isinstance(v, recipe_api.UnresolvedRequirement):
      setattr(inst, k, engine.resolve_requirement(v))

  inst.initialize()
  return inst


def _resolve(
  recipe_deps: RecipeDeps,
  deps_spec: Mapping[str, tuple[str, str]],
  variant: str,
  engine: engine_mod.RecipeEngine | None,
  test_data: (
    recipe_test_api.TestData | recipe_test_api.DisabledTestData | None
  ),
) -> dict[str, Any]:
  """Resolves a deps_spec to a map of {local_name: api instance}

  Args:
    * recipe_deps (RecipeDeps) - The loaded dependency repos.
    * deps_spec (list|dict) - The normalized DEPS specification as provided by
      the recipe/module.
    * variant ('API'|'TEST_API') - Which variant of the dependencies to load.
    * engine (None|run.RecipeEngine) - The recipe engine which will be used to
      drive the recipe. Must be None if variant == 'TEST_API'.
    * test_data (None|TestData) - The test data which will be used for the
      recipe run. Must be None if variant == 'TEST_API'.

  Returns {'local_name': loaded api instance}.
  """
  assert variant in ('API', 'TEST_API')
  if variant == 'TEST_API':
    assert engine is None
    assert test_data is None
  else:
    # NOTE: late import to avoid import cycle
    # NOTE: late import to avoid early protobuf import
    from . import engine as engine_mod

    assert isinstance(engine, engine_mod.RecipeEngine)
    assert isinstance(test_data, recipe_test_api.BaseTestData)

  @attr.s(frozen=True)
  class cache_entry:
    api: recipe_api.RecipeApi | None = attr.ib(
      validator=attr.validators.optional(
        attr_util.attr_superclass(recipe_api.RecipeApi)
      )
    )
    test_api: recipe_test_api.RecipeTestApi = attr.ib(
      validator=attr_util.attr_superclass(recipe_test_api.RecipeTestApi)
    )

    def pick(
      self,
    ) -> recipe_api.RecipeApi | recipe_test_api.RecipeTestApi | None:
      return self.api if variant == 'API' else self.test_api

  # map of (repo_name, module_name) -> cache_entry
  instance_cache: dict[tuple[str, str], cache_entry | None] = {}

  def _inner(
    repo_name: str, module_name: str, loading_chain: list[tuple[str, str]]
  ) -> cache_entry:
    key = (repo_name, module_name)
    if key in instance_cache:
      cached = instance_cache[key]
      if cached is None:
        first = loading_chain.index(key)
        raise exceptions.CyclicalDependencyError(
          '%r has a cyclical dependency. Loading chain %r.'
          % ('%s/%s' % key, loading_chain[first:])
        )
      return cached
    instance_cache[key] = None
    loading_chain += [key]

    module = recipe_deps.repos[repo_name].modules[module_name]
    deps_spec = module.normalized_DEPS

    test_api = _instantiate_test_api(
      module,
      {
        local_name: _inner(d_repo_name, d_module, loading_chain).test_api
        for local_name, (d_repo_name, d_module) in deps_spec.items()
      },
    )

    fqname = '%s/%s' % (repo_name, module_name)
    api = None
    if variant == 'API':
      assert engine is not None
      assert test_data is not None
      api = _instantiate_api(
        engine,
        test_data,
        fqname,
        module,
        test_api,
        {
          local_name: _inner(d_repo_name, d_module, loading_chain).api
          for local_name, (d_repo_name, d_module) in deps_spec.items()
        },
      )

    result = cache_entry(api, test_api)

    instance_cache[key] = result
    return result

  ret = {
    local_name: _inner(d_repo_name, d_module, []).pick()
    for local_name, (d_repo_name, d_module) in deps_spec.items()
  }

  # Always instantiate the path module at least once so that string functions on
  # Path objects work. This extra load doesn't actually attach the loaded path
  # module to the api return, so if recipes want to use the path module, they
  # still need to import it. If the recipe already loaded the path module
  # (somewhere, could be transitively), then this extra load is a no-op.
  # TODO(iannucci): The way paths work need to be reimplemented sanely :/
  _inner('recipe_engine', 'path', [])

  return ret
