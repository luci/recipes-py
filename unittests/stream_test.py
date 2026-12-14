#!/usr/bin/env vpython3
# Copyright 2015 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

from __future__ import annotations

import io

import test_env

from recipe_engine.internal import stream as stream_mod
from recipe_engine.internal.stream import annotator
from recipe_engine.internal.stream import invariants
from recipe_engine.internal.stream import simulator


class StreamTest(test_env.RecipeEngineUnitTest):
  def _example(self, engine: stream_mod.StreamEngine) -> None:
    foo = engine.new_step_stream(('foo',), False)
    foo.write_line('foo says hello to xyrself')

    bar = engine.new_step_stream(('bar',), False)
    foo.write_split('foo says hello to bar:\n  hi bar')
    bar.write_line('bar says hi, shyly')

    foo.write_line('foo begins to read a poem')
    with foo.new_log_stream('poem/proposition') as poem:
      poem.write_line('bar, thoust art soest beautiful')
      bar.add_step_text('*blushing*')
      poem.write_line('thoust goest thumpitypump..est')

    foo.add_step_link('read it online!', 'https://foospoemtobar.com/')
    foo.add_step_summary_text('read a killer poem and took a bow')
    foo.close()

    bar.set_build_property('is_babycrazy', 'true')
    bar.write_line('bar tries to kiss foo, but foo already left')
    bar.write_line('@@@KISS@foo@@@')
    bar.set_step_status('EXCEPTION', had_timeout=False)
    bar.set_step_tag('tag_key', 'tag_value')
    bar.close()

  def _example_annotations(self) -> str:
    return """@@@CURRENT_TIMESTAMP@123@@@
@@@HONOR_ZERO_RETURN_CODE@@@
@@@SEED_STEP@foo@@@
@@@STEP_CURSOR@foo@@@
@@@CURRENT_TIMESTAMP@123@@@
@@@STEP_STARTED@@@
foo says hello to xyrself
@@@SEED_STEP@bar@@@
foo says hello to bar:
  hi bar
@@@STEP_CURSOR@bar@@@
@@@CURRENT_TIMESTAMP@123@@@
@@@STEP_STARTED@@@
bar says hi, shyly
@@@STEP_CURSOR@foo@@@
foo begins to read a poem
@@@STEP_LOG_LINE@poem&#x2f;proposition@bar, thoust art soest beautiful@@@
@@@STEP_CURSOR@bar@@@
@@@STEP_TEXT@*blushing*@@@
@@@STEP_CURSOR@foo@@@
@@@STEP_LOG_LINE@poem&#x2f;proposition@thoust goest thumpitypump..est@@@
@@@STEP_LOG_END@poem&#x2f;proposition@@@
@@@STEP_LINK@read it online!@https://foospoemtobar.com/@@@
@@@STEP_SUMMARY_TEXT@read a killer poem and took a bow@@@
@@@CURRENT_TIMESTAMP@123@@@
@@@STEP_CLOSED@@@
@@@STEP_CURSOR@bar@@@
@@@SET_BUILD_PROPERTY@is_babycrazy@true@@@
bar tries to kiss foo, but foo already left
!@@@KISS@foo@@@
@@@STEP_EXCEPTION@@@
@@@CURRENT_TIMESTAMP@123@@@
@@@STEP_CLOSED@@@
@@@CURRENT_TIMESTAMP@123@@@
"""

  def fake_time(self) -> float:
    return 123

  def test_example(self) -> None:
    stringio = io.StringIO()
    engine = annotator.AnnotatorStreamEngine(
      stringio, emit_timestamps=True, time_fn=self.fake_time
    )
    with engine:
      self._example(engine)
      # Split lines for good diffs.
    self.assertEqual(
      stringio.getvalue().splitlines(), self._example_annotations().splitlines()
    )

  def test_example_wellformed(self) -> None:
    with invariants.StreamEngineInvariants() as engine:
      self._example(engine)

  def test_product_with_invariants_on_example(self) -> None:
    stringio = io.StringIO()
    engine = invariants.StreamEngineInvariants.wrap(
      annotator.AnnotatorStreamEngine(
        stringio, emit_timestamps=True, time_fn=self.fake_time
      )
    )
    with engine:
      self._example(engine)
    self.assertEqual(
      stringio.getvalue().splitlines(),
      self._example_annotations().splitlines(),
    )

  def test_write_after_close(self) -> None:
    with invariants.StreamEngineInvariants() as engine:
      foo = engine.new_step_stream(('foo',), False)
      foo.close()
      with self.assertRaises(AssertionError):
        foo.write_line('no')

  def test_log_still_open(self) -> None:
    with invariants.StreamEngineInvariants() as engine:
      foo = engine.new_step_stream(('foo',), False)
      log = foo.new_log_stream('log')  # noqa: F841
      with self.assertRaises(AssertionError):
        foo.close()

  def test_no_write_multiple_lines(self) -> None:
    with invariants.StreamEngineInvariants() as engine:
      foo = engine.new_step_stream(('foo',), False)
      with self.assertRaises(AssertionError):
        foo.write_line('one thing\nand another!')

  def test_invalid_status(self) -> None:
    with invariants.StreamEngineInvariants() as engine:
      foo = engine.new_step_stream(('foo',), False)
      with self.assertRaises(AssertionError):
        foo.set_step_status('SINGLE', had_timeout=False)

  def test_buildbot_status_constraint(self) -> None:
    with invariants.StreamEngineInvariants() as engine:
      foo = engine.new_step_stream(('foo',), False)
      foo.set_step_status('FAILURE', had_timeout=False)
      with self.assertRaises(AssertionError):
        foo.set_step_status('SUCCESS', had_timeout=False)

  def test_set_step_tags(self) -> None:
    with simulator.SimulationStreamEngine() as engine:
      foo = engine.new_step_stream(('foo',), False)
      foo.set_step_tag("step_key", "step_value")
      with self.assertRaises(AssertionError):
        foo.set_step_tag("", "")


if __name__ == '__main__':
  test_env.main()
