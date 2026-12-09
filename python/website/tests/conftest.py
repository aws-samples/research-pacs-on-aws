# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

import os
import sys

# `research_pacs` is a namespace package split across python/shared and python/website
HERE = os.path.dirname(os.path.abspath(__file__))
for subdir in ('../../shared', '..'):
  path = os.path.normpath(os.path.join(HERE, subdir))
  if path not in sys.path:
    sys.path.insert(0, path)
