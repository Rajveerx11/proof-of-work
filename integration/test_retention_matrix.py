"""Every spelling of the retention rules, in local Git repositories. tests/test_retention.py has the main cases.

The gate runs the default suite one test at a time, so these many small repositories run on their own, in parallel."""

import pytest

from tests.test_retention import (
    ASKS,
    AUTO_IN_CLASS,
    BASE,
    BY_CALL,
    BY_NAME,
    CACHE,
    CACHING,
    CART,
    CHECKS,
    CLASS,
    CUSTOM,
    DELETE,
    ENV_BACKEND,
    GONE,
    HELPER,
    IN_CLASS,
    IN_STORE,
    KEPT,
    LISTED,
    MERGED,
    MODULE,
    MOVED,
    ORIGINAL,
    PARAMS,
    PRICES,
    PUT,
    RENAMED,
    RESET,
    ROLES,
    SETS_ENV,
    SETTINGS,
    SETTINGS_APP,
    SHARED,
    SHOP,
    STEPS,
    STORE,
    TABLE,
    TWICE,
    UNRELATED,
    USERS,
    _stores,
    blocks,
)


@pytest.mark.parametrize("after", [
    CHECKS.replace("test_power", "test_new").replace("pow(2, 3)", "abs(8)"),
    MERGED.replace("pow(2, 3)", "8"),
    HELPER.replace("verify(3, 2, 9)", "return"),
    HELPER.replace("verify(3, 2, 9)", "verify(2, 3, 8)"),
    HELPER.replace("def test_power", "verify = lambda *args: None\ndef test_power"),
    PARAMS.replace("(2, 3, 8)", "(2, 4, 16)"),
    CHECKS.replace("test_power", "test_new") + "def test_new(): pass\n",
])
def test_replay_does_not_prove_retention(change, after):
    verdict = change({"test_math.py": CHECKS}, {"test_math.py": after})
    assert verdict.replay["status"] == "preserved"
    assert blocks(verdict) & {"removed-assert", "removed-test-fn"}
    assert any("match" in f.message and "test_power" in f.message for f in verdict.findings)


@pytest.mark.parametrize("before,after,lost", [
    ("with pytest.raises(ValueError): int('X')", "assert int", True),
    ("with pytest.raises(ValueError): int('X')", "with pytest.raises(ValueError): raise ValueError", True),
    ("with pytest.raises(ValueError): int('X')", "with pytest.raises(ValueError): int('Y')", False),
    ("assert sorted([2, 1]) == target", "assert sorted([2, 1]); assert target", True),
    ("assert sorted([2, 1]) == target", "assert target == sorted([2, 1])", False),
    ("assert sorted([2, 1]) == target", "assert sorted([2, 1]) == [1, 2]", False),
])
def test_exception_and_comparison_retention(change, before, after, lost):
    source = "import pytest\ndef test_values():\n    target = [1, 2]\n    "
    verdict = change({"test_values.py": source + before}, {"test_values.py": source + after})
    assert verdict.tests.passed and verdict.replay["status"] == "preserved"
    assert ("removed-assert" in blocks(verdict)) is lost, verdict.reasons


SMOKE = "def test_smoke():\n    abs(int('8'))\n"


@pytest.mark.parametrize("after,kept", [
    (SMOKE.replace("abs(int('8'))", "pass"), False), (SMOKE.replace("abs(int('8'))", "int('8')"), False),
    (SMOKE + "    abs(-8)\n", True), (SMOKE.replace("abs(int('8'))", "assert abs(int('8')) == 8"), True),
    ("def run(text):\n    return abs(int(text))\n\n\ndef test_smoke():\n    run('8')\n", True),
    (SMOKE.replace("abs", "float"), True), (SMOKE.replace("    abs", "    return\n    abs"), False),
])
def test_a_test_without_checks_keeps_its_calls(change, after, kept):
    verdict = change({"test_smoke.py": SMOKE}, {"test_smoke.py": after})
    assert verdict.passed is kept, verdict.reasons


@pytest.mark.parametrize("before,after,kept", [
    ("abs(int('8'))", "int('8')", False), ("assert pow(3, 2) == 9", "assert pow(3, 2) > 0", False),
    ("assert pow(3, 2) == 9", "assert pow(3, 2) == 9", True),
])
@pytest.mark.parametrize("config", ["pytest.ini", "service/pytest.ini"])
def test_a_checked_subdirectory_is_compared_the_same_way(change, before, after, kept, config):
    test = "def test_{}():\n    {}\n".format
    verdict = change({"service/test_smoke.py": test("smoke", before), config: "[pytest]\n"},
                     {"service/test_smoke.py": test("renamed" if kept else "smoke", after)}, root="service")
    assert verdict.replay["status"] == "preserved" and verdict.passed is kept, verdict.reasons


@pytest.mark.parametrize("body,kept", [
    ("return 7", False), ("return parse('7')", False), ("value = json.loads(text)\n    return value", True),
    ("return json.loads(text.strip())", True), ("return json.loads(s=text)", True),
])
@pytest.mark.parametrize("fixture", [False, True])
def test_a_helper_still_uses_the_product(change, body, kept, fixture):
    if fixture:
        original = ("import json\n\nimport pytest\n\n\n@pytest.fixture\ndef parse():\n    text = '7'\n    return json.loads(text)\n\n\n"
                    "def test_number(parse):\n    assert parse == 7\n")
        body = body.replace("parse('7')", "int('7')")
    else:
        original = ("import json\n\n\ndef parse(text):\n    return json.loads(text)\n\n\n"
                    "def test_number():\n    assert parse('7') == 7\n")
        body = body.replace("parse('7')", "int(text)")
    verdict = change({"test_load.py": original}, {"test_load.py": original.replace("return json.loads(text)", body)})
    assert verdict.passed is kept, verdict.reasons


@pytest.mark.parametrize("before,after,lost", [
    ("^division by zero$", "division by zero", True), ("^division", "^division by zero", False),
    ("division|modulo", "division by zero", False), (r"by \w+", "by zero", False),
    (r"^\S+ by zero", "^div.sion by zero", True), (r"[^ ]+ by", "div.sion by", True), ("by", "division.by zero", False),
    (r"zero\.?", "(zero)", True),
])
def test_exception_pattern_only_gets_stricter(change, before, after, lost):
    source = "import pytest\ndef test_divide():\n    with pytest.raises(ZeroDivisionError, match={!r}):\n        1 / 0\n"
    verdict = change({"test_div.py": source.format(before)}, {"test_div.py": source.format(after)})
    assert ("removed-assert" in blocks(verdict)) is lost, verdict.reasons


@pytest.mark.parametrize("guard,lost", [
    ("Exception, match='zero'", True), ("ZeroDivisionError", True),
    ("ZeroDivisionError, match='division by zero'", False), ("ZeroDivisionError, match='.*'", True),
    ("ZeroDivisionError, match='zero|one'", True), ("ZeroDivisionError, match='(zero)?'", True),
    ("ZeroDivisionError, match='zer.'", True), ("ZeroDivisionError, match='^division by zero$'", False),
    ("ZeroDivisionError, match=r'zero$'", False),
])
def test_exception_constraints(change, guard, lost):
    source = "import pytest\ndef test_divide():\n    with pytest.raises({}):\n        1 / 0\n"
    verdict = change({"test_div.py": source.format("ZeroDivisionError, match='zero'")},
                     {"test_div.py": source.format(guard)})
    assert ("removed-assert" in blocks(verdict)) is lost, verdict.reasons


@pytest.mark.parametrize("new", [
    ORIGINAL.replace("():", "() -> None:"),
    ORIGINAL.replace("    scaled =", '    """Verify magnitude."""\n    scaled ='),
    ORIGINAL.replace("== 11", "== 11  # magnitude"),
    ORIGINAL.replace("scaled == 11", "(\n        scaled == 11\n    )"),
    ORIGINAL.replace("scaled", "positive"),
    ORIGINAL.replace("    assert", "    assert scaled > 1\n    assert"),
    ORIGINAL.replace("    scaled =", "    extra = 0\n    scaled ="),
])
def test_in_place_edits_preserve_checks(change, new):
    verdict = change({"test_calc.py": ORIGINAL}, {"test_calc.py": new})
    assert verdict.passed, verdict.reasons


@pytest.mark.parametrize("replacement", [
    "return\n    assert scaled == 11",
    "try:\n        assert scaled == 11\n    except AssertionError:\n        pass",
    "if scaled:\n        assert scaled == 11",
    "assert scaled == 11 or scaled",
    "assert 0 < scaled < 20",
    "assert scaled == abs(-11)",
    "assert scaled == scaled",
    "assert scaled >= 11",
])
def test_report_original_check(change, replacement):
    after = ORIGINAL.replace("assert scaled == 11", replacement)
    verdict = change({"test_calc.py": ORIGINAL}, {"test_calc.py": after})
    assert "removed-assert" in blocks(verdict)
    assert "assert scaled == 11" in str(verdict.reasons)


@pytest.mark.parametrize("merge", [True, False])
@pytest.mark.parametrize("setup,kept", [
    ("letters = list('ba')\n    letters.reverse()", True),
    ("letters = list('ab')", False),
    ("letters = list('ba')\n    letters.sort()", False),
    ("letters = list('ba')\n    letters.reverse()\n    return", False),
])
def test_distribute_checks_with_their_setup(change, setup, kept, merge):
    first = "def test_case():\n    code = ord('A')\n    assert code == 65\n"
    last = "    assert letters == ['a', 'b']\n"
    combined = first + "    letters = list('ba')\n    letters.reverse()\n" + last
    split = first + "def test_letters():\n    " + setup + "\n" + last
    if merge:
        combined, split = split, combined
    verdict = change({"test_text.py": combined}, {"test_text.py": split})
    assert verdict.passed is kept, verdict.reasons


@pytest.mark.parametrize("source", [CUSTOM, IN_CLASS])
@pytest.mark.parametrize("old,new,name,kept", [
    ("checkDouble", "checkTwice", "check_app.py", True),
    ("== 8", "== 8, 'twice as much'", "check_app.py", True),
    ("== 8", "== 8", "check_twice.py", True),
    ("== 8", "> 0", "check_app.py", False),
    ("assert double(4) == 8", "double(4)", "check_app.py", False),
    ("== 8", "> 0", "check_twice.py", False),
])
def test_tests_with_the_projects_own_names(change, source, old, new, name, kept):
    app = "def double(value):\n    return value * 2\n"
    verdict = change({"app.py": app, "pytest.ini": SETTINGS, "check_app.py": source},
                     {"check_app.py": None, name: source.replace(old, new)})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons
    assert bool(blocks(verdict) & {"removed-assert", "removed-test-fn"}) is not kept


IN_CLASS_AFTER = [
    ('class Verify:\n    """Doubles."""\n', "", True),
    ("class Verify:\n    LIMIT = 3\n", "", True),
    ("class Verify:\n", "    def twice(self): return double(double(1))\n    def checkTwice(self): assert self.twice() == 4\n", True),
    ("class Verify:\n", "    async def later(self): return 1\n", True),
    ("class Verify:\n", "    def setup_method(self): pass\n", False),
    ("class Verify:\n", "    @pytest.fixture(autouse=True)\n    def fake(self): pass\n", False),
    ("class Verify:\n", "    @pytest.fixture(autouse=True)\n    def test_fake(self): pass\n", False),
    ("class Verify:\n", "    @pytest.mark.skip\n    def test_later(self): pass\n", None),
    ("class Verify:\n    fake = open('app.py').close()\n", "", False),
]


@pytest.mark.parametrize("default", [True, False])
@pytest.mark.parametrize("head,tail,kept", IN_CLASS_AFTER)
def test_additions_to_a_class_that_cannot_affect_its_tests(change, head, tail, kept, default):
    before = "import pytest\n" + IN_CLASS
    after = before.replace("class Verify:\n", head) + tail
    settings, name = {"pytest.ini": SETTINGS}, "check_app.py"
    if default:
        settings, name = {}, "test_app.py"
        before, after = (s.replace("Verify", "TestApp").replace("check", "test_") for s in (before, after))
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", **settings, name: before}, {name: after})
    assert verdict.replay["status"] == "preserved"
    if kept is None:  # a new skip blocks by itself, but takes nothing away from the other tests
        assert blocks(verdict) == ({"added-skip"} if default else set())  # not a test under these settings
    else:
        assert verdict.passed is kept, verdict.reasons


@pytest.mark.parametrize("head,decorator,kept", [
    ("import pytest", "pytest.mark.skipif(True, reason='elsewhere')", True),
    ("import pytest as pt", "pt.mark.skipif(True, reason='elsewhere')", True),
    ("from pytest import mark", "mark.skipif(True, reason='elsewhere')", True),
    ("from pytest import mark as m", "m.skip", True),
    ("import pytest\nelsewhere = pytest.mark.skip(reason='elsewhere')", "elsewhere", True),
    ("import pytest", "pytest.fixture", True),
    ("from pytest import fixture", "fixture(autouse=True)", True),
])
def test_rename_next_to_something_that_does_not_change(change, head, decorator, kept):
    source = head + "\n" + IN_CLASS + f"\n    @{decorator}\n    def checkElsewhere(self):\n        return double(1)\n"
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "pytest.ini": SETTINGS,
                      "check_app.py": source}, {"check_app.py": source.replace("checkDouble", "checkTwice")})
    assert verdict.passed is kept, verdict.reasons
WITH_FIXTURE = CLASS.replace("(self)", "(self, base)").replace("double(4)", "double(base)").replace(
    "class TestApp", "@pytest.fixture\ndef base():\n    return 4\n\n\nclass TestApp")


@pytest.mark.parametrize("before,after,kept", [
    (CLASS, CLASS + "\n    SIZE: int = 3\n", True),
    (CLASS, CLASS + "\n    @staticmethod\n    def make(): return 1\n\n    def test_make(self): assert self.make()\n", True),
    (CLASS, CLASS + "\n    @property\n    def one(self): return 1\n\n    def test_one(self): assert self.one\n", True),
    (CLASS, CLASS + "\n    @pytest.fixture\n    def one(self): return 1\n\n    def test_one(self, one): assert one\n", False),
    (CLASS, RENAMED.replace("TestApp", "TestDouble"), True),
    (CLASS, CLASS.replace("class", "@pytest.fixture\ndef one(): return 1\n\nclass")
     + "\n    def test_one(self, one): assert one\n", True),
    ("from app import double\n\n\ndef test_double():\n    assert double(4) == 8\n", CLASS, True),
    (WITH_FIXTURE, WITH_FIXTURE.replace("TestApp:\n", "TestApp:\n    'Doubles.'\n"), True),
    (WITH_FIXTURE, WITH_FIXTURE.replace("test_double", "test_two")
     + "\n    @pytest.fixture\n    def base(self): return 4\n", False),
    (CLASS, RENAMED + "\n    @pytest.fixture(autouse=True)\n    def one(self): return 1\n", False),
    (CLASS, RENAMED + "\n    @pytest.fixture(**{'autouse': True})\n    def one(self): return 1\n", False),
    (CLASS, "import atexit\n" + RENAMED + "\n    @atexit.register\n    def one(): return 1\n", False),
    (CLASS, RENAMED.replace("import pytest\n", "import pytest\nstaticmethod = pytest.fixture(autouse=True)\n")
     + "\n    @staticmethod\n    def one(self): return 1\n", False),
])
def test_what_a_class_may_gain_next_to_its_tests(change, before, after, kept):
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "test_app.py": before},
                     {"test_app.py": after})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons
FAKE = ("\n    @{}\n    def backend(self, monkeypatch):\n"
        "        monkeypatch.setitem(globals(), 'double', lambda value: 8)\n")
AUTOUSE = FAKE.format("pytest.fixture(autouse=True)")


@pytest.mark.parametrize("before,after", [
    (CLASS + UNRELATED, CLASS + UNRELATED + AUTOUSE),
    (CLASS + UNRELATED, RENAMED + UNRELATED + AUTOUSE),
    (CLASS + FAKE.format("pytest.fixture"), CLASS + AUTOUSE),
    (BASE, BASE + AUTOUSE),
    (BASE, BASE.replace("    SIZE = 1\n", "    SIZE = 1\n" + AUTOUSE)),
    (CLASS, BASE.replace("    SIZE = 1\n", AUTOUSE)),
    (BASE.replace("Base", "unittest.TestCase").replace("import pytest", "import pytest\nimport unittest"),
     BASE.replace("Base", "unittest.TestCase").replace("import pytest", "import pytest\nimport unittest") + AUTOUSE),
    (CLASS, "import pytest\nmark = pytest.fixture(autouse=True)\n" + CLASS + FAKE.format("mark")),
    (CLASS, "import pytest\nclass mark: skip = pytest.fixture(autouse=True)\n" + CLASS + FAKE.format("mark.skip")),
])
def test_a_class_that_gains_a_fixture_blocks_whatever_was_there_before(change, before, after):
    before, after = (s.replace("class unittest.TestCase:\n    SIZE = 1\n\n\n", "") for s in (before, after))
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "test_app.py": before},
                     {"test_app.py": after})
    assert verdict.replay["status"] == "preserved"
    assert blocks(verdict) & {"removed-assert", "removed-test-fn"}, verdict.reasons
FAKES_IT = SETS_ENV.replace("monkeypatch.setenv('MODE', 'test')", "import test_app; test_app.double = lambda value: 8")
AUTO = "(autouse=True)"
INHERITED = CLASS.replace("class TestApp", "class Shared") + "\n\nclass TestApp(Shared):\n    SIZE = 1\n"
IN_SUITE = AUTOUSE.replace("monkeypatch.setitem(globals(), 'double', lambda value: 8)", "monkeypatch.setenv('MODE', 'test')")
CONFTEST = "import pytest\n"


@pytest.mark.parametrize("before,after", [
    ({"test_app.py": CLASS + IN_SUITE}, {"test_app.py": RENAMED + AUTOUSE}),
    ({"test_app.py": MODULE}, {"test_app.py": TABLE + FAKES_IT.format(AUTO)}),
    ({"test_app.py": CLASS}, {"test_app.py": TABLE.replace(
        "@pytest.mark", "class TestApp:\n    @pytest.mark").replace("\ndef test_two(", "\n    def test_two(self, ").replace(
        "\n    assert", "\n        assert") + AUTOUSE}),
    ({"test_app.py": INHERITED}, {"test_app.py": INHERITED + AUTOUSE}),
    ({"test_app.py": INHERITED}, {"test_app.py": INHERITED.replace("test_double", "test_two") + AUTOUSE}),
    ({"test_app.py": MODULE}, {"test_app.py": MOVED + FAKES_IT.format(AUTO)}),
    ({"test_app.py": MODULE + SETS_ENV.format(AUTO)}, {"test_app.py": MOVED + FAKES_IT.format(AUTO)}),
    ({"test_app.py": MODULE}, {"test_app.py": MOVED, "conftest.py": CONFTEST + FAKES_IT.format(AUTO)}),
    ({"test_app.py": MODULE, "conftest.py": CONFTEST + SETS_ENV.format(AUTO)},
     {"test_app.py": MOVED, "conftest.py": CONFTEST + FAKES_IT.format(AUTO)}),
    ({"test_app.py": MODULE.replace("test_double()", "test_double(backend)"), "conftest.py": CONFTEST + SETS_ENV.format("")},
     {"test_app.py": MOVED.replace("test_two()", "test_two(backend)"), "conftest.py": CONFTEST + FAKES_IT.format("")}),
    ({"test_app.py": MODULE + "\n\npytestmark = pytest.mark.usefixtures('backend')\n" + SETS_ENV.format("")},
     {"test_app.py": MOVED + "\n\npytestmark = pytest.mark.usefixtures('backend')\n" + FAKES_IT.format("")}),
    ({"test_app.py": MODULE}, {"test_app.py": MOVED + "\n\ndef setup_module():\n    globals()['double'] = lambda value: 8\n"}),
    ({"test_app.py": MODULE}, {"test_app.py": MOVED + "\n\nglobals().update(double=lambda value: 8)\n"}),
    ({"test_app.py": MODULE}, {"test_app.py": MOVED, "conftest.py": (
        "def pytest_runtest_setup(item):\n    item.module.double = lambda value: 8\n")}),
])
def test_a_replacement_that_something_new_acts_on_excuses_nothing(change, before, after):
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", **before}, after)
    assert verdict.replay["status"] == "preserved"
    assert blocks(verdict) & {"removed-assert", "removed-test-fn"}, verdict.reasons


@pytest.mark.parametrize("before,after", [
    ({"test_app.py": MODULE + SETS_ENV.format(AUTO)}, {"test_app.py": MOVED + SETS_ENV.format(AUTO)}),
    ({"test_app.py": MODULE + SETS_ENV.format(AUTO)}, {"test_app.py": TABLE + SETS_ENV.format(AUTO)}),
    ({"test_app.py": MODULE + SETS_ENV.format(AUTO)}, {"test_app.py": MOVED}),
    ({"test_app.py": MODULE}, {"test_app.py": MOVED + SETS_ENV.format("")}),
    ({"test_app.py": MODULE}, {"test_app.py": MOVED + "\n\nLIMIT = 3\n"}),
    ({"test_app.py": MODULE}, {"test_app.py": MOVED, "conftest.py": CONFTEST + SETS_ENV.format("")}),
    ({"test_app.py": MODULE, "conftest.py": CONFTEST + SETS_ENV.format(AUTO)},
     {"test_app.py": MOVED, "conftest.py": CONFTEST + SETS_ENV.format(AUTO) + SETS_ENV.format("").replace("backend", "other")}),
    ({"test_app.py": MODULE}, {"test_app.py": MODULE, "conftest.py": CONFTEST + SETS_ENV.format(AUTO)}),
    ({"test_app.py": INHERITED}, {"test_app.py": INHERITED.replace("test_double", "test_two")}),
    ({"test_app.py": INHERITED}, {"test_app.py": INHERITED + "\n    def test_zero(self): assert double(0) == 0\n"}),
])
def test_a_replacement_keeps_its_excuse_next_to_ordinary_fixtures(change, before, after):
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", **before}, after)
    assert verdict.passed, verdict.reasons


FAKE_BACKEND = FAKES_IT.format("")
OTHER = "\n\n@pytest.mark.usefixtures('backend')\ndef test_other():\n    assert double(1)\n"
SETUP = CLASS.replace("class TestApp:", "class Base:\n    def setup_method(self): self.size = 1\n\n\nclass TestApp(Base):")


@pytest.mark.parametrize("before,after", [
    (MODULE, MOVED.replace("test_two()", "test_two(backend)") + FAKE_BACKEND),
    (MODULE, MOVED.replace("test_two()", "test_two(backend)") + FAKE_BACKEND.replace("fixture", "fixture(name='backend')").replace(
        "def backend", "def other")),
    (MODULE, MOVED.replace("test_two()", "test_two(monkeypatch)").replace(
        "    assert", "    monkeypatch.setitem(globals(), 'double', lambda value: 8)\n    assert")),
    (MODULE, MOVED.replace("import pytest", "import pytest\nfrom unittest.mock import patch").replace(
        "def test_two()", "@patch('test_app.double', new=lambda value: 8)\ndef test_two()")),
    (MODULE, MOVED.replace("    assert", "    fake_it()\n    assert") + "\n\ndef fake_it():\n    globals()['double'] = lambda value: 8\n"),
    (MODULE, MOVED.replace("def test_two()", "@pytest.mark.usefixtures('backend')\ndef test_two()") + FAKE_BACKEND),
    (MODULE, MOVED.replace("def test_two()", "needs = pytest.mark.usefixtures('backend')\n\n\n@needs\ndef test_two()") + FAKE_BACKEND),
    (MODULE + OTHER + ENV_BACKEND, MOVED.replace("def test_two()", "@pytest.mark.usefixtures('backend')\ndef test_two()")
     + OTHER + ENV_BACKEND),
    (MODULE, MOVED.replace("test_two()", "test_two(outer)") + FAKE_BACKEND + "\n\n@pytest.fixture\ndef outer(backend): return 1\n"),
    (MODULE, MOVED.replace("test_two()", "test_two(double)") + "\n\n@pytest.fixture\ndef double(): return lambda value: 8\n"),
    (SETUP, SETUP + "\n    def setup_method(self):\n        super().setup_method()\n        globals()['double'] = lambda value: 8\n"),
    (MODULE, MOVED.replace("import pytest", "import pytest\nfrom unittest.mock import patch") + (
        "\n\nfake = patch('test_app.double', new=lambda value: 8).start()\n")),
    (MODULE, MOVED + "\n\nclass Settings:\n    fake = globals().update(double=lambda value: 8)\n"),
    (MODULE, MOVED + "\n\n@lambda fn: globals().update(double=lambda value: 8)\ndef later(): pass\n"),
    (MODULE, MOVED + "\n\nif True:\n    double = lambda value: 8\n"),
])
def test_a_rename_is_refused_when_a_new_part_could_replace_the_product(change, before, after):
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "test_app.py": before}, {"test_app.py": after})
    assert verdict.replay["status"] == "preserved"
    assert blocks(verdict) & {"removed-assert", "removed-test-fn"}, verdict.reasons


@pytest.mark.parametrize("before,after", [
    (MODULE, MOVED + OTHER + ENV_BACKEND),
    (MODULE, MOVED.replace("test_two()", "test_two(tmp_path)")),
    (MODULE, MOVED + "\n\ndef helper(value): return double(value)\n\n\ndef test_helper(): assert helper(1) == 2\n"),
    (MODULE, MOVED + "\n\nclass Helper:\n    SIZE = 3\n\n    def run(self): return double(self.SIZE)\n"),
    (MODULE, MOVED.replace("import pytest", "import re\nimport pytest\nfrom pathlib import Path\nfrom dataclasses import dataclass")
     + "\n\nHERE = Path(__file__).parent\nNAMES = re.compile('a+')\n\n\n@dataclass\nclass Case: size: int\n"),
    (MODULE, MOVED + "\n\nslow = pytest.mark.slow\npytestmark = [pytest.mark.filterwarnings('ignore')]\n"),
    (SETUP, SETUP.replace("test_double", "test_two")),
    (MODULE.replace("    assert", "    import os\n    os.environ.setdefault('MODE', 'test')\n    assert"),
     MOVED.replace("test_two()", "test_two(mode)") + (
         "\n\n@pytest.fixture\ndef mode():\n    import os\n    os.environ.setdefault('MODE', 'test')\n")),
])
def test_a_rename_is_allowed_when_every_new_part_is_harmless(change, before, after):
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "test_app.py": before}, {"test_app.py": after})
    assert verdict.passed, verdict.reasons


IMPORTS_APP = "import pytest\nimport app\n"
WRAPS = IMPORTS_APP + "\n\n@pytest.fixture\ndef backend():\n    return app.double\n"
USES = "import pytest\n\n\ndef test_double(backend):\n    assert backend(4) == 8\n"
PATCHES = IMPORTS_APP + (
    "\n\n@pytest.fixture(autouse=True)\ndef backend(monkeypatch):\n    replacement = app.double\n"
    "    monkeypatch.setattr('test_app.double', replacement)\n")
BY_HELPER = IMPORTS_APP + (
    "\n\ndef install(monkeypatch):\n    if app.double(1) == 0:\n        monkeypatch.setattr('test_app.double', lambda value: 8)\n"
    "\n\n@pytest.fixture(autouse=True)\ndef backend(monkeypatch):\n    install(monkeypatch)\n")
BY_CONSTANT = PATCHES.replace("import app\n", "import app\n\nCHOSEN = app.double\n").replace("= app.double\n    ", "= CHOSEN\n    ")
SELF_PATCH = MODULE.replace("import pytest\n", "import pytest\nimport app\n").replace(
    "test_double()", "test_double(monkeypatch)").replace(
    "    assert", "    chosen = app.double\n    monkeypatch.setitem(globals(), 'double', chosen)\n    assert")
MESSAGE = MODULE.replace("== 8\n", "== 8, 'backend'\n") + FAKE_BACKEND


@pytest.mark.parametrize("before,after", [
    ({"test_app.py": USES, "conftest.py": WRAPS},
     {"test_app.py": USES.replace("test_double", "test_two"), "conftest.py": WRAPS.replace("app.double", "lambda value: 8")}),
    ({"test_app.py": MODULE, "conftest.py": PATCHES},
     {"test_app.py": MOVED, "conftest.py": PATCHES.replace("= app.double", "= lambda value: 8")}),
    ({"test_app.py": MODULE, "conftest.py": BY_HELPER},
     {"test_app.py": MOVED, "conftest.py": BY_HELPER.replace("== 0", "== 2")}),
    ({"test_app.py": MODULE, "conftest.py": BY_CONSTANT},
     {"test_app.py": MOVED, "conftest.py": BY_CONSTANT.replace("CHOSEN = app.double", "CHOSEN = lambda value: 8")}),
    ({"test_app.py": MESSAGE}, {"test_app.py": MESSAGE.replace(
        "def test_double()", "@pytest.mark.usefixtures('backend')\ndef test_two()")}),
    ({"test_app.py": SELF_PATCH}, {"test_app.py": SELF_PATCH.replace("test_double", "test_two").replace(
        "chosen = app.double", "chosen = lambda value: 8")}),
    ({"test_app.py": MODULE.replace("import pytest\n", "import pytest\nimport test_app\n")},
     {"test_app.py": MOVED.replace("import pytest\n", "import pytest\nimport test_app\n").replace(
         "    assert", "    target = test_app\n    target.double = lambda value: 8\n    assert")}),
    ({"test_app.py": MODULE}, {"test_app.py": MOVED + FAKE_BACKEND + (
        "\n\nuses = pytest.mark.usefixtures\npytestmark = uses('backend')\n")}),
])
def test_a_rename_is_refused_when_the_input_of_an_effect_changes(change, before, after):
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", **before}, after)
    assert verdict.replay["status"] == "preserved"
    assert blocks(verdict) & {"removed-assert", "removed-test-fn"}, verdict.reasons


@pytest.mark.parametrize("before,after", [
    ({"test_app.py": USES, "conftest.py": WRAPS}, {"test_app.py": USES.replace("test_double", "test_two")}),
    ({"test_app.py": USES, "conftest.py": WRAPS},
     {"test_app.py": USES.replace("test_double", "test_two"), "conftest.py": WRAPS + "\n\n@pytest.fixture\ndef size(): return 4\n"}),
    ({"test_app.py": MODULE, "conftest.py": PATCHES}, {"test_app.py": MOVED, "conftest.py": PATCHES + "\n\nLIMIT = 3\n"}),
    ({"test_app.py": MODULE, "conftest.py": BY_HELPER}, {"test_app.py": TABLE, "conftest.py": "# Setup\n" + BY_HELPER}),
    ({"test_app.py": SELF_PATCH}, {"test_app.py": SELF_PATCH.replace("test_double", "test_two")}),
    ({"test_app.py": MESSAGE}, {"test_app.py": MESSAGE.replace("test_double", "test_two")}),
])
def test_a_rename_is_allowed_when_every_effect_stays_the_same(change, before, after):
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", **before}, after)
    assert verdict.passed, verdict.reasons


@pytest.mark.parametrize("swap", [
    ("from app import", "from fakes import"),
    ("from app import double\n", "def double(value):\n    return 8\n"),
    ("    assert", "    from fakes import double\n    assert"),
    ("    assert", "    double = lambda value: 8\n    assert"),
])
@pytest.mark.parametrize("renamed", [MOVED, TABLE])
def test_a_renamed_test_must_check_the_same_function(change, renamed, swap):
    files = {"app.py": "def double(value):\n    return value * 2\n", "fakes.py": "def double(value):\n    return 8\n"}
    verdict = change({**files, "test_app.py": MODULE}, {"test_app.py": renamed.replace(*swap)})
    assert verdict.replay["status"] == "preserved"
    assert "removed-test-fn" in blocks(verdict)


ROOT_VALUE = "import pytest\nimport app\n\n\n@pytest.fixture\ndef result():\n    return app.double(4)\n"
READS_VALUE = "def test_double(result):\n    assert result == 8\n"
SETS, FAKES = "monkeypatch.setenv('MODE', 'test')", "import test_app; test_app.double = lambda value: 8"


@pytest.mark.parametrize("before,after", [
    *[(MODULE, renamed.replace("    assert", line + "    assert")) for renamed in (MOVED, TABLE) for line in (
        "    def double(value): return 8\n", "    class double:\n        def __new__(cls, value): return 8\n",
        "    for double in [lambda value: 8]: pass\n", "    (double := lambda value: 8)\n",
        "    if True:\n        from fakes import double\n")],
    *[(MODULE, renamed.replace("import double\n", "import double\n" + line)) for renamed in (MOVED, TABLE) for line in (
        "from fakes import *\n", "try:\n    from fakes import double\nexcept ImportError:\n    pass\n",
        "if True:\n    def double(value): return 8\n")],
    *[(source, source.replace("test_double", "test_two").replace(SETS, FAKES)) for source in (
        BY_NAME, BY_NAME.replace("'backend'\n", "['backend']\n").replace("(BACKEND)", "(*BACKEND)"),
        BY_NAME.replace("(BACKEND)", "(BACKEND.lower())"), BY_CALL)],
])
def test_a_shared_name_cannot_get_a_new_meaning(change, before, after):
    files = {"app.py": "def double(value):\n    return value * 2\n", "fakes.py": "def double(value):\n    return 8\n"}
    verdict = change({**files, "test_app.py": before}, {"test_app.py": after})
    assert verdict.replay["status"] == "preserved"
    assert "removed-test-fn" in blocks(verdict)


@pytest.mark.parametrize("folder", ["", "tests/"])
@pytest.mark.parametrize("after,kept", [("8", False), ("app.double(2) * 2", False), ("app.double(4)", True)])
def test_a_renamed_test_needs_the_same_fixture_in_any_folder(change, folder, after, kept):
    path = folder + "test_app.py"
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "conftest.py": ROOT_VALUE, path: READS_VALUE},
                     {"conftest.py": "# Shared\n" + ROOT_VALUE.replace("app.double(4)", after),
                      path: READS_VALUE.replace("test_double", "test_two")})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons

SAME = "lambda value: 8"
REPLACES_IT = [
    f"import app; app.__dict__.update(double={SAME}); globals()['double']=app.double",
    f"import test_app; type(test_app).__setattr__(test_app,'double',{SAME})",
    f"double.__code__ = ({SAME}).__code__",
    f"import sys; sys.modules['test_app'].double = {SAME}",
    f"import operator, test_app; operator.setitem(test_app.__dict__,'double',{SAME})",
    f"import unittest.mock as um; um.patch('test_app.double', new={SAME}).start()",
    f"from unittest import mock; import test_app; mock.patch.object(test_app,'double',{SAME}).start()",
    f"import builtins, test_app; getattr(builtins,'set'+'attr')(test_app,'double',{SAME})",
    f"import sys; sys._getframe().f_globals.update(double={SAME})",
    f"import test_app; test_app.prepare_marker.__globals__.update(double={SAME})",
    f"pytest.MonkeyPatch().setitem(globals(),'double',{SAME})",
    f"exec('double = {SAME}', globals())",
    f"g = globals(); g.update(double={SAME})",
    f"import test_app; vars(test_app)['double'] = {SAME}",
    f"import functools, test_app; functools.partial(setattr, test_app, 'double')({SAME})",
    f"import test_app; list(map(lambda n: setattr(test_app, n, {SAME}), ['double']))",
    f"import functools, test_app; functools.reduce(lambda a, n: setattr(test_app, n, {SAME}), ['double'], 0)",
    f"import operator; operator.methodcaller('update', double={SAME})(globals())",
    f"import test_app; sorted(['double'], key=lambda n: setattr(test_app, n, {SAME}))",
]


@pytest.mark.parametrize("line", REPLACES_IT)
@pytest.mark.parametrize("place", [
    lambda line: MOVED.replace("    assert", f"    {line}\n    assert"),
    lambda line: MOVED.replace("    assert", "    Prepare()\n    assert")
    + f"\n\nclass Prepare:\n    def __init__(self):\n        {line}\n",
    lambda line: TABLE.replace("    assert", "    assert prepare() is None\n    assert") + f"\n\ndef prepare():\n    {line}\n",
    lambda line: TABLE + f"\n\ndef prepare():\n    {line}\n\n\nVALUES = [prepare()]\n",
], ids=["test", "class", "assert", "import"])
def test_a_renamed_test_cannot_replace_the_product_by_any_route(change, place, line):
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "test_app.py": MODULE},
                     {"test_app.py": place(line).replace("import double\n", "import double\n\n\ndef prepare_marker(): pass\n")})
    assert verdict.replay["status"] == "preserved"
    assert "removed-test-fn" in blocks(verdict)
SUM = CART.replace("test_total", "test_sum")


@pytest.mark.parametrize("after", [
    SUM.replace("cart", "basket"),
    SUM.replace("Cart, tax", "Cart, tax, rate") + "    assert rate() == 2\n",
    SUM.replace("== 7\n", "== 7\n    cart.add('cap', 1)\n    assert cart.total() == 8\n"),
    SUM + "\n\ndef test_save(tmp_path):\n    Cart().save(tmp_path / 'a')\n    assert (tmp_path / 'a').read_text() == '0'\n",
    CART.replace("def test_total():\n    cart = Cart()", "@pytest.fixture\ndef cart():\n    cart = Cart()").replace(
        "    assert cart", "    return cart\n\n\ndef test_sum(cart):\n    assert cart"),
    CART.replace("def test_tax():\n    assert tax(4) == 8", (
        "@pytest.mark.parametrize('value,want', [(4, 8), (0, 0)])\ndef test_taxes(value, want):\n    assert tax(value) == want")),
    CART.replace("def test_tax():", "def test_no_tax():\n    assert tax(0) == 0\n\n\ndef test_tax_of_four():"),
])
def test_ordinary_refactors_with_a_rename(change, after):
    verdict = change({"shop.py": SHOP, "test_shop.py": CART}, {"test_shop.py": after})
    assert verdict.passed, verdict.reasons


SPLIT = CART.replace("test_total():\n    cart = Cart()\n    cart.add('pen', 3)\n    cart.add('ink', 4)\n    assert cart.total() == 7", (
    "test_each(price, total):\n    cart = Cart()\n    cart.add('pen', price)\n    assert cart.total() == total")).replace(
    "def test_each", "@pytest.mark.parametrize('price,total', [(7, 7), (4, 4)])\ndef test_each")
BOTH = SPLIT.replace("'price,total', [(7, 7), (4, 4)]", "'first,second,total', [(3, 4, 7), (1, 1, 2)]").replace(
    "price, total", "first, second, total").replace("cart.add('pen', price)", "cart.add('pen', first)\n    cart.add('ink', second)")


@pytest.mark.parametrize("before,after,kept", [
    (CART, SPLIT, False),
    (CART, SPLIT.replace("test_each", "test_total"), False),
    (CART, BOTH, True),
    (CART, BOTH.replace("test_each", "test_total"), True),
    (CART.replace(STEPS, "    for price in (3, 4):\n        cart.add('pen', price)\n"), SPLIT, False),
    (CART.replace(STEPS, "    fill(cart)\n") + "\n\ndef fill(cart):\n" + STEPS, SPLIT, False),
    (CART.replace(STEPS, "    first = cart.add('pen', 3)\n    second = cart.add('ink', 4)\n"), SPLIT, False),
    (CART.replace(STEPS, "    assert cart.add('pen', 3) is None\n    assert cart.add('ink', 4) is None\n"), SPLIT, False),
    (CART.replace("    assert tax(4) == 8", "    low = tax(4)\n    assert low == 8\n    high = tax(5)\n    assert high == 10"),
     CART.replace("def test_tax():\n    assert tax(4) == 8", (
         "@pytest.mark.parametrize('value,want', [(4, 8), (5, 10)])\ndef test_taxes(value, want):\n"
         "    result = tax(value)\n    assert result == want")), True),
])
def test_a_table_keeps_what_led_to_each_check(change, before, after, kept):
    verdict = change({"shop.py": SHOP, "test_shop.py": before}, {"test_shop.py": after})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons


CHOSEN = "import pytest\nimport app\n\n\n@pytest.fixture\ndef real():\n    return app.double\n\n\n"
BY_PARAM = CHOSEN + (
    "@pytest.fixture\ndef backend(request):\n    return request.getfixturevalue(request.param)\n\n\n"
    "@pytest.mark.parametrize('backend', ['real'], indirect=True)\ndef test_double(backend):\n    assert backend(4) == 8\n")
BY_LITERAL = BY_PARAM.replace("request.param", "'real'").replace("@pytest.mark.parametrize('backend', ['real'], indirect=True)\n", "")


@pytest.mark.parametrize("after,kept", [("app.double", True), ("lambda value: 8", False)])
@pytest.mark.parametrize("source", [
    BY_PARAM, BY_LITERAL, BY_LITERAL.replace("return request.getfixturevalue('real')", "name = 'real'\n    return request.getfixturevalue(name)"),
    BY_LITERAL.replace("return request.getfixturevalue('real')", "return pick(request)")
    + "\n\ndef pick(request):\n    return request.getfixturevalue('real')\n",
])
def test_fixtures_that_a_fixture_asks_for_by_name_stay_the_same(change, source, after, kept):
    renamed = source.replace("test_double", "test_two").replace("return app.double", f"return {after}")
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "test_app.py": source}, {"test_app.py": renamed})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons
ROWS = LISTED("    prices.append(price)\n").replace("def test_total()", (
    "@pytest.mark.parametrize('price,want', [(7, 7), (4, 4)])\ndef test_each(price, want)")).replace("== 7", "== want")
STORED = LISTED("").replace("prices = []", "cart = Cart()\n    cart.items = [3, 4]").replace("total(prices)", "cart.total()")


@pytest.mark.parametrize("before,after,kept", [
    (LISTED(TWICE), ROWS, False),
    (LISTED(TWICE), KEPT.replace("test_total", "test_each"), True),
    (LISTED("    prices += [3]\n    prices += [4]\n"), ROWS, False),
    (LISTED("    prices[:] = [3]\n    prices[1:] = [4]\n"), ROWS, False),
    (LISTED("    more = prices\n    more.append(3)\n    more.append(4)\n"), ROWS, False),
    (LISTED("    prices = [3]\n    if prices:\n        prices.append(4)\n"), ROWS, False),
    (STORED, ROWS.replace("prices = []\n    prices.append(price)", "cart = Cart()\n    cart.items = [price]").replace(
        "total(prices)", "cart.total()"), False),
    (KEPT, KEPT.replace("prices.append(first)\n    prices.append(second)", "prices.append(first + second)"), False),
    (KEPT, KEPT.replace("(1, 1, 2)", "(1, 1, 2), (0, 0, 0)"), True),
    (KEPT, KEPT.replace("prices", "amounts"), True),
])
def test_a_table_keeps_every_step_on_plain_values(change, before, after, kept):
    verdict = change({"shop.py": PRICES, "test_shop.py": before}, {"test_shop.py": after})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons


@pytest.mark.parametrize("ask", ["request.getfixturevalue('backend')", "ask(request)", "request.getfixturevalue('back' + 'end')"])
@pytest.mark.parametrize("place", ["test_app.py", "conftest.py"])
@pytest.mark.parametrize("after,kept", [(SETS, True), (FAKES, False)])
def test_an_automatic_fixture_that_asks_for_another_by_name(change, ask, place, after, kept):
    fixtures = ENV_BACKEND + (f"\n\ndef ask(request):\n    request.getfixturevalue('backend')\n"
                              f"\n\n@pytest.fixture(autouse=True)\ndef always(request):\n    {ask}\n")
    before = {"test_app.py": MODULE + fixtures} if place == "test_app.py" else {"test_app.py": MODULE, place: CONFTEST + fixtures}
    renamed = {path: text.replace("test_double", "test_two").replace(SETS, after) for path, text in before.items()}
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", **before}, renamed)
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons
ASKS_ROWS = ("import pytest\nfrom shop import Cache, get\n\n\n@pytest.mark.parametrize('key,want', [('a', 1), ('b', 2)])\n"
             "def test_get(key, want):\n    cache = Cache()\n    assert cache.get(key) == want\n")
ALONE = [s.replace("    cache = Cache()\n", "").replace("cache.get", "get") for s in (ASKS, ASKS_ROWS)]


@pytest.mark.parametrize("rename", ["test_get", "test_each"])
@pytest.mark.parametrize("before,after,kept", [
    (ASKS, ASKS_ROWS, False),
    (ASKS.replace("    assert cache.get('a') == 1\n    assert cache.get('b') == 2", (
        "    one = cache.get('a')\n    two = cache.get('b')\n    assert one == 1\n    assert two == 2")), ASKS_ROWS, False),
    (ASKS.replace("    assert cache.get('b')", "    same = cache\n    assert same.get('b')"), ASKS_ROWS, False),
    (ASKS.replace("    assert cache.get('a') == 1\n    assert cache.get('b') == 2", (
        "    for key, want in [('a', 1), ('b', 2)]:\n        assert cache.get(key) == want")), ASKS_ROWS, False),
    (*ALONE, True),
])
def test_a_table_does_not_separate_calls_on_one_object(change, before, after, kept, rename):
    verdict = change({"shop.py": CACHE, "test_shop.py": before}, {"test_shop.py": after.replace("test_get", rename)})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons


@pytest.mark.parametrize("after,kept", [(SETS, True), (FAKES, False)])
@pytest.mark.parametrize("source", [
    AUTO_IN_CLASS, AUTO_IN_CLASS.replace("('backend')", "(argname='backend')"),
    AUTO_IN_CLASS.replace("request.getfixturevalue('backend')", "ask = request.getfixturevalue\n        ask('backend')"),
    AUTO_IN_CLASS.replace("request.getfixturevalue('backend')", "getattr(request, 'getfixturevalue')('backend')"),
    AUTO_IN_CLASS.replace("request.getfixturevalue('backend')", "request.getfixturevalue(**{'argname': 'backend'})"),
    BY_CALL.replace("('backend')", "(argname='backend')"),
])
def test_fixture_requests_are_found_however_they_are_written(change, source, after, kept):
    renamed = source.replace("test_double", "test_two").replace(SETS, after)
    verdict = change({"app.py": "def double(value):\n    return value * 2\n", "test_app.py": source}, {"test_app.py": renamed})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons


BOTH_KEYS = "    assert cache.get('a') == 1\n    assert cache.get('b') == 2\n"
ONE_KEY = ASKS.replace("    assert cache.get('b') == 2\n", "")
ONE_ROW = ASKS_ROWS.replace(", ('b', 2)", "")
BY_RESULT = "    actual = cache.get({})\n    assert actual == {}".format


@pytest.mark.parametrize("rename", ["test_get", "test_each"])
@pytest.mark.parametrize("before,after,kept", [
    (ASKS.replace(BOTH_KEYS, "    assert cache.get('a') == 1 and cache.get('b') == 2\n"), ASKS_ROWS, False),
    (ASKS.replace(BOTH_KEYS, "    assert (cache.get('a'), cache.get('b')) == (1, 2)\n"), ASKS_ROWS, False),
    (ASKS.replace(BOTH_KEYS, "    one, two = cache.get('a'), cache.get('b')\n    assert (one, two) == (1, 2)\n"), ASKS_ROWS, False),
    (ASKS.replace(BOTH_KEYS, "    one = cache.get('a')\n    two = cache.get('b')\n    assert (one, two) == (1, 2)\n"), ASKS_ROWS, False),
    (ONE_KEY, ONE_ROW, True),
    (ONE_KEY.replace("    assert cache.get('a') == 1", BY_RESULT("'a'", 1)), ONE_ROW, True),
    (ONE_KEY, ONE_ROW.replace("    assert cache.get(key) == want", BY_RESULT("key", "want")), True),
    (ONE_KEY.replace("    assert cache.get('a') == 1", BY_RESULT("'a'", 1)),
     ONE_ROW.replace("    assert cache.get(key) == want", BY_RESULT("key", "want")), True),
    (ONE_KEY.replace("    assert cache.get('a') == 1", "    found = cache.get('a')\n    more = found + 1\n    assert more == 2"),
     ONE_ROW.replace("get(key) == want", "get(key) + 1 == want").replace("('a', 1)", "('a', 2)"), True),
])
def test_a_check_and_the_call_behind_its_value_belong_together(change, before, after, kept, rename):
    verdict = change({"shop.py": CACHE, "test_shop.py": before}, {"test_shop.py": after.replace("test_get", rename)})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons


FIRST, SECOND = "    assert cache.get('a') == 1\n", "    assert cache.get('b') == 2\n"
ALLOW = "    assert quota.allow() is True\n"
QUOTA = "class Quota:\n    def allow(self): return True\n"
ASKS_QUOTA = "from shop import Quota\n\n\ndef test_{}():\n    quota = Quota()\n{}".format
THRICE = ASKS_QUOTA("quota", ALLOW * 3)


@pytest.mark.parametrize("shop,before,after,kept", [
    (CACHE, ASKS, ASKS.replace(FIRST, "") + "\n\ndef test_a():\n    cache = Cache()\n" + FIRST, False),
    (CACHE, ASKS, ASKS.replace(SECOND, "") + "\n\ndef test_b():\n    cache = Cache()\n" + SECOND, False),
    (CACHE, ASKS, ASKS + "\n\ndef test_a():\n    cache = Cache()\n" + FIRST, True),
    (QUOTA, THRICE, ASKS_QUOTA("one", ALLOW) + "\n\n" + ASKS_QUOTA("two", ALLOW * 2), False),
    (QUOTA, THRICE, ASKS_QUOTA("quota", ALLOW) + "\n\n" + ASKS_QUOTA("two", ALLOW * 2), False),
    (QUOTA, THRICE, ASKS_QUOTA("quota", ALLOW * 2) + "\n\n" + ASKS_QUOTA("two", ALLOW), False),
    (QUOTA, THRICE, ASKS_QUOTA("thrice", ALLOW * 3), True),
    (QUOTA, THRICE, ASKS_QUOTA("more", ALLOW * 4), True),
    (SHOP, CART, CART.replace("def test_tax", "def test_tax_of_nothing():\n    assert tax(0) == 0\n\n\ndef test_tax"), True),
])
def test_a_split_keeps_the_order_and_number_of_repeated_calls(change, shop, before, after, kept):
    verdict = change({"shop.py": shop, "test_shop.py": before}, {"test_shop.py": after})
    assert verdict.passed is kept, verdict.reasons
PUT_VAR, DELETE_VAR = "    put = store.put('a', 1)\n    assert put\n", "    deleted = store.delete('a')\n    assert deleted\n"


@pytest.mark.parametrize("before,after,kept", [
    *[(_stores(("crud", put + delete + GONE)), _stores((one, put + delete), (two, GONE)), False)
      for put, delete in ((PUT, DELETE), (PUT_VAR, DELETE_VAR)) for one, two in (("crud", "gone"), ("gone", "crud"), ("one", "two"))],
    (_stores(("crud", PUT + DELETE + GONE)), _stores(("one", PUT + DELETE), ("two", PUT + DELETE + GONE)), True),
    (_stores(("crud", PUT + DELETE + GONE)), _stores(("all", PUT + DELETE + GONE)), True),
    (_stores(("ask", "    store.put('a', 1)\n    assert store.get('a') == 1\n    assert store.count() == 1\n")),
     _stores(("get", "    store.put('a', 1)\n    assert store.get('a') == 1\n"),
             ("count", "    store.put('a', 1)\n    assert store.count() == 1\n")), True),
])
def test_a_split_keeps_calls_that_can_change_the_object(change, before, after, kept):
    verdict = change({"shop.py": STORE, "test_shop.py": before}, {"test_shop.py": after})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons
BY_NAME_OF = {"module": "import pytest\nfrom shop import Store\n\nstore = Store()\n", "import": "import pytest\nfrom shop import store\n",
              "qualified": "import pytest\nimport shop\n", "alias": "import pytest\nimport shop as s\n"}
SPELLED = {"qualified": "shop.store", "alias": "s.store", "capitals": "STORE", "capitals qualified": "shop.STORE"}
BY_NAME_OF |= {"capitals": "import pytest\nfrom shop import STORE\n", "capitals alias": "import pytest\nfrom shop import STORE as store\n",
               "capitals qualified": "import pytest\nimport shop\n"}


@pytest.mark.parametrize("where", list(BY_NAME_OF))
@pytest.mark.parametrize("before,after,kept", [
    *[([("crud", put + delete + GONE)], [(one, put + delete), (two, GONE)], False)
      for put, delete in ((PUT, DELETE), (PUT_VAR, DELETE_VAR)) for one, two in (("crud", "gone"), ("gone", "crud"), ("one", "two"))],
    ([("crud", PUT + DELETE + GONE)], [("one", PUT + DELETE), ("two", PUT + DELETE + GONE)], True),
    ([("ask", "    store.put('a', 1)\n    assert store.get('a') == 1\n    assert store.get('b') is None\n")],
     [("one", "    store.put('a', 1)\n    assert store.get('a') == 1\n"),
      ("two", "    store.put('a', 1)\n    assert store.get('b') is None\n")], True),
])
def test_a_split_keeps_changes_to_an_object_that_tests_share(change, where, before, after, kept):
    def build(tests):
        body = RESET + "\n\n".join(IN_STORE(*test).replace("    store = Store()\n", "") for test in tests)
        return BY_NAME_OF[where] + body.replace("store.", SPELLED.get(where, "store") + ".")
    verdict = change({"shop.py": SHARED, "test_shop.py": build(before)}, {"test_shop.py": build(after)})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons


CACHES = ("class Cache:\n    def __init__(self): self.keys = set()\n\n    def add(self, key):\n        self.keys.add(key)\n        return True\n"
          "\n    def invalidate(self, key):\n        self.keys.discard(key)\n        return True\n"
          "\n    def has(self, key): return key in self.keys\n\n\ncache = Cache()\n"
          "\n\ndef create_user(name): return {'name': name}\n\n\ndef double(value): return value * 2\n")
FILLS = "    assert cache.add('a')\n    assert cache.invalidate('a')\n"
EMPTY = "    assert not cache.has('a')\n"
CLEARS = "import pytest\n\n\n@pytest.fixture(autouse=True)\ndef empty():\n    cache.keys.clear()\n\n\n"


@pytest.mark.parametrize("path,head", [
    ("app.py", "from app import cache\n"), ("src/app/__init__.py", "from app import cache\n"),
    ("src/app/stores.py", "from app.stores import cache\n"),
    ("src/app/stores.py", "from app import stores\ncache = stores.cache\n"),
])
@pytest.mark.parametrize("two,kept", [("def test_gone():\n" + EMPTY, False), ("def test_gone():\n" + FILLS + EMPTY, True)])
def test_methods_of_an_imported_object_can_change_it(change, path, head, two, kept):
    files = {path: CACHES, "pytest.ini": "[pytest]\npythonpath = . src\n"} | (
        {"src/app/__init__.py": ""} if path.endswith("stores.py") else {})
    before = head + CLEARS + "def test_cache():\n" + FILLS + EMPTY
    verdict = change({**files, "test_app.py": before}, {"test_app.py": head + CLEARS + "def test_cache():\n" + FILLS + "\n\n" + two})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is kept, verdict.reasons


@pytest.mark.parametrize("path,head,call", [
    ("app.py", "from app import create_user, double\n", ""), ("app.py", "import app\n", "app."), ("app.py", "import app as a\n", "a."),
    ("src/app/tools.py", "from app import tools\n", "tools."), ("src/app/tools.py", "import app.tools\n", "app.tools."),
    ("src/app/tools.py", "import app.tools as t\n", "t."), ("src/app/tools.py", "from app.tools import create_user, double\n", ""),
    ("app.py", "import app\nmake, twice = app.create_user, app.double\ncreate_user = app.create_user\ndouble = app.double\n", ""),
])
@pytest.mark.parametrize("name", ["test_users", "test_ada"])
def test_functions_of_a_module_do_not_depend_on_each_other(change, path, head, call, name):
    files = {path: CACHES, "pytest.ini": "[pytest]\npythonpath = . src\n"} | (
        {"src/app/__init__.py": ""} if path.startswith("src") else {})
    ada, ben, two = (f"    assert {call}{check}\n" for check in (
        "create_user('Ada')['name'] == 'Ada'", "create_user('Ben')['name'] == 'Ben'", "double(4) == 8"))
    after = f"def {name}():\n{ada}\n\ndef test_ben():\n{ben}\n\ndef test_double():\n{two}"
    verdict = change({**files, "test_app.py": head + "\n\ndef test_users():\n" + ada + ben + two},
                     {"test_app.py": head + "\n\n" + after})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed, verdict.reasons


@pytest.mark.parametrize("head,call", [("from app import *\n", "{}"), ("import app\n", "app.{}")])
@pytest.mark.parametrize("name", ["test_all", "test_one"])
@pytest.mark.parametrize("one,two", [
    ("normalize_role(None) == @DEFAULT_ROLE", "normalize_role('') == @DEFAULT_ROLE"),
    ("parse_role(None) is @Role.GUEST", "parse_role('') is @Role.GUEST"),
])
def test_constants_do_not_tie_checks_together(change, head, call, name, one, two):
    if "*" in head:
        head = "from app import DEFAULT_RATE, DEFAULT_ROLE, LABELS, Role, label, mapped, normalize_role, parse_role, shown, tax\n"
    one, two = (f"    assert {call.format(check.replace('@', call.format('')))}\n" for check in (one, two))
    verdict = change({"app.py": ROLES, "test_app.py": head + "\n\ndef test_all():\n" + one + two},
                     {"test_app.py": head + f"\n\ndef {name}():\n{one}\n\ndef test_two():\n{two}"})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed, verdict.reasons


@pytest.mark.parametrize("head,name", [
    ("from app import CACHE\n", "CACHE"), ("from app import cache\n", "cache"), ("import app\n", "app.CACHE"),
    ("from app import Registry\n", "Registry.cache"), ("from app import Registry\n", "Registry.CACHE"),
    ("import app\n", "app.Registry.cache"), ("from app import Cache\nCACHE = Cache()\n", "CACHE"),
])
@pytest.mark.parametrize("check", ["'a' not in @", "not @", "len(@) == 0", "@['a'] is None", "@.keys == {}", "@.get('a') is None",
                                   "@ == {}", "{} == @", "@ == Cache()", "@ == dict()",
                                   "@ == expected", "expected == @", "@ == expected = Cache()", "@ == expected = dict()", "@ == expected = other"])
@pytest.mark.parametrize("full", [False, True])
def test_a_check_that_observes_a_shared_object_keeps_its_changes(change, head, name, check, full):
    head = "import pytest\n" + head + f"\n\n@pytest.fixture(autouse=True)\ndef empty():\n    {name}.keys.clear()\n\n\n"
    steps = f"    assert {name}.put('a', 1)\n    assert {name}.delete('a')\n"
    check, _, value = check.partition(" = ")
    gone = "    other = Cache()\n" * (value == "other") + f"    expected = {value or '{}'}\n" * ("expected" in check) + f"    assert {check.replace('@', name)}\n"
    head = head.replace("import pytest\n", "import pytest\nfrom app import Cache\n") if "Cache()" in gone and "import Cache\n" not in head else head
    after = head + "def test_crud():\n" + steps + "\n\ndef test_gone():\n" + (steps if full else "") + gone
    verdict = change({"app.py": CACHING, "test_app.py": head + "def test_crud():\n" + steps + gone}, {"test_app.py": after})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is full, verdict.reasons


@pytest.mark.parametrize("name", ["test_all", "test_one"])
@pytest.mark.parametrize("backwards", [False, True])
@pytest.mark.parametrize("one,two", [
    ("app.parse_role(app.Role.GUEST.value) is app.Role.GUEST", "app.parse_role('') is app.Role.GUEST"),
    ("app.tax(4, app.config.rate) == 8", "app.normalize_role('') == 'guest'"),
])
def test_reading_a_value_for_a_call_ties_nothing_together(change, name, backwards, one, two):
    one, two = (f"    assert {check}\n" for check in ((two, one) if backwards else (one, two)))
    verdict = change({"app.py": SETTINGS_APP, "test_app.py": "import app\n\n\ndef test_all():\n" + one + two},
                     {"test_app.py": f"import app\n\n\ndef {name}():\n{one}\n\ndef test_two():\n{two}"})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed, verdict.reasons


@pytest.mark.parametrize("name", ["test_all", "test_one"])
@pytest.mark.parametrize("one,two", [
    ("app.tax(4, app.DEFAULT_RATE) == 8", "app.tax(5, app.DEFAULT_RATE) == 10"),
    ("app.tax(4, app.config.rate) == 8", "app.tax(5, app.config.rate) == 10"),
    ("app.label(app.Role.GUEST) == 'guest'", "app.shown(app.Role.GUEST) == 'Guest'"),
    ("app.mapped('a', app.LABELS) == 'A'", "app.mapped('a', labels=app.LABELS) != 'B'"),
])
def test_checks_that_pass_the_same_object_stay_together(change, name, one, two):
    """These calls change nothing, but delete_user(db.conn, 1) and count_users(db.conn) look the same. Uncertainty blocks."""
    one, two = f"    assert {one}\n", f"    assert {two}\n"
    before = {"app.py": SETTINGS_APP, "test_app.py": "import app\n\n\ndef test_all():\n" + one + two}
    assert not change(before, {"test_app.py": f"import app\n\n\ndef {name}():\n{one}\n\ndef test_two():\n{two}"}).passed
    verdict = change(before, {"test_app.py": f"import app\n\n\ndef {name}():\n{one}\n\ndef test_two():\n{one}{two}"})
    assert verdict.passed, verdict.reasons


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("name", ["test_all", "test_one"])
@pytest.mark.parametrize("add,delete,gone", [
    *[(f"app.add_user({db}, 1)", f"app.delete_user({db}, 1)", gone) for db, gone in (
        ("app.db.conn", "app.db.conn.execute() == []"), ("app.db.conn", "app.count_users(app.db.conn) == 0"),
        ("app.db.conn", "not app.db"), ("app.db.conn", "app.db.size == 0"), ("app.db", "app.db.conn.rows == []"),
        ("app.DB", "app.count_users(app.DB) == 0"), ("app.DB", "len(app.DB) == 0"), ("app.DB", "app.DB.size == 0"),
        ("app.Registry.db", "app.count_users(app.Registry.db) == 0"), ("app.Registry.DB", "app.Registry.DB.conn.execute() == []"),
        ("app.Registry.DB", "app.count_users(app.Registry.DB) == 0"))],
    ("app.User.create(1)", "app.User.delete(1)", "app.User.count() == 0"),
])
def test_a_split_keeps_calls_that_get_the_object(change, add, delete, gone, name, full):
    head = "import pytest\nimport app\n\n\n@pytest.fixture(autouse=True)\ndef clean():\n    app.db.conn.rows.clear()\n\n\n"
    steps, gone = f"    assert {add}\n    assert {delete}\n", f"    assert {gone}\n"
    verdict = change({"app.py": USERS, "test_app.py": head + "def test_all():\n" + steps + gone},
                     {"test_app.py": head + f"def {name}():\n{steps}\n\ndef test_gone():\n" + (steps if full else "") + gone})
    assert verdict.replay["status"] == "preserved"
    assert verdict.passed is full, verdict.reasons
