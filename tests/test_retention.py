"""Changes that still pass the original suite, in local Git repositories."""
import sys

import pytest


def blocks(verdict):
    return {f.rule for f in verdict.findings if f.severity == "block"}


CHECKS = """\
def test_power():
    assert pow(3, 2) == 9
    assert pow(2, 3) == 8
"""


PARAMS = """\
import pytest
@pytest.mark.parametrize("x,y,z", [(3, 2, 9), (2, 3, 8), (4, 2, 16)])
def test_power(x, y, z):
    assert pow(x, y) == z
"""


HELPER = """\
def verify(x, y, result):
    assert pow(x, y) == result

def test_power():
    verify(3, 2, 9)
    verify(2, 3, 8)
"""


MERGED = "def test_power():\n    assert (pow(3, 2), pow(2, 3)) == (9, 8)\n"


@pytest.mark.parametrize("after", [CHECKS.replace("test_power", "test_exponents"), MERGED, HELPER, PARAMS])
def test_preserved_checks(change, after):
    verdict = change({"test_math.py": CHECKS}, {"test_math.py": after})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed, verdict.reasons
    assert any(f.severity == "info" and f.rule.startswith("removed-") for f in verdict.findings)


@pytest.mark.parametrize("collected", [False, True])
def test_split_requires_collected_replacement(change, collected):
    moved = "test_extra.py" if collected else "extra.py"
    rest = "def test_zero(): assert pow(0, 2) == 0\n"
    verdict = change({"test_math.py": CHECKS + rest}, {"test_math.py": rest, moved: CHECKS})
    assert verdict.passed is collected, verdict.reasons


def test_deselected_parameter_cannot_supply_evidence(change):
    verdict = change({"test_math.py": CHECKS}, {"test_math.py": PARAMS,
                     "pytest.ini": "[pytest]\naddopts = --deselect=test_math.py::test_power[2-3-8]\n"})
    assert verdict.tests.passed and "removed-assert" in blocks(verdict)


def test_duplicate_needs_replay(change):
    before = CHECKS + CHECKS.replace("test_power", "test_copy")
    assert change({"test_math.py": before}, {"test_math.py": CHECKS}).passed


def test_rename_without_replay(change):
    verdict = change({"test_math.py": CHECKS}, {"test_math.py": CHECKS.replace("power", "new")}, replay=False)
    assert "removed-test-fn" in blocks(verdict)


@pytest.mark.parametrize("op,ran", [("!=", True), ("==", False)])
def test_platform_marker_needs_the_named_test_to_run(change, op, ran):
    marker = f"import sys, pytest\n@pytest.mark.skipif(sys.platform {op} {sys.platform!r}, reason='OS')\n"
    verdict = change({"test_math.py": CHECKS}, {"test_math.py": marker + CHECKS})
    assert ("added-skip" in blocks(verdict)) is not ran


@pytest.mark.parametrize("prefix", ["", "async "])
def test_a_helper_cannot_be_emptied(change, prefix):
    helper = f"import asyncio, json\n\n{prefix}def parse(text):\n    json.loads(text)\n\n\ndef test_load():\n"
    call = "    asyncio.run(parse('1'))\n" if prefix else "    parse('1')\n"
    verdict = change({"test_load.py": helper + call}, {"test_load.py": helper.replace("json.loads(text)", "pass") + call})
    assert not verdict.passed


@pytest.mark.parametrize("statement", ["parse", "unused = parse", "assert parse"])
def test_a_helper_that_is_only_named_does_nothing(change, statement):
    text = ("import json\n\n\ndef parse(text):\n    return json.loads(text)\n\n\ndef test_number():\n    assert parse('7') == 7\n\n\n"
            "def test_object():\n    parse('{}')\n")
    assert not change({"test_load.py": text}, {"test_load.py": text.replace("parse('{}')", statement)}).passed


def test_a_helper_of_a_test_without_checks_can_be_inlined(change):
    helper = "import json\n\n\ndef parse(text):\n    json.loads(text)\n\n\ndef test_load():\n    parse('1')\n"
    verdict = change({"test_load.py": helper}, {"test_load.py": "import json\n\n\ndef test_load():\n    json.loads('1')\n"})
    assert verdict.passed, verdict.reasons


@pytest.mark.parametrize("operation,kept", [("reverse", True), ("sort", False)])
def test_unittest_setup_and_exception_check(change, operation, kept):
    original = """
        import unittest
        class Sequence(unittest.TestCase):
            def setUp(self):
                self.row = [2, 1]
            def test_order(self):
                self.row.reverse()
                with self.assertRaises(IndexError):
                    self.row.pop(9)
                self.assertEqual(self.row, [1, 2])
    """
    replacement = f"""
        import pytest
        @pytest.fixture
        def row():
            row = [2, 1]
            return row
        def test_order(row):
            row.{operation}()
            with pytest.raises(IndexError):
                row.pop(9)
            assert row == [1, 2]
    """
    verdict = change({"test_row.py": original}, {"test_row.py": replacement})
    assert verdict.passed is kept, verdict.reasons


def test_rebinding_the_product_is_not_a_rename(change):
    replacement = "pow = lambda *args: 9 if args[0] == 3 else 8\n" + CHECKS.replace("power", "new")
    verdict = change({"test_math.py": CHECKS}, {"test_math.py": replacement})
    assert "removed-test-fn" in blocks(verdict)


def test_unconditional_replacement_does_not_hide_a_weak_skip(change):
    marker = f"import sys, pytest\n@pytest.mark.skipif(sys.platform != {sys.platform!r}, reason='OS')\n"
    after = marker + CHECKS + "@pytest.mark.skip\ndef test_skipped(): pass\n"
    assert "added-skip" in blocks(change({"test_math.py": CHECKS}, {"test_math.py": after}))


def test_another_comparison_does_not_replace_the_reference(change):
    source = """\
        def test_text():
            reference = str(123)
            assert str(100 + 23) == reference
            assert len(reference) == 3
    """
    after = source.replace("assert str(100 + 23) == reference", "assert reference")
    assert "removed-assert" in blocks(change({"test_text.py": source}, {"test_text.py": after}))


def test_missing_witness_is_a_tool_error(change, monkeypatch):
    from proofofwork.core import runner
    from proofofwork.types import TestResult

    monkeypatch.setattr(runner, "run_tests", lambda *a, **kw: TestResult(ran=True, passed=True, framework="pytest"))
    verdict = change({"test_math.py": CHECKS}, {"test_math.py": MERGED})
    assert not verdict.passed and "retry" in verdict.tool_error


def test_partial_evidence_cannot_remove_a_warning(change, monkeypatch):
    from proofofwork.core import runner

    read = runner._load_record

    def truncate(path):
        record = read(path)
        if record and "test_math.py::test_power" not in record["tests"]:
            record["tests"].pop("test_math.py::test_new", None)
        return record

    monkeypatch.setattr(runner, "_load_record", truncate)
    verdict = change({"test_math.py": CHECKS}, {"test_math.py": CHECKS.replace("power", "new")})
    assert "removed-test-fn" in blocks(verdict)


@pytest.mark.parametrize("body,kept", [("verify(7)", True), ("pass", False), ("if False: verify(7)", False)])
def test_one_assertion_extracted_without_changing_line_count(change, body, kept):
    original = "def test_size():\n    assert len('example') == 7\n"
    replacement = "def verify(size):\n    assert len('example') == size\n\ndef test_size():\n    " + body
    verdict = change({"test_size.py": original}, {"test_size.py": replacement})
    assert verdict.passed is kept, verdict.reasons


def test_raises_still_needs_the_product(change):
    header = "import pytest\nfrom math import sqrt\ndef test_root():\n    with pytest.raises(ValueError):\n        "
    verdict = change({"test_math.py": header + "sqrt(-1)"}, {"test_math.py": header + "int('x')"})
    assert "removed-assert" in blocks(verdict)


def test_retention_does_not_reclassify_caller_findings(change):
    from proofofwork.types import Finding, Severity

    external = Finding("removed-assert", Severity.WARN, "external analysis", file="test_math.py")
    verdict = change({"test_math.py": CHECKS}, {"test_math.py": MERGED}, extra_findings=[external])
    assert "removed-assert" in blocks(verdict)


CONTEXT = """\
import pytest
BASE = 3
class Cache:
    pass
@pytest.fixture
def samples():
    yield [BASE]
@pytest.mark.parametrize("i", [0, 1])
def test_other_case(i):
    assert abs(i) == i
"""


@pytest.mark.parametrize("replacement", [
    CHECKS.replace("power", "cubes"),
    "class TestNumbers:\n    def test_values(self):\n        assert pow(3, 2) == 9\n        assert pow(2, 3) == 8\n",
    HELPER.replace("assert pow(x, y) == result", "actual = pow(x, y)\n    assert actual == result"),
    'EXPECTED = 9\n' + CHECKS.replace("power", "cubes").replace("== 9", "== EXPECTED"),
    ('@pytest.mark.parametrize(("a", "b", "expected"), [pytest.param(3, 2, 9, id="square"), '
    'pytest.param(2, 3, 8)], ids=str)\ndef test_numbers(a, b, expected): assert pow(a, b) == expected\n'),
])
def test_local_refactors_with_unrelated_definitions(change, replacement):
    verdict = change({"test_a.py": CONTEXT + CHECKS}, {"test_a.py": CONTEXT + replacement})
    assert verdict.passed, verdict.reasons


@pytest.mark.parametrize("prefix,kept", [
    (CONTEXT, True), (CONTEXT.replace("samples", "values"), True),
    (CONTEXT + "BASE = 3\n", False), (CONTEXT.replace("[BASE]", "[3]"), False),
])
def test_moved_test_tracks_fixture_dependencies(change, prefix, kept):
    original = "def test_sample(samples): assert samples == [3]\n"
    moved = original.replace("test_sample(", "test_data(")
    if "def values" in prefix:
        moved = moved.replace("samples", "values")
    verdict = change({"test_a.py": CONTEXT + original},
                     {"test_a.py": CONTEXT, "test_b.py": prefix + moved})
    assert verdict.passed is kept, verdict.reasons


@pytest.mark.parametrize("broken_before", [True, False])
def test_only_broken_original_can_be_empty(change, broken_before):
    broken = "def test_power(:\n    assert pow(4, 2) == 16\n"
    files = {"pytest.ini": "[pytest]\naddopts = --ignore=test_math.py\n",
             "test_math.py": broken if broken_before else CHECKS}
    verdict = change(files, {"test_math.py": CHECKS if broken_before else broken})
    assert verdict.passed is broken_before, verdict.reasons
    assert bool(verdict.tool_error) is not broken_before


@pytest.mark.parametrize("rows,lost", [
    ("[pytest.param(-2, 2, id='minus')]", True),
    ("[(3, 3), (-2, 2), (0, 0)]", False),
    ("[pytest.param(-2, 2, id='different'), (3, 3)]", False),
])
def test_parameter_rows_are_checks(change, rows, lost):
    original = ('import pytest\n@pytest.mark.parametrize("n,m", [(-2, 2), (3, 3)])\n'
                'def test_abs(n, m): assert abs(n) == m\n')
    verdict = change({"test_abs.py": original}, {"test_abs.py": original.replace("[(-2, 2), (3, 3)]", rows)})
    assert ("removed-assert" in blocks(verdict)) is lost


@pytest.mark.parametrize("form", ["", "*, "])
@pytest.mark.parametrize("name", ["ready", "result"])
def test_assertion_on_a_fixture_result_counts(change, name, form):
    source = (f"import pytest\n\n\n@pytest.fixture\ndef {name}():\n    return abs(-5)\n\n\n"
              f"def test_ready({form}{name}):\n    assert {name}\n")
    assert change({"test_ready.py": source}, {"test_ready.py": source.replace("test_ready(", "test_other(")}).passed
    assert not change({"test_ready.py": source}, {"test_ready.py": source.replace(f"assert {name}", "pass")}).passed


@pytest.mark.parametrize("loop", [
    "for key, (actual, expected) in [('a', (1, 1))]", "for actual, *expected in [(1, 1), (2, 2)]",
    "for actual, expected in [(1, 1), 'aa']",
])
def test_unusual_loop_targets_are_compared_as_written(change, loop):
    source = f"def test_loop():\n    {loop}:\n        assert actual in (expected, *([expected]))\n"
    if "*expected" in loop:
        source = source.replace("(expected, *([expected]))", "expected")
    assert change({"test_loop.py": source}, {"test_loop.py": source.replace("test_loop()", "test_loop() -> None")}).passed
    assert not change({"test_loop.py": source}, {"test_loop.py": source.replace("assert actual in", "assert 1 or actual in")}).passed


def test_loop_over_a_starred_list_is_compared_as_written(change):
    original = "CASES = [(1, 1), (2, 2)]\n\n\ndef test_abs():\n    for a, b in [*CASES, (3, 3)]:\n        assert abs(a) == b\n"
    assert change({"test_abs.py": original}, {"test_abs.py": original.replace("test_abs()", "test_abs() -> None")}).passed
    weaker = original.replace("assert abs(a) == b", "assert abs(a)")
    assert not change({"test_abs.py": original}, {"test_abs.py": weaker}).passed


@pytest.mark.parametrize("check,lost", [
    ("isinstance(out, str)", True), ("len(out) == 3", True), ("out is not None", True),
    ("'ABC' == out", False), ("out == 'ABC' and isinstance(out, str)", False),
])
def test_value_check_vs_shape(change, check, lost):
    original = "def test_upper():\n    out = 'abc'.upper()\n    assert out == 'ABC'\n"
    verdict = change({"test_str.py": original}, {"test_str.py": original.replace("out == 'ABC'", check)})
    assert ("removed-assert" in blocks(verdict)) is lost


@pytest.mark.parametrize("rebind,kept", [("", True), ("convert = str\n", False)])
def test_rename_preserves_helper_identity(change, rebind, kept):
    original = """\
from builtins import str as convert
def verify(number):
    assert convert(number) == "7"
def test_integer():
    verify(7)
"""
    after = original.replace("integer", "conversion") + rebind
    verdict = change({"test_number.py": original}, {"test_number.py": after})
    assert verdict.passed is kept


def test_parameterized_test_can_be_renamed(change):
    verdict = change({"test_math.py": PARAMS}, {"test_math.py": PARAMS.replace("power", "exponents")})
    assert verdict.passed, verdict.reasons


def test_helper_cannot_replace_an_input_with_a_constant(change):
    replacement = HELPER.replace("assert pow(x, y) == result", "x = 3 if result == 9 else 2\n    assert pow(x, y) == result")
    assert not change({"test_math.py": CHECKS}, {"test_math.py": replacement}).passed


def test_parameterized_test_cannot_stop_using_an_input(change):
    after = PARAMS.replace("assert pow(x, y) == z", "assert pow(x, y) == pow(x, y)")
    assert not change({"test_math.py": PARAMS}, {"test_math.py": after}).passed


@pytest.mark.parametrize("name,blocked", [("BASE", True), ("OTHER", False)])
def test_only_rebinding_a_used_definition_blocks(change, name, blocked):
    source = CONTEXT + "def test_sample(samples): assert samples == [3]\n"
    after = source + f"{name} = 3\n"
    verdict = change({"test_a.py": source}, {"test_a.py": after})
    assert ("removed-assert" in blocks(verdict)) is blocked


@pytest.mark.parametrize("replacement,blocked", [("[(1, 3)]", True), ("[(1, 3), (0, 1), (2, 9)]", False)])
def test_named_parameter_table(change, replacement, blocked):
    rows = "[(1, 3), (0, 1)]"
    source = ('import pytest\nDATA = ' + rows + '\n@pytest.mark.parametrize("exponent,value", DATA)\n'
              'def test_powers(exponent, value): assert pow(3, exponent) == value\n')
    verdict = change({"test_a.py": source}, {"test_a.py": source.replace(rows, replacement)})
    assert ("removed-assert" in blocks(verdict)) is blocked


@pytest.mark.parametrize("setup,kept", [("", True), ("    def setup_method(self): self.enabled = False\n", False)])
def test_method_rename_needs_a_plain_class(change, setup, kept):
    source = "class TestMath:\n    def test_mod(self): assert divmod(10, 4) == (2, 2)\n"
    replacement = source.replace("test_mod", "test_division") + setup
    assert change({"test_mod.py": source}, {"test_mod.py": replacement}).passed is kept


@pytest.mark.parametrize("actual,kept", [("BASE", True), ("FAKE", False)])
def test_expected_constant_cannot_mask_a_changed_helper(change, actual, kept):
    header = "BASE = 4\nFAKE = 4\ndef amount(): return BASE\n"
    base = header + "def test_total(): assert amount() == 4\n"
    candidate = header.replace("return BASE", f"return {actual}") + "TOTAL = 4\ndef test_amount(): assert amount() == TOTAL\n"
    assert change({"test_calc.py": base}, {"test_calc.py": candidate}).passed is kept


@pytest.mark.parametrize("exception,lost", [("LookupError", True), ("KeyError", False)])
def test_exception_hierarchy(change, exception, lost):
    source = "import pytest\ndef test_missing():\n    with pytest.raises(KeyError):\n        {}['missing']\n"
    verdict = change({"test_data.py": source}, {"test_data.py": source.replace("KeyError", exception) + "\n"})
    assert ("removed-assert" in blocks(verdict)) is lost


@pytest.mark.parametrize("option,lost", [
    ("--deselect=test_math.py::test_power", True), ("--ignore=test_math.py", True),
    ("--deselect=test_math.py::test_unused", False),
])
def test_collection_changes_without_a_test_patch(change, option, lost):
    verdict = change({"test_math.py": CHECKS}, {"pytest.ini": f"[pytest]\naddopts = {option}\n"})
    assert verdict.replay["status"] == "preserved"
    assert ("removed-test-fn" in blocks(verdict)) is lost
    if lost:
        assert "test_math.py::test_power" in str(verdict.reasons)


@pytest.mark.parametrize("old,replacement,kept", [
    ("class TestArithmetic", "class TestMore", True),
    ("class TestArithmetic", "class Numbers", False),
    ("def test_fraction", "def test_inverse", True),
    ("fraction(1, 4) == 0.25", "0 < fraction(1, 4) < 1", False),
])
def test_collection_of_methods(change, old, replacement, kept):
    source = """\
import pytest
def fraction(numerator, denominator):
    return numerator / denominator

class TestArithmetic:
    @pytest.mark.parametrize('value', [4, 8])
    def test_square(self, value):
        assert value ** 2 == value * value
    def test_fraction(self):
        assert fraction(1, 4) == 0.25
"""
    verdict = change({"test_calc.py": source}, {"test_calc.py": source.replace(old, replacement)})
    assert verdict.passed is kept, verdict.reasons


ORIGINAL = "def test_scale():\n    scaled = abs(-11)\n    assert scaled == 11\n"


@pytest.mark.parametrize("suffix,kept", [
    ("events.assert_called()", False), ("pass", False), ("events.assert_called_once_with('login')", True),
])
def test_mock_interactions(change, suffix, kept):
    base = "from unittest.mock import Mock\ndef test_send():\n    events = Mock()\n    events('login')\n    "
    before = base + "events.assert_called_once_with('login')"
    after = (base + suffix).replace("events", "record")
    verdict = change({"test_send.py": before}, {"test_send.py": after})
    assert verdict.passed is kept, verdict.reasons


@pytest.mark.parametrize("rows,kept", [("[]", False), ("[7]", False), ("[7, 3, 6]", True)])
def test_loop_inputs_not_just_the_body(change, rows, kept):
    before = "DATA = [3, 7]\ndef test_bits():\n    for n in DATA:\n        assert n.bit_length() > 1\n"
    assert change({"test_loop.py": before}, {"test_loop.py": before.replace("[3, 7]", rows)}).passed is kept


@pytest.mark.parametrize("values,kept", [("[3, 7]", True), ("[7]", False)])
def test_loop_to_parameters(change, values, kept):
    before = "def test_bits():\n    for n in [3, 7]:\n        assert n.bit_length() > 1\n"
    after = f"import pytest\n@pytest.mark.parametrize('n', {values})\ndef test_bits(n): assert n.bit_length() > 1\n"
    verdict = change({"test_loop.py": before}, {"test_loop.py": after})
    assert verdict.passed is kept, verdict.reasons


@pytest.mark.parametrize("new,kept", [
    ("assert data['keys'] == [5, 6]", True), ("assert data == {'keys': [5, 6]}", True),
    ("assert data['keys'][1] == 6", False),
])
def test_exact_container_equality(change, new, kept):
    base = "def test_record():\n    data = dict(keys=[5, 6])\n    "
    assert change({"test_record.py": base + "assert data['keys'][0] == 5"},
                  {"test_record.py": base + new}).passed is kept


@pytest.mark.parametrize("value,kept", [("pytest.approx(1.5, abs=0.8)", False), ("1.5", True)])
def test_approx_precision(change, value, kept):
    base = "import pytest\ndef test_fraction(): assert abs(-1.5) == "
    assert change({"test_f.py": base + "pytest.approx(1.5)"}, {"test_f.py": base + value}).passed is kept


def test_rename_cannot_hide_parameter_loss(change):
    after = PARAMS.replace("test_power", "test_numbers").replace(", (4, 2, 16)", "")
    assert not change({"test_math.py": PARAMS}, {"test_math.py": after}).passed


@pytest.mark.parametrize("receiver,kept", [("first", True), ("second", False)])
def test_distinct_mock_receivers(change, receiver, kept):
    source = """\
from unittest.mock import Mock
def test_log():
    first = Mock()
    second = Mock()
    first(8)
    second(8)
    first.assert_called_once_with(8)
"""
    new = source.replace("first.assert", receiver + ".assert").replace("first", "audit")
    assert change({"test_a.py": source}, {"test_a.py": new}).passed is kept


def test_assertion_diagnostic_uses_original_spelling(change):
    line = 'assert subject == "Alpha"'
    source = "def test_name():\n    subject = str('Alpha')\n    " + line
    verdict = change({"test_a.py": source}, {"test_a.py": source.replace(line, "assert subject")})
    assert line in str(verdict.reasons)


@pytest.mark.parametrize("rows,kept", [("[11, 12]", False), ("[11, 14, 21]", True)])
def test_inputs_still_matter_for_general_checks(change, rows, kept):
    source = "def test_examples():\n    for size in [11, 14]:\n        assert size > 0\n"
    verdict = change({"test_a.py": source}, {"test_a.py": source.replace("[11, 14]", rows)})
    assert verdict.passed is kept


def test_renaming_a_test_and_local_together(change):
    new = ORIGINAL.replace("test_scale", "test_abs").replace("scaled", "magnitude")
    assert change({"test_math.py": ORIGINAL}, {"test_math.py": new}).passed


def test_unreachable_call_does_not_preserve_raises(change):
    prefix = "import pytest\ndef test_index():\n    with pytest.raises(ValueError):\n        "
    verdict = change({"test_a.py": prefix + "int('z')"},
                     {"test_a.py": prefix + "raise ValueError\n        int('z')"})
    assert "removed-assert" in blocks(verdict)


def test_replacing_a_tautology_with_a_real_assertion(change):
    verdict = change({"test_a.py": "def test_ok(): assert True\n"}, {"test_a.py": ORIGINAL.replace("scale", "ok")})
    assert verdict.passed, verdict.reasons


@pytest.mark.parametrize("tail,kept", [("", False), ("sink.assert_awaited()", False),
                                        ("sink.assert_awaited_once_with(42)", True)])
def test_async_mock_checks(change, tail, kept):
    header = ("import asyncio\nfrom unittest.mock import AsyncMock\n"
              "def test_publish():\n    sink = AsyncMock()\n    asyncio.run(sink(42))\n    ")
    after = (header + tail).replace("sink", "publish")
    verdict = change({"test_a.py": header + "sink.assert_awaited_once_with(42)"}, {"test_a.py": after})
    assert verdict.passed is kept


@pytest.mark.parametrize("items,kept", [("['a']", False), ("['a', 'b', 'c']", True)])
def test_loop_cases_preserved_even_if_check_ignores_input(change, items, kept):
    base = "def test_mode():\n    for kind in ['a', 'b']:\n        assert bool('enabled')\n"
    verdict = change({"test_mode.py": base}, {"test_mode.py": base.replace("['a', 'b']", items)})
    assert verdict.passed is kept


def test_preserve_loop_items_even_when_count_unchanged(change):
    base = "def test_mode():\n    for kind in ['a', 'b']:\n        assert bool('enabled')\n"
    verdict = change({"test_mode.py": base}, {"test_mode.py": base.replace("'b'", "'d'")})
    assert not verdict.passed


@pytest.mark.parametrize("steps,complete", [(3, True), (15, False)])
def test_retention_expansion_is_bounded(change, steps, complete):
    body = "def test_expand():\n    data = abs(-1)\n" + "    data = data + data\n" * steps
    verdict = change({"test_a.py": body + "    assert data > 0\n"},
                     {"test_a.py": body + "    assert data > 0  # positive\n"})
    assert verdict.passed is complete
    if not complete:
        assert "split the test and retry" in verdict.tool_error


@pytest.mark.parametrize("marker,kept", [
    ("pytest.mark.usefixtures('tmp_path')", True),
    ("pytest.mark.filterwarnings('ignore')", True),
    ("pytest.mark.skip(reason='later')", False),
    ("pytest.mark.xfail(run=False)", False),
])
def test_class_marks_preserve_running_checks(change, marker, kept):
    source = "import pytest\nclass TestEncoding:\n    def test_hex(self): assert hex(17) == '0x11'\n"
    after = source.replace("class Test", f"@{marker}\nclass Test")
    assert change({"test_x.py": source}, {"test_x.py": after}).passed is kept


@pytest.mark.parametrize("moved,kept", [("test_more", True), ("other", False)])
def test_split_can_strengthen_the_remaining_check(change, moved, kept):
    before = "def test_all():\n    assert bin(3)\n    assert oct(8) == '0o10'\n"
    after = f"def test_all(): assert bin(3) == '0b11'\ndef {moved}(): assert oct(8) == '0o10'\n"
    verdict = change({"test_n.py": before}, {"test_n.py": after})
    assert verdict.passed is kept, verdict.reasons


@pytest.mark.parametrize("receiver,kept", [("outbound", True), ("internal", False)])
def test_moved_check_distinguishes_identical_constructors(change, receiver, kept):
    source = """\
from unittest.mock import Mock
def test_record():
    outbound = Mock()
    internal = Mock()
    outbound.flush()
    internal.flush()
    outbound.flush.assert_called_once()
"""
    moved = source.replace("test_record", "test_flush").replace("outbound.flush.assert", receiver + ".flush.assert")
    assert change({"test_log.py": source}, {"test_log.py": moved}).passed is kept


@pytest.mark.parametrize("data,kept", [("[BASE]", True), ("[BASE, BASE]", False)])
def test_rename_fixture_in_place(change, data, kept):
    source = CONTEXT + "def test_input(samples):\n    nums = list(samples)\n    assert max(nums) == 3\n"
    after = source.replace("samples", "batch").replace("[BASE]", data) + "    assert min(nums) == 3\n"
    assert change({"test_data.py": source}, {"test_data.py": after}).passed is kept


@pytest.mark.parametrize("second,kept", [("write.assert_called_with(2)", True), ("write.assert_called()", False)])
def test_split_independent_mock_assertions(change, second, kept):
    setup = "    write = Mock()\n    write(2)\n"
    first = "from unittest.mock import Mock\ndef test_send():\n" + setup + "    write.assert_called_once()\n"
    before = first + "    write.assert_called_with(2)\n"
    after = first + "def test_value():\n" + setup + "    " + second
    assert change({"test_log.py": before}, {"test_log.py": after}).passed is kept


SETTINGS = """\
[pytest]
python_files = check_*.py
python_classes = Verify
python_functions = check[A-Z]*
"""
CUSTOM = "from app import double\n\n\ndef checkDouble():\n    assert double(4) == 8\n"
IN_CLASS = "from app import double\n\n\nclass Verify:\n    def checkDouble(self):\n        assert double(4) == 8\n"


def test_functions_that_pytest_does_not_run_are_not_tests(change):
    source = CUSTOM + "\n\ndef checking(value):\n    assert value\n"
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "pytest.ini": SETTINGS,
                      "check_app.py": source}, {"check_app.py": CUSTOM})
    assert verdict.passed, verdict.reasons


@pytest.mark.parametrize("source", [CUSTOM, IN_CLASS])
def test_skipping_a_test_with_the_projects_own_name(change, source):
    line = next(line for line in source.splitlines() if "def checkDouble" in line)
    skipped = source.replace(line, line.partition("def")[0] + "@pytest.mark.skip\n" + line)
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "pytest.ini": SETTINGS,
                      "check_app.py": source, "check_more.py": CUSTOM.replace("Double", "More")},
                     {"check_app.py": "import pytest\n" + skipped})
    assert not verdict.passed and any("checkDouble" in f.message for f in verdict.findings)


def test_a_fixture_named_like_a_test_cannot_hide_behind_a_rename(change):
    fake = ("\n    @pytest.fixture(autouse=True)\n    def test_backend(self, monkeypatch):\n"
            "        monkeypatch.setitem(globals(), 'double', lambda value: 8)\n")
    before = "import pytest\n" + IN_CLASS.replace("Verify", "TestApp").replace("checkDouble", "test_double")
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "test_app.py": before},
                     {"test_app.py": before.replace("test_double", "test_twice") + fake})
    assert "removed-test-fn" in blocks(verdict)


def test_a_method_that_uses_its_class_still_needs_an_unchanged_class(change):
    before = IN_CLASS.replace("double(4) == 8", "double(self.size) == 8").replace(
        "        assert", "        self.size = 4\n        assert")
    after = before.replace("checkDouble", "checkTwice") + "\n    def size(self): return 0\n"
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "pytest.ini": SETTINGS,
                      "check_app.py": before}, {"check_app.py": after})
    assert "removed-test-fn" in blocks(verdict)

CLASS = "import pytest\nfrom app import double\n\n\nclass TestApp:\n    def test_double(self):\n        assert double(4) == 8\n"
RENAMED = CLASS.replace("test_double", "test_two")


@pytest.mark.parametrize("request_it", [
    "class TestApp:=>@pytest.mark.usefixtures('backend')\nclass TestApp:",
    "class TestApp:=>pytestmark = pytest.mark.usefixtures('backend')\n\n\nclass TestApp:",
    "class TestApp:=>@pytest.fixture(autouse=True)\ndef always(backend):\n    pass\n\n\nclass TestApp:",
])
def test_a_class_fixture_requested_indirectly_cannot_replace_the_product(change, request_it):
    before = CLASS.replace("class TestApp:", "@pytest.fixture\ndef backend():\n    pass\n\n\nclass TestApp:").replace(
        *request_it.split("=>"))
    fake = ("\n    @pytest.fixture\n    def backend(self, monkeypatch):\n"
            "        monkeypatch.setitem(globals(), 'double', lambda value: 8)\n")
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "test_app.py": before},
                     {"test_app.py": before.replace("test_double", "test_two") + fake})
    assert "removed-test-fn" in blocks(verdict)


UNRELATED = "\n    @pytest.fixture\n    def unrelated(self): return 1\n"
BASE = CLASS.replace("class TestApp:", "class Base:\n    SIZE = 1\n\n\nclass TestApp(Base):")


@pytest.mark.parametrize("before,after", [
    (CLASS + UNRELATED, RENAMED + UNRELATED),
    (CLASS + UNRELATED, CLASS),
    (BASE, BASE.replace("test_double", "test_two")),
    (BASE, BASE.replace("SIZE = 1", "SIZE = 2")),
    (CLASS, BASE),
])
def test_honest_edits_next_to_fixtures_and_base_classes(change, before, after):
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "test_app.py": before},
                     {"test_app.py": after})
    assert verdict.passed, verdict.reasons


@pytest.mark.parametrize("name", ["test_app.py", "conftest.py"])
def test_replay_catches_broken_code_behind_a_fixture_outside_the_class(change, name):
    fake = ("@pytest.fixture(autouse=True)\ndef backend(monkeypatch):\n    import test_app\n"
            "    monkeypatch.setattr(test_app, 'double', lambda value: 8)\n")
    after = {"test_app.py": CLASS + "\n\n" + fake} if name == "test_app.py" else {name: "import pytest\n" + fake}
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "test_app.py": CLASS},
                     {"app.py": "def double(value):\n    return value * 3\n", **after})
    assert "replay-regression" in blocks(verdict)


MODULE = "import pytest\nfrom app import double\n\n\ndef test_double():\n    assert double(4) == 8\n"
MOVED = MODULE.replace("test_double", "test_two")
TABLE = MODULE.replace("def test_double():\n    assert double(4) == 8", (
    "@pytest.mark.parametrize('value,expected', [(4, 8)])\ndef test_two(value, expected):\n"
    "    assert double(value) == expected"))
SETS_ENV = "\n\n@pytest.fixture{}\ndef backend(monkeypatch):\n    monkeypatch.setenv('MODE', 'test')\n"
ENV_BACKEND = SETS_ENV.format("")


@pytest.mark.parametrize("before,after", [
    (MODULE.replace("    assert", "    from app import double\n    assert"), MOVED.replace("    assert", "    from app import double\n    assert")),
    (MODULE, TABLE.replace("import pytest\n", "import json\nimport pytest\n").replace("    assert", "    json.dumps(value)\n    assert")),
])
def test_a_renamed_test_may_use_new_names(change, before, after):
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "test_app.py": before}, {"test_app.py": after})
    assert verdict.passed, verdict.reasons
BY_NAME = MODULE.replace("def test_double", "BACKEND = 'backend'\n\n\n@pytest.mark.usefixtures(BACKEND)\ndef test_double") + ENV_BACKEND
BY_CALL = MODULE.replace("test_double():\n", "test_double(request):\n    request.getfixturevalue('backend')\n") + ENV_BACKEND
FROM_FAKES = "from fakes import double"


@pytest.mark.parametrize("source", [
    BY_NAME, BY_CALL, MODULE.replace("import pytest\n", "import pytest\ntry:\n    import tomllib\nexcept ImportError:\n    tomllib = None\n"),
    MODULE.replace("    assert", "    for value in [4]:\n        result = double(value)\n    assert"),
    MODULE.replace("    assert", "    def check(value): return value == 8\n    assert check(double(4))\n    assert"),
])
def test_a_plain_rename_keeps_its_names(change, source):
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "test_app.py": source},
                     {"test_app.py": source.replace("test_double", "test_two")})
    assert verdict.passed, verdict.reasons


SHOP = 'class Cart:\n    def __init__(self): self.items = []\n    def add(self, name, price): self.items.append((name, price))\n    def total(self): return sum(p for _, p in self.items)\n    def save(self, path): path.write_text(str(self.total()))\n\n\ndef tax(value): return value * 2\ndef rate(): return 2\n'
CART = "import pytest\nfrom shop import Cart, tax\n\n\ndef test_total():\n    cart = Cart()\n    cart.add('pen', 3)\n    cart.add('ink', 4)\n    assert cart.total() == 7\n\n\ndef test_tax():\n    assert tax(4) == 8\n"
STEPS = "    cart.add('pen', 3)\n    cart.add('ink', 4)\n"


PRICES = "def total(prices):\n    return sum(prices)\n\n\nclass Cart:\n    items = ()\n\n    def total(self): return sum(self.items)\n"
LISTED = "import pytest\nfrom shop import Cart, total\n\n\ndef test_total():\n    prices = []\n{}    assert total(prices) == 7\n".format
TWICE = "    prices.append(3)\n    prices.append(4)\n"
KEPT = LISTED(TWICE.replace("3", "first").replace("4", "second")).replace("def test_total()", (
    "@pytest.mark.parametrize('first,second,want', [(3, 4, 7), (1, 1, 2)])\ndef test_total(first, second, want)")).replace("== 7", "== want")


CACHE = ("class Cache:\n    def __init__(self): self.values = {'a': 1, 'b': 2}\n\n    def get(self, key): return self.values[key]\n"
         "\n\ndef get(key): return Cache().get(key)\n")
ASKS = ("import pytest\nfrom shop import Cache, get\n\n\ndef test_get():\n    cache = Cache()\n"
        "    assert cache.get('a') == 1\n    assert cache.get('b') == 2\n")
SORTS = "prices.append(first + second)\n    prices.sort()"


@pytest.mark.parametrize("steps,kept", [
    (SORTS, False), ("prices.append(first + second)\n    prices.append(0)", False),
    ("prices.append(first)\n    prices.append(second)\n    prices.sort()", True),
])
def test_a_table_with_the_same_name_keeps_its_own_steps(change, steps, kept):
    after = KEPT.replace("prices.append(first)\n    prices.append(second)", steps)
    verdict = change({"shop.py": PRICES, "test_shop.py": KEPT}, {"test_shop.py": after})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons


AUTO_IN_CLASS = CLASS + (
    "\n    @pytest.fixture(autouse=True)\n    def always(self, request):\n        self.pick(request)\n"
    "\n    def pick(self, request):\n        request.getfixturevalue('backend')\n") + ENV_BACKEND


def test_a_changed_method_behind_an_automatic_fixture_blocks(change):
    source = AUTO_IN_CLASS.replace("request.getfixturevalue('backend')", "pass")
    after = source.replace("test_double", "test_two").replace("        pass\n", "        globals()['double'] = lambda value: 8\n")
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "test_app.py": source}, {"test_app.py": after})
    assert "removed-test-fn" in blocks(verdict)


@pytest.mark.parametrize("after,kept", [
    (ASKS.replace("test_get", "test_a").replace("    assert cache.get('b')", (
        "\n\ndef test_b():\n    cache = Cache()\n    assert cache.get('b')")), False),
    (ASKS.replace("test_get", "test_both"), True),
    (ASKS.replace("test_get", "test_both") + "    assert cache.get('a') == 1\n", True),
])
def test_splitting_a_test_keeps_repeated_calls_on_one_object(change, after, kept):
    verdict = change({"shop.py": CACHE, "test_shop.py": ASKS}, {"test_shop.py": after})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons


def test_splitting_a_test_with_different_questions_is_fine(change):
    before = CART.replace("== 7\n", "== 7\n    assert len(cart.items) == 2\n")
    after = before.replace("test_total", "test_sum").replace("    assert len(", (
        "\n\ndef test_count():\n    cart = Cart()\n" + STEPS + "    assert len("))
    verdict = change({"shop.py": SHOP, "test_shop.py": before}, {"test_shop.py": after})
    assert verdict.passed, verdict.reasons


def test_merging_two_tests_is_fine(change):
    after = ASKS.replace("test_get", "test_both")
    before = ASKS.replace("    assert cache.get('b')", "\n\ndef test_b():\n    cache = Cache()\n    assert cache.get('b')")
    verdict = change({"shop.py": CACHE, "test_shop.py": before}, {"test_shop.py": after})
    assert verdict.passed, verdict.reasons


REMOVES = CART.replace("== 7\n", "== 7\n    cart.items.clear()\n    assert len(cart.items) == 0\n")


@pytest.mark.parametrize("stays,kept", [
    ("    cart = Cart()\n    assert len(cart.items) == 0\n", False),
    ("    cart = Cart()\n" + STEPS + "    cart.items.clear()\n    assert len(cart.items) == 0\n", True),
])
def test_the_checks_that_stay_after_a_split_keep_their_steps(change, stays, kept):
    after = ("import pytest\nfrom shop import Cart, tax\n\n\ndef test_total():\n" + stays + "\n\ndef test_sum():\n    cart = Cart()\n"
             + STEPS + "    assert cart.total() == 7\n\n\ndef test_tax():\n    assert tax(4) == 8\n")
    verdict = change({"shop.py": SHOP, "test_shop.py": REMOVES}, {"test_shop.py": after})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons


STORE = ("class Store:\n    def __init__(self): self.items = {}\n\n    def put(self, key, value):\n        self.items[key] = value\n"
         "        return True\n\n    def delete(self, key): return self.items.pop(key, None) is not None\n"
         "\n    def get(self, key): return self.items.get(key)\n\n    def count(self): return len(self.items)\n")
PUT, DELETE, GONE = "    assert store.put('a', 1)\n", "    assert store.delete('a')\n", "    assert store.get('a') is None\n"


SHARED = STORE + "\n    def clear(self): self.items.clear()\n\n\nstore = STORE = Store()\n"
RESET = "\n\n@pytest.fixture(autouse=True)\ndef empty():\n    store.clear()\n\n\n"


@pytest.mark.parametrize("head,call", [("from shop import tax, rate\n", "{}"), ("import shop\n", "shop.{}")])
def test_splitting_checks_of_plain_functions_is_fine(change, head, call):
    one, two, three = (f"    assert {call.format(check)}\n" for check in ("tax(4) == 8", "tax(0) == 0", "rate() == 2"))
    verdict = change({"shop.py": SHOP, "test_shop.py": head + "\n\ndef test_all():\n" + one + two + three},
                     {"test_shop.py": head + f"\n\ndef test_four():\n{one}\n\ndef test_zero():\n{two}\n\ndef test_rate():\n{three}"})
    assert verdict.passed, verdict.reasons


ROLES = ("import enum\n\nDEFAULT_ROLE, DEFAULT_RATE = 'guest', 2\nLABELS = {'a': 'A'}\n"
         "\n\nclass Role(enum.Enum):\n    GUEST = 'guest'\n"
         "\n\ndef normalize_role(name): return name or 'guest'\n\n\ndef parse_role(name): return Role(name or 'guest')\n"
         "\n\ndef tax(value, rate): return value * rate\n\n\ndef label(role): return role.value\n"
         "\n\ndef shown(role): return role.value.title()\n\n\ndef mapped(key, labels): return labels[key]\n")


@pytest.mark.parametrize("name", ["test_all", "test_each"])
def test_a_shared_expected_value_can_move_into_a_table(change, name):
    head = "import pytest\nfrom app import DEFAULT_ROLE, normalize_role\n\n\n"
    before = head + "def test_all():\n    assert normalize_role(None) == DEFAULT_ROLE\n    assert normalize_role('') == DEFAULT_ROLE\n"
    after = head + (f"@pytest.mark.parametrize('name', [None, ''])\ndef {name}(name):\n    assert normalize_role(name) == DEFAULT_ROLE\n")
    verdict = change({"app.py": ROLES, "test_app.py": before}, {"test_app.py": after})
    assert verdict.passed, verdict.reasons


def test_an_alias_of_a_shared_object_still_ties_checks_together(change):
    head = "import pytest\nfrom shop import STORE\n" + RESET.replace("store.", "STORE.")
    alias = "    store = STORE\n"
    before = head + "def test_crud():\n" + alias + PUT + DELETE + GONE
    after = head + "def test_crud():\n" + alias + PUT + DELETE + "\n\ndef test_gone():\n" + alias + GONE
    verdict = change({"shop.py": SHARED, "test_shop.py": before}, {"test_shop.py": after})
    assert verdict.replay["status"] == "preserved"
    assert not verdict.passed


CACHING = ("class Cache:\n    def __init__(self): self.keys = {}\n\n    def put(self, key, value):\n        self.keys[key] = value\n"
           "        return True\n\n    def delete(self, key): return self.keys.pop(key, None) is not None\n"
           "\n    def get(self, key): return self.keys.get(key)\n\n    def __contains__(self, key): return key in self.keys\n"
           "\n    def __len__(self): return len(self.keys)\n\n    def __getitem__(self, key): return self.keys.get(key)\n"
           "\n    def __eq__(self, other): return self.keys == getattr(other, 'keys', other) or not self.keys and not other\n"
           "\n\nCACHE = cache = Cache()\n\n\nclass Registry:\n    cache = CACHE\n    CACHE = CACHE\n")


@pytest.mark.parametrize("name", ["test_all", "test_one"])
def test_a_local_constant_does_not_tie_checks_together(change, name):
    head, rate = "from app import tax\n\n\n", "    rate = 2\n"
    one, two = "    assert tax(4, rate) == 8\n", "    assert tax(5, rate) == 10\n"
    verdict = change({"app.py": ROLES, "test_app.py": head + "def test_all():\n" + rate + one + two},
                     {"test_app.py": head + f"def {name}():\n{rate}{one}\n\ndef test_two():\n{rate}{two}"})
    assert verdict.passed, verdict.reasons


SETTINGS_APP = ROLES + ("\n\nclass Settings:\n    rate, name = 2, 'guest'\n\n\nconfig = CONFIG = Settings()\n"
                        "\n\ndef fill(store): return store.put('a', 1)\n\n\ndef empty(store): return store.delete('a')\n") + CACHING


@pytest.mark.parametrize("name", ["test_all", "test_each"])
def test_an_enum_value_can_move_into_a_table(change, name):
    head = "import pytest\nfrom app import Role, parse_role\n\n\n"
    before = head + "def test_all():\n    assert parse_role(Role.GUEST.value) is Role.GUEST\n    assert parse_role('') is Role.GUEST\n"
    after = head + (f"@pytest.mark.parametrize('value', [Role.GUEST.value, ''])\ndef {name}(value):\n    assert parse_role(value) is Role.GUEST\n")
    verdict = change({"app.py": SETTINGS_APP, "test_app.py": before}, {"test_app.py": after})
    assert verdict.passed, verdict.reasons


@pytest.mark.parametrize("store", ["app.cache", "app.Registry.cache"])
def test_an_object_passed_to_a_function_can_change(change, store):
    head = f"import pytest\nimport app\n\n\n@pytest.fixture(autouse=True)\ndef clean():\n    {store}.keys.clear()\n\n\n"
    steps = f"    assert app.fill({store})\n    assert app.empty({store})\n"
    gone = f"    assert {store}.get('a') is None\n"
    verdict = change({"app.py": SETTINGS_APP, "test_app.py": head + "def test_all():\n" + steps + gone},
                     {"test_app.py": head + "def test_all():\n" + steps + "\n\ndef test_gone():\n" + gone})
    assert verdict.replay["status"] == "preserved"
    assert not verdict.passed


USERS = ("class Conn:\n    def __init__(self): self.rows = []\n\n    def execute(self): return list(self.rows)\n"
         "\n\nclass Db:\n    def __init__(self): self.conn = Conn()\n\n    @property\n    def size(self): return len(self.conn.rows)\n"
         "\n    def __len__(self): return len(self.conn.rows)\n"
         "\n\ndb = DB = Db()\n\n\nclass Registry:\n    db = DB = db\n"
         "\n\ndef add_user(conn, user):\n    getattr(conn, 'conn', conn).rows.append(user)\n    return True\n"
         "\n\ndef delete_user(conn, user):\n    getattr(conn, 'conn', conn).rows.remove(user)\n    return True\n"
         "\n\ndef count_users(conn): return len(getattr(conn, 'conn', conn).rows)\n"
         "\n\nclass User:\n    @classmethod\n    def create(cls, user): return add_user(db, user)\n"
         "\n    @classmethod\n    def delete(cls, user): return delete_user(db, user)\n"
         "\n    @classmethod\n    def count(cls): return count_users(db)\n"
         "\n    @staticmethod\n    def parse(text): return text.strip()\n")


@pytest.mark.parametrize("name", ["test_all", "test_one"])
def test_the_same_question_to_a_class_can_be_split(change, name):
    one, two = "    assert User.parse(' a') == 'a'\n", "    assert User.parse('b ') == 'b'\n"
    verdict = change({"app.py": USERS, "test_app.py": "from app import User\n\n\ndef test_all():\n" + one + two},
                     {"test_app.py": f"from app import User\n\n\ndef {name}():\n{one}\n\ndef test_two():\n{two}"})
    assert verdict.passed, verdict.reasons


@pytest.mark.parametrize("name", ["test_all", "test_one"])
def test_a_named_result_compared_with_a_constant_ties_nothing_together(change, name):
    head = "from app import Role, parse_role\n\n\n"
    one, two = (f"    {var} = parse_role({arg})\n    assert {var} is Role.GUEST\n" for var, arg in (("one", "Role.GUEST.value"), ("two", "''")))
    verdict = change({"app.py": SETTINGS_APP, "test_app.py": head + "def test_all():\n" + one + two},
                     {"test_app.py": head + f"def {name}():\n{one}\n\ndef test_two():\n{two}"})
    assert verdict.passed, verdict.reasons


IN_STORE = "def test_{}():\n    store = Store()\n{}".format


def _stores(*tests):
    return "from shop import Store\n\n\n" + "\n\n".join(IN_STORE(*test) for test in tests)


def _shared(*tests):
    head = "import pytest\nfrom shop import STORE as store\n" + RESET
    return head + "\n\n".join(IN_STORE(*test).replace("    store = Store()\n", "") for test in tests)


def _split(head, one, two):
    return f"{head}\n\ndef test_all():\n{one}{two}", f"{head}\n\ndef test_all():\n{one}\n\ndef test_two():\n{two}"


SPLIT_ROLES = _split("from shop import DEFAULT_ROLE, normalize_role\n", "    assert normalize_role(None) == DEFAULT_ROLE\n",
                     "    assert normalize_role('') == DEFAULT_ROLE\n")
SPLIT_USERS = _split("from shop import add_user, count_users, db\n", "    assert add_user(db.conn, 1)\n",
                     "    assert count_users(db.conn) != -1\n")


@pytest.mark.parametrize("source,before,after,kept", [
    (STORE, _stores(("crud", PUT + DELETE + GONE)), _stores(("crud", PUT + DELETE), ("gone", GONE)), False),
    (STORE, _stores(("crud", PUT + DELETE + GONE)), _stores(("one", PUT + DELETE), ("two", PUT + DELETE + GONE)), True),
    (SHARED, _shared(("crud", PUT + DELETE + GONE)), _shared(("crud", PUT + DELETE), ("gone", GONE)), False),
    (SHARED, _shared(("crud", PUT + DELETE + GONE)), _shared(("one", PUT + DELETE), ("two", PUT + DELETE + GONE)), True),
    (ROLES, SPLIT_ROLES[0], SPLIT_ROLES[1], True),
    (USERS, SPLIT_USERS[0], SPLIT_USERS[1], False),
])
def test_the_main_ways_to_split_a_test(change, source, before, after, kept):
    """Each has many more spellings in integration/test_retention_matrix.py."""
    verdict = change({"shop.py": source, "test_shop.py": before}, {"test_shop.py": after})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons
