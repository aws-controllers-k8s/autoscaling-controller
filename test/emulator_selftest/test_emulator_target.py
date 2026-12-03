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

"""Self-tests for the emulator skip hooks in test/e2e/emulator_target.py.

Lives outside test/e2e so pytest never auto-loads the e2e conftest. The
test_real_e2e_conftest_* test executes that conftest's source with boto3, acktest
and the e2e package stubbed, so new conftest imports may need new stubs. Run with
`-p pytester`:

    PYTHONPATH=test python -m pytest -p pytester test/emulator_selftest -q
"""

import importlib.util
import sys
import types
from pathlib import Path

# Load by path: a normal import would execute e2e/__init__.py, which pulls in acktest.
_MODULE_PATH = Path(__file__).resolve().parents[1] / "e2e" / "emulator_target.py"
_spec = importlib.util.spec_from_file_location("emulator_target", _MODULE_PATH)
emulator_target = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(emulator_target)

CONFTEST = f'''
import importlib.util

_spec = importlib.util.spec_from_file_location("emulator_target", r"{_MODULE_PATH}")
emulator_target = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(emulator_target)

def pytest_configure(config):
    emulator_target.register_markers(config)

def pytest_collection_modifyitems(config, items):
    emulator_target.apply_emulator_skips(items)
'''

SAMPLE_TESTS = '''
import pytest

@pytest.mark.emulator_skip("needs real IAM")
def test_marked():
    assert True

def test_unmarked():
    assert True
'''


def _run(pytester, monkeypatch, target):
    if target is None:
        monkeypatch.delenv(emulator_target.TARGET_ENV, raising=False)
    else:
        monkeypatch.setenv(emulator_target.TARGET_ENV, target)
    pytester.makeconftest(CONFTEST)
    pytester.makepyfile(test_sample=SAMPLE_TESTS)
    return pytester.runpytest("-rs")


def test_emulator_target_skips_marked_test(pytester, monkeypatch):
    result = _run(pytester, monkeypatch, "emulator")
    result.assert_outcomes(passed=1, skipped=1)
    result.stdout.fnmatch_lines(["*emulator: needs real IAM*"])


def test_unset_target_runs_all_tests(pytester, monkeypatch):
    result = _run(pytester, monkeypatch, None)
    result.assert_outcomes(passed=2)


def test_other_target_runs_all_tests(pytester, monkeypatch):
    result = _run(pytester, monkeypatch, "aws")
    result.assert_outcomes(passed=2)


E2E_CONFTEST = Path(__file__).resolve().parents[1] / "e2e" / "conftest.py"


class _FakeItem:
    def __init__(self, marked):
        self.marked = marked
        self.added = []

    def get_closest_marker(self, name):
        if self.marked and name == emulator_target.MARKER:
            return types.SimpleNamespace(args=("needs real IAM",), kwargs={})
        return None

    def add_marker(self, marker):
        self.added.append(marker)


class _FakeConfig:
    def __init__(self, runslow):
        self.runslow = runslow

    def getoption(self, name):
        return self.runslow if name == "--runslow" else False


def _load_real_e2e_conftest(monkeypatch):
    # Stub the heavy imports so the real conftest source can be executed without AWS.
    acktest = types.ModuleType("acktest")
    acktest.k8s = types.SimpleNamespace(_get_k8s_api_client=lambda: None)
    e2e = types.ModuleType("e2e")
    monkeypatch.setitem(sys.modules, "boto3", types.ModuleType("boto3"))
    monkeypatch.setitem(sys.modules, "acktest", acktest)
    monkeypatch.setitem(sys.modules, "e2e", e2e)
    monkeypatch.setitem(sys.modules, "e2e.emulator_target", emulator_target)
    namespace = {"__name__": "e2e_conftest_under_test", "__file__": str(E2E_CONFTEST)}
    exec(compile(E2E_CONFTEST.read_text(), str(E2E_CONFTEST), "exec"), namespace)
    return namespace


def test_real_e2e_conftest_skips_before_runslow_early_return(monkeypatch):
    namespace = _load_real_e2e_conftest(monkeypatch)
    monkeypatch.setenv(emulator_target.TARGET_ENV, "emulator")
    item = _FakeItem(marked=True)

    # --runslow takes the early return in the conftest; the emulator skip must still apply.
    namespace["pytest_collection_modifyitems"](_FakeConfig(runslow=True), [item])

    assert len(item.added) == 1
    assert item.added[0].name == "skip"
    assert item.added[0].kwargs["reason"] == "emulator: needs real IAM"
