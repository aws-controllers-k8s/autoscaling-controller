# Copyright Amazon.com Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You may
# not use this file except in compliance with the License. A copy of the
# License is located at
#
#	 http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is distributed
# on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either
# express or implied. See the License for the specific language governing
# permissions and limitations under the License.

"""Skips tests that the AWS Emulator does not support when ACK_TEST_TARGET=emulator.
"""

import os

import pytest

TARGET_ENV = "ACK_TEST_TARGET"
MARKER = "emulator_skip"
DEFAULT_REASON = "not supported by AWS Emulator"


def is_emulator_target() -> bool:
    return os.environ.get(TARGET_ENV, "").casefold() == "emulator"


def register_markers(config) -> None:
    config.addinivalue_line(
        "markers", f"{MARKER}(reason): skip when {TARGET_ENV}=emulator"
    )


def apply_emulator_skips(items) -> None:
    if not is_emulator_target():
        return
    for item in items:
        marker = item.get_closest_marker(MARKER)
        if marker is None:
            continue
        reason = marker.kwargs.get("reason", marker.args[0] if marker.args else DEFAULT_REASON)
        item.add_marker(pytest.mark.skip(reason=f"emulator: {reason}"))
