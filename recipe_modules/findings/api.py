# Copyright 2024 The LUCI Authors
# Use of this source code is governed under the Apache License, Version 2.0
# that can be found in the LICENSE file.

from __future__ import annotations

import os
import struct
import zlib
from collections.abc import Sequence
from typing import Any
from typing import TYPE_CHECKING

from PB.go.chromium.org.luci.buildbucket.proto import common as common_pb2
from PB.go.chromium.org.luci.common.proto.findings import (
  findings as findings_pb,
)

from recipe_engine import recipe_api

if TYPE_CHECKING:  # pragma: no cover
  from RECIPE_MODULES.recipe_engine import findings


class FindingsAPI(recipe_api.RecipeApi):
  m: findings.DEPS

  def __init__(self, **kwargs: Any) -> None:
    super().__init__(**kwargs)
    self._tagged_current_build = False

  # file path used in the finding location to represent commit message.
  COMMIT_MESSAGE_FILE_PATH = '/COMMIT_MSG'
  # file path used in the finding location to represent a top-level comment.
  PATCHSET_LEVEL_FILE_PATH = '/PATCHSET_LEVEL'

  def upload_findings(
    self,
    findings: Sequence[findings_pb.Finding],
    step_name: str | None = None,
  ) -> None:
    """Uploads code findings to ResultDB.

    Requires ResultDB to be enabled for the current Build.

    Args:
      * findings (List(findings_pb.Finding)): Code findings to upload.
        findings definition can be found in
        https://chromium.googlesource.com/infra/luci/recipes-py/+/HEAD/recipe_proto/go.chromium.org/luci/common/proto/findings/findings.proto
      * step_name (str): optional step name for uploading findings.
    """
    if not findings:
      return
    if not self.m.resultdb.enabled:
      raise ValueError("ResultDB MUST be enabled to upload code findings")
    for f in findings:
      self._validate_finding(f)

    with self.m.step.nest(
      step_name or f'upload {len(findings)} findings to ResultDB'
    ) as presentation:
      # TODO - crbug/382600891: update the ResultDB invocation tag instead.
      if not self._tagged_current_build:
        self.m.buildbucket.add_tags_to_current_build(
          [
            common_pb2.StringPair(
              key='has_code_findings',
              value='true',
            )
          ]
        )
        self._tagged_current_build = True
      findings_proto = findings_pb.Findings(findings=findings)
      artifact_id = f'findings-{self.m.uuid.random()}'
      presentation.step_text = f'artifact_id: {artifact_id}'
      presentation.logs['findings.json'] = self.m.proto.encode(
        findings_proto, 'JSONPB'
      )
      encoded = self.m.proto.encode(findings_proto, 'BINARY')
      assert isinstance(encoded, bytes)
      contents = self._gzip_compress_deterministic(encoded)
      self.m.resultdb.upload_invocation_artifacts(
        {
          artifact_id: {
            'content_type': 'application/vnd.google.protobuf+gzip',
            'contents': contents,
          }
        },
      )

  @staticmethod
  def _gzip_compress_deterministic(data: bytes) -> bytes:
    """Compresses data with gzip deterministically across platforms.

    Python's `gzip.compress(..., mtime=0)` delegates to zlib on Python 3.11,
    which embeds the host OS into the gzip header OS byte (making outputs
    non-deterministic across platforms), and uses 255 (unknown) on newer Python
    versions. Constructing the RFC 1952 header and trailer directly around a
    raw deflate stream with mtime=0 and OS=3 (Unix/Linux) ensures identical
    output across platforms and Python versions while matching existing
    Linux-trained expectations.
    """
    # RFC 1952 10-byte gzip header: ID1=0x1f, ID2=0x8b, CM=8 (deflate), FLG=0,
    # MTIME=0, XFL=2 (max compression, level 9), OS=3 (Unix/Linux).
    header = struct.pack('<BBBBLBB', 0x1F, 0x8B, 8, 0, 0, 2, 3)
    # wbits=-15 produces a raw deflate stream without a zlib/gzip header.
    compressed = zlib.compress(data, level=9, wbits=-15)
    trailer = struct.pack('<LL', zlib.crc32(data), len(data) & 0xFFFFFFFF)
    return header + compressed + trailer

  def _validate_finding(self, finding: findings_pb.Finding) -> None:
    # TODO: yiwzhang - use https://github.com/bufbuild/protovalidate to
    # validate once the python wheel is available.
    if not finding.category:
      raise ValueError('finding category is required')
    if not finding.HasField('location'):
      raise ValueError('finding location is required')
    self._validate_location(finding.location)
    if not finding.message:
      raise ValueError('finding message is required')
    if not finding.severity_level or (
      finding.severity_level == findings_pb.Finding.SEVERITY_LEVEL_UNSPECIFIED
    ):
      raise ValueError('finding severity_level MUST be specified')
    for fix in finding.fixes or ():
      if not fix.replacements:
        raise ValueError('finding fix MUST contain at least 1 replacement')
      for replacement in fix.replacements:
        self._validate_location(replacement.location)

  def _validate_location(self, loc: findings_pb.Location) -> None:
    if not loc.HasField('source'):
      raise ValueError('location MUST specify one source')
    if loc.gerrit_change_ref:
      if not loc.gerrit_change_ref.host:
        raise ValueError('gerrit host is required')
      if not loc.gerrit_change_ref.project:
        raise ValueError('gerrit project is required')
      if not loc.gerrit_change_ref.change:
        raise ValueError('gerrit change is required')
      if not loc.gerrit_change_ref.patchset:
        raise ValueError('gerrit change patchset is required')

    if not loc.file_path:
      raise ValueError('file path is required')
    if loc.file_path not in (
      FindingsAPI.COMMIT_MESSAGE_FILE_PATH,
      FindingsAPI.PATCHSET_LEVEL_FILE_PATH,
    ) and os.path.isabs(loc.file_path):
      raise ValueError(f'file_path must be relative, got {loc.file_path}')

    if loc.HasField('range'):
      if not loc.range.start_line:
        if loc.range.end_line:
          raise ValueError(
            f'start_line is empty, implying file level comment, '
            f'but end_line is {loc.range.end_line} instead of 0'
          )
        if loc.range.start_column:
          raise ValueError(
            'start_line is empty, implying file level comment, '
            f'but start_column is {loc.range.start_column} '
            'instead of 0'
          )
        if loc.range.end_column:
          raise ValueError(
            'start_line is empty, implying file level comment, '
            f'but end_column is {loc.range.end_column} '
            'instead of 0'
          )
      elif loc.range.start_line < 0:
        raise ValueError(
          f'start_line MUST not be negative, got {loc.range.start_line}'
        )
      elif loc.range.end_line < 1:
        raise ValueError(
          'start_line is specified so end_line must be '
          f'positive, got {loc.range.end_line}'
        )
      elif loc.range.start_column < 0:
        raise ValueError(
          f'start_column MUST not be negative, got {loc.range.start_column}'
        )
      elif loc.range.end_column < 0:
        raise ValueError(
          f'end_column MUST not be negative, got {loc.range.end_column}'
        )
      elif loc.range.start_line > loc.range.end_line or (
        loc.range.start_line == loc.range.end_line
        and loc.range.start_column > loc.range.end_column
        and loc.range.end_column > 0
      ):
        raise ValueError(
          '(start_line, start_column) must not be after (end_line, end_column'
          f'), got ({loc.range.start_line}, {loc.range.start_column}) .. '
          f'({loc.range.end_line}, {loc.range.end_column})'
        )

  def populate_source_from_current_build(
    self, location: findings_pb.Location
  ) -> None:
    """Set the location source based on the input of the current build.

    This can be used for finding.location or replacement.location. Currently,
    only works for build with exactly one Gerrit change. Raise ValueError
    otherwise.
    """
    if not self.m.buildbucket.build:  # pragma: no cover
      raise ValueError('no current build')
    if not self.m.buildbucket.build.input:  # pragma: no cover
      raise ValueError('current build has no input')
    gerrit_changes = self.m.buildbucket.build.input.gerrit_changes
    if not gerrit_changes:
      raise ValueError('current build input does not contain a gerrit change')
    if len(gerrit_changes) > 1:
      raise ValueError(
        'current build input contains more than one gerrit changes'
      )
    cl = gerrit_changes[0]
    location.gerrit_change_ref.host = cl.host
    location.gerrit_change_ref.project = cl.project
    location.gerrit_change_ref.change = cl.change
    location.gerrit_change_ref.patchset = cl.patchset
