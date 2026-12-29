"""Frozen-base coverage preserves policy and rejects incompatible dependency reuse."""
from __future__ import annotations

import json
import subprocess

import pytest

from proofofwork import engine
from proofofwork.core import gitdiff, pytest_config, runner
from proofofwork.core.detector.coverage_delta import baseline_exists, read_baseline_metadata
from proofofwork.core.suites import check_coverage_policy
from proofofwork.interfaces.cli import main
from proofofwork.log.envelope import build_envelope
from proofofwork.types import TestResult
from tests.test_production_policies import git, payload, put, repo, result, rules


@pytest.mark.parametrize('change', ['.github/workflows/self-check.yml', 'README.md'])
@pytest.mark.parametrize('staged', [False, True])
def test_actual_non_source_diff_runs_trusted_baseline_suite(tmp_path, capsys, change, staged):
    base = repo(tmp_path, payload(100))
    (tmp_path / 'app.py').write_text('value = 1\n')
    git(tmp_path, 'add', 'app.py')
    put(tmp_path / change, '# workflow or documentation change\n')
    git(tmp_path, 'add', change)
    baseline = (tmp_path / '.proofofwork/baseline.json').read_bytes()
    code = main(['check', '--root', str(tmp_path), '--base', base, '--json',
                 '--staged' if staged else '--measure-base-coverage'])
    verdict = json.loads(capsys.readouterr().out)
    assert code == 0, verdict['reasons']
    assert verdict['passed']
    assert verdict['tests']['ran'] and verdict['tests']['passed']
    assert verdict['tests']['framework'] == 'pytest'
    assert verdict['coverage_status'] == 'verified'
    assert verdict['coverage_baseline'] == 100
    assert verdict['coverage_baseline_source'] == base
    assert (tmp_path / '.proofofwork/baseline.json').read_bytes() == baseline


@pytest.mark.parametrize('baseline_languages,changed,expected', [
    (['python'], 'README.md', {'python'}),
    (['js'], 'README.md', {'js', 'python'}),  # The reviewed tree also contains test_app.py.
    (['js', 'python'], 'README.md', {'js', 'python'}),
    (['python'], 'app.ts', {'python', 'ts'}),
    (['js'], 'app.py', {'python', 'js'}),
])
def test_trusted_families_augment_not_replace_diff_selection(
        monkeypatch, tmp_path, baseline_languages, changed, expected):
    base = repo(tmp_path, payload(100, baseline_languages))
    (tmp_path / 'app.py').write_text('value = 1\n')
    git(tmp_path, 'add', 'app.py')
    put(tmp_path / changed, 'value = 2\n')
    git(tmp_path, 'add', changed)
    # A candidate's different baseline must not select or remove required suites.
    put(tmp_path / '.proofofwork/baseline.json', payload(0, ['js']))
    calls = []

    def run(sandbox, root, languages, **kwargs):
        calls.append(languages.copy())
        if 'python' in languages and languages.intersection({'js', 'ts'}):
            return TestResult(ran=True, passed=True, coverage=100, js_coverage=100,
                              framework='pytest+jest')
        return TestResult(ran=True, passed=True, coverage=100,
                          framework='pytest' if 'python' in languages else 'jest')

    monkeypatch.setattr(runner, 'run_tests', run)
    verdict = engine.check(str(tmp_path), base_ref=base, measure_base_coverage=True)
    assert calls == [expected]
    assert verdict.coverage_baseline == 100
    comparable = changed == 'README.md' and 'python' in baseline_languages
    assert verdict.passed is comparable, verdict.reasons
    if not comparable:
        assert 'coverage-incomparable' in rules(verdict)


@pytest.mark.parametrize('candidate', [result(coverage=80), result(coverage=None),
                                     TestResult(), TestResult(ran=True, passed=False,
                                                             framework='pytest', coverage=100)])
def test_non_source_diff_cannot_bypass_coverage_or_execution(monkeypatch, tmp_path, candidate):
    base = repo(tmp_path, payload(100))
    (tmp_path / 'app.py').write_text('value = 1\n')
    git(tmp_path, 'add', 'app.py')
    put(tmp_path / 'README.md', '# docs only\n')
    git(tmp_path, 'add', 'README.md')
    monkeypatch.setattr(engine, '_measure_base', lambda *a: pytest.fail('stored floor is immutable'))
    monkeypatch.setattr(runner, 'run_tests', lambda *a, **k: candidate)
    verdict = engine.check(str(tmp_path), base_ref=base, measure_base_coverage=True)
    assert not verdict.passed
    assert verdict.coverage_status == 'not-verified'
    assert verdict.coverage_baseline == 100
    assert verdict.integrity_policy == 'strict'
    if candidate.coverage == 80:
        assert 'coverage-drop' in rules(verdict)
    elif candidate.coverage is None and candidate.framework == 'pytest':
        assert 'coverage-unavailable' in rules(verdict)


@pytest.mark.parametrize('baseline', [
    {'coverage': 100},
    {'coverage': 100, 'metric': 'branch-v1', 'languages': ['python']},
    payload(100, ['unknown']),
    payload(100, ['python', 'js']),
    'malformed',
])
def test_non_source_diff_cannot_migrate_invalid_baseline(monkeypatch, tmp_path, baseline):
    base = repo(tmp_path, baseline)
    (tmp_path / 'app.py').write_text('value = 1\n')
    git(tmp_path, 'add', 'app.py')
    put(tmp_path / 'README.md', '# docs only\n')
    git(tmp_path, 'add', 'README.md')
    before = (tmp_path / '.proofofwork/baseline.json').read_bytes()
    monkeypatch.setattr(engine, '_measure_base', lambda *a: pytest.fail('must not replace floor'))
    verdict = engine.check(str(tmp_path), base_ref=base, measure_base_coverage=True)
    assert not verdict.passed
    assert rules(verdict).intersection({'coverage-incomparable', 'coverage-baseline-invalid'})
    assert (tmp_path / '.proofofwork/baseline.json').read_bytes() == before


def test_actual_frozen_base_positive_negative_and_cleanup(tmp_path):
    base = repo(tmp_path)
    before = git(tmp_path, 'worktree', 'list', '--porcelain')
    positive = engine.check(str(tmp_path), base_ref=base, measure_base_coverage=True)
    assert positive.passed, positive.reasons
    assert positive.coverage_baseline == 100
    assert positive.coverage_status == 'verified'
    assert positive.coverage_baseline_source == 'measured:' + base
    assert build_envelope('fixture', positive)['predicate']['coverage_baseline_source'] == 'measured:' + base
    assert build_envelope('fixture', positive)['predicate']['python_environments'] == {
        'base': positive.python_environments['base'], 'candidate': positive.python_environments['base']}
    assert not (tmp_path / '.proofofwork/baseline.json').exists()
    (tmp_path / 'app.py').write_text('value = 2\n\ndef uncovered():\n' +
                                     ''.join(f'    v{i} = {i}\n' for i in range(40)))
    negative = engine.check(str(tmp_path), base_ref=base, measure_base_coverage=True)
    assert negative.tests.passed and not negative.passed
    assert 'coverage-drop' in rules(negative)
    assert git(tmp_path, 'worktree', 'list', '--porcelain') == before


@pytest.mark.parametrize('baseline', [payload(90), {'coverage': 90}, 'invalid'])
def test_existing_baseline_never_replaced_by_measurement(monkeypatch, tmp_path, baseline):
    base = repo(tmp_path, baseline)
    monkeypatch.setattr(engine, '_measure_base', lambda *a: pytest.fail('must not replace baseline'))
    monkeypatch.setattr(runner, 'run_tests', lambda *a, **k: result())
    verdict = engine.check(str(tmp_path), base_ref=base, measure_base_coverage=True)
    assert verdict.passed is (baseline == payload(90))
    assert verdict.coverage_baseline_source == base


@pytest.mark.parametrize('kwargs', [{'staged': True}, {'update_baseline': True},
                                   {'run_tests': False}, {'coverage_policy': 'test-only'}])
def test_invalid_base_measurement_modes_suppress_execution(monkeypatch, tmp_path, kwargs):
    base = repo(tmp_path)
    monkeypatch.setattr(engine, '_measure_base', lambda *a: pytest.fail('base must not run'))
    monkeypatch.setattr(runner, 'run_tests', lambda *a, **k: pytest.fail('candidate must not run'))
    verdict = engine.check(str(tmp_path), base_ref=base, measure_base_coverage=True, **kwargs)
    assert not verdict.passed and 'coverage-policy-invalid' in rules(verdict)


@pytest.mark.parametrize('base_result', [TestResult(), result(coverage=None), result(coverage=float('nan')),
                                       TestResult(ran=True, passed=False, coverage=100, framework='pytest')])
def test_failed_or_missing_base_measurement_cannot_fall_back(monkeypatch, tmp_path, base_result):
    base = repo(tmp_path)
    monkeypatch.setattr(engine, '_measure_base', lambda *a: base_result)
    monkeypatch.setattr(runner, 'run_tests', lambda *a, **k: pytest.fail('candidate must not run'))
    verdict = engine.check(str(tmp_path), base_ref=base, measure_base_coverage=True)
    assert not verdict.passed and 'coverage-base-unavailable' in rules(verdict)


@pytest.mark.parametrize('name,languages', [('package-lock.json', {'js'}), ('package.json', {'js'}),
                                         ('uv.lock', {'python'}), ('requirements-dev.txt', {'python'}),
                                         ('nested/package.json', {'js'})])
def test_changed_dependency_inputs_reject_before_base_execution(monkeypatch, tmp_path, name, languages):
    base = repo(tmp_path)
    path = tmp_path / name
    path.parent.mkdir(exist_ok=True)
    path.write_text('{}')
    monkeypatch.setattr(runner, 'run_tests', lambda *a, **k: pytest.fail('incompatible base must not run'))
    before = git(tmp_path, 'worktree', 'list', '--porcelain')
    with pytest.raises(ValueError, match='dependency inputs differ'):
        engine._measure_base(str(tmp_path), base, languages)
    assert git(tmp_path, 'worktree', 'list', '--porcelain') == before


def test_measurement_is_frozen_before_candidate_detectors(monkeypatch, tmp_path):
    from proofofwork.core import detector
    base = repo(tmp_path)
    calls = []
    monkeypatch.setattr(engine, '_measure_base', lambda *a: calls.append('base') or result())
    monkeypatch.setattr(detector, 'ALL_CHECKS', [lambda *a: calls.append('detector') or []])
    monkeypatch.setattr(runner, 'run_tests', lambda *a, **k: calls.append('candidate') or result())
    verdict = engine.check(str(tmp_path), base_ref=base, measure_base_coverage=True)
    assert verdict.passed and calls == ['base', 'detector', 'candidate']


def test_dependency_reuse_rejects_unlocked_js_and_workspaces(tmp_path):
    candidate, frozen = tmp_path / 'candidate', tmp_path / 'base'
    for directory in (candidate, frozen):
        directory.mkdir()
        put(directory / 'package.json', {'devDependencies': {'jest': '30.5.2'}})
    with pytest.raises(ValueError, match='matching dependency lockfile'):
        engine._check_base_dependencies(str(candidate), str(frozen), {'js'})
    for directory in (candidate, frozen):
        put(directory / 'package-lock.json', {})
        put(directory / 'package.json', {'workspaces': ['packages/*']})
    with pytest.raises(ValueError, match='does not support JS workspaces'):
        engine._check_base_dependencies(str(candidate), str(frozen), {'js'})


def test_actual_failing_frozen_base_cleans_worktree(tmp_path):
    repo(tmp_path)
    (tmp_path / 'test_app.py').write_text('def test_failure():\n    assert False\n')
    git(tmp_path, 'add', '-A')
    git(tmp_path, 'commit', '-qm', 'broken base')
    base = git(tmp_path, 'rev-parse', 'HEAD')
    (tmp_path / 'app.py').write_text('value = 3\n')
    before = git(tmp_path, 'worktree', 'list', '--porcelain')
    verdict = engine.check(str(tmp_path), base_ref=base, measure_base_coverage=True)
    assert not verdict.passed and 'coverage-base-unavailable' in rules(verdict)
    assert git(tmp_path, 'worktree', 'list', '--porcelain') == before


@pytest.mark.parametrize('candidate_py,candidate_js,passed', [(95, 50, True), (80, 50, False), (95, 40, False)])
def test_mixed_fresh_baselines_compare_each_language(monkeypatch, tmp_path, candidate_py, candidate_js, passed):
    base = repo(tmp_path)
    monkeypatch.setattr(engine, '_measure_base', lambda *a: TestResult(
        ran=True, passed=True, coverage=95, js_coverage=50, framework='pytest+vitest'))
    monkeypatch.setattr(runner, 'run_tests', lambda *a, **k: TestResult(
        ran=True, passed=True, coverage=candidate_py, js_coverage=candidate_js, framework='pytest+vitest'))
    verdict = engine.check(str(tmp_path), base_ref=base, measure_base_coverage=True)
    assert verdict.passed is passed, verdict.reasons
    assert verdict.coverage_baseline_measurements == {'python': 95, 'js': 50}
    assert build_envelope('fixture', verdict)['predicate']['coverage_baseline_measurements'] == {
        'python': 95, 'js': 50}
    if not passed:
        assert 'coverage-drop' in rules(verdict)


@pytest.mark.parametrize('directive', ['-r deps/runtime.txt', '--requirement=deps/runtime.txt',
                                       '-cdeps/runtime.txt', '--constraint deps/runtime.txt'])
def test_pip_includes_require_independent_provisioning(tmp_path, directive):
    put(tmp_path / 'requirements.txt', directive + '\n')
    put(tmp_path / 'deps/runtime.txt', 'sample-package==1.0\n')
    with pytest.raises(ValueError, match='independent base provisioning'):
        engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})


@pytest.mark.parametrize('directive', ['-r ../outside.txt', '-r https://example.invalid/deps.txt',
                                       '-r requirements.txt', '-r $DEPENDENCY_FILE'])
def test_unsafe_or_unbounded_requirement_includes_block(tmp_path, directive):
    root = tmp_path / 'project'
    root.mkdir()
    put(root / 'requirements.txt', directive + '\n')
    put(tmp_path / 'outside.txt', 'sample==1.0\n')
    with pytest.raises(ValueError):
        engine._check_base_dependencies(str(root), str(root), {'python'})


@pytest.mark.parametrize('content', ['[project]\ndynamic=["dependencies"]\n',
                                     '[tool.uv.sources]\nfoo={path="local"}\n',
                                     '[project]\ndependencies=["foo @ file:local.whl"]\n'])
def test_dynamic_or_local_python_dependencies_block(tmp_path, content):
    put(tmp_path / 'uv.lock', 'version = 1\n')
    put(tmp_path / 'pyproject.toml', content)
    with pytest.raises(ValueError, match='independent base provisioning'):
        engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})


def test_local_js_dependency_reference_blocks(tmp_path):
    put(tmp_path / 'package.json', {'dependencies': {'foo': 'file:vendor.tgz'}})
    put(tmp_path / 'package-lock.json', {})
    with pytest.raises(ValueError, match='local JS dependencies'):
        engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'js'})


@pytest.mark.parametrize('dependency', ['pkg@./local', 'pkg@/absolute', 'pkg@local', 'localdir'])
@pytest.mark.parametrize('manifest', ['requirements.txt', 'pyproject.toml'])
def test_compact_local_python_references_are_rejected(tmp_path, dependency, manifest):
    (tmp_path / 'localdir').mkdir()
    content = (f'[project]\ndependencies=["{dependency}"]\n' if manifest == 'pyproject.toml'
               else dependency + '\n')
    if manifest == 'pyproject.toml':
        put(tmp_path / 'uv.lock', 'version = 1\n')
    put(tmp_path / manifest, content)
    if manifest == 'pyproject.toml' and dependency == 'localdir':
        # A bare project dependency name is a registry package, unlike a pip local directory.
        engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})
    else:
        with pytest.raises(ValueError, match='independent base provisioning'):
            engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})


@pytest.mark.parametrize('dependency', ['helper @ ./helper', 'helper@file:helper.whl',
                                      'helper@../helper', 'helper@/absolute'])
@pytest.mark.parametrize('included', [False, True])
def test_dependency_groups_cannot_reuse_candidate_local_helpers(tmp_path, dependency, included):
    content = f'[dependency-groups]\nhelpers=["{dependency}"]\n'
    if included:
        content += 'dev=[{include-group="helpers"}]\n'
    put(tmp_path / 'uv.lock', 'version = 1\n')
    put(tmp_path / 'pyproject.toml', content)
    with pytest.raises(ValueError, match='independent base provisioning'):
        engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})


def test_registry_dependency_groups_and_normalized_includes_are_supported(tmp_path):
    put(tmp_path / 'uv.lock', 'version = 1\n')
    put(tmp_path / 'pyproject.toml', '[dependency-groups]\nTest_Helpers=["pytest>=8"]\n'
        'dev=[{include-group="test-helpers"},"coverage==7.13.5"]\n')
    engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})


@pytest.mark.parametrize('groups', [
    'dev=[{include-group="missing"}]',
    'dev=[{include-group="helpers"}]\nhelpers=[{include-group="dev"}]',
    'dev=[{path="helper"}]',
    'dev="pytest"',
    'Test_Helpers=[]\ntest-helpers=[]',
])
def test_unbounded_or_malformed_dependency_groups_fail_closed(tmp_path, groups):
    put(tmp_path / 'uv.lock', 'version = 1\n')
    put(tmp_path / 'pyproject.toml', '[dependency-groups]\n' + groups + '\n')
    with pytest.raises((ValueError, TypeError)):
        engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})


@pytest.mark.parametrize('dependency,allowed', [('hatchling>=1', True),
                                               ('helper @ ./local-helper', False),
                                               ('helper@file:helper.whl', False)])
def test_build_system_requirements_cannot_reuse_candidate_helpers(tmp_path, dependency, allowed):
    put(tmp_path / 'uv.lock', 'version = 1\n')
    put(tmp_path / 'pyproject.toml', f'[build-system]\nrequires=["{dependency}"]\n'
        'build-backend="helper"\n')
    if allowed:
        engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})
    else:
        with pytest.raises(ValueError, match='independent base provisioning'):
            engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})


@pytest.mark.parametrize('content', [
    '[build-system]\nbackend-path=["backend"]\n',
    '[tool.setuptools.dynamic.dependencies]\nfile=["deps.txt"]\n',
    '[tool.setuptools.dynamic.optional-dependencies]\ndev={file=["dev.txt"]}\n',
    '[tool.hatch.metadata.hooks.custom]\npath="hook.py"\n',
    '[tool.hatch.envs.test]\ndependencies=["helper @ ./helper"]\n',
    '[tool.poetry]\n', '[tool.pdm]\n', '[tool.rye]\n', '[tool.pixi]\n',
])
def test_declared_custom_python_layouts_require_independent_provisioning(tmp_path, content):
    put(tmp_path / 'uv.lock', 'version = 1\n')
    put(tmp_path / 'pyproject.toml', content)
    with pytest.raises(ValueError, match='independent base provisioning'):
        engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})


@pytest.mark.parametrize('setting,value', [
    ('sources', '{}'), ('workspace', '{}'), ('dev-dependencies', '["helper @ ./helper"]'),
    ('override-dependencies', '["helper @ ./helper"]'),
    ('constraint-dependencies', '["helper @ ./helper"]'),
    ('build-constraint-dependencies', '["helper @ ./helper"]'),
    ('extra-build-dependencies', '{helper=["dependency @ ./dependency"]}'),
    ('index', '[{url="./wheels"}]'), ('index-url', '"file:./wheels"'),
    ('extra-index-url', '["file:./wheels"]'), ('find-links', '["./wheels"]'),
])
def test_custom_uv_dependency_inputs_are_explicitly_unsupported(tmp_path, setting, value):
    put(tmp_path / 'uv.lock', 'version = 1\n')
    put(tmp_path / 'pyproject.toml', f'[tool.uv]\n{setting}={value}\n')
    with pytest.raises(ValueError, match='independent base provisioning'):
        engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})


def test_standalone_uv_configuration_cannot_escape_input_validation(tmp_path):
    put(tmp_path / 'uv.toml', 'override-dependencies=["helper @ ./helper"]\n')
    with pytest.raises(ValueError, match='independent base provisioning'):
        engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})


@pytest.mark.parametrize('requirement', [
    '--find-links wheels', '--find-links=wheels', '-f wheels', '-fwheels',
    '--index-url file:./wheels', '--extra-index-url=file:./wheels',
    '${DEPENDENCY}', 'package==${VERSION}', 'package [extra] @ ../helper',
    'https://example.invalid/pkg.whl ; python_version > "3"', '-r other.txt', '-e .',
    'vendor/pkg.tgz', 'pkg.tar', 'pkg.tar.bz2', 'pkg.tar.xz', '~user/pkg.whl',
])
def test_unbounded_pip_sources_and_local_archives_require_independent_provisioning(tmp_path, requirement):
    put(tmp_path / 'requirements.txt', requirement + '\n')
    with pytest.raises(ValueError, match='independent base provisioning'):
        engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})


def test_static_registry_metadata_and_unrelated_tool_settings_remain_supported(tmp_path):
    put(tmp_path / 'uv.lock', 'version = 1\n')
    put(tmp_path / 'pyproject.toml', '[project]\ndependencies=["requests>=2"]\n'
        '[project.optional-dependencies]\ndev=["pytest>=8"]\n'
        '[build-system]\nrequires=["hatchling"]\nbuild-backend="hatchling.build"\n'
        '[tool.ruff]\nline-length=100\n')
    engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})


def test_compiled_requirements_that_include_each_other_are_supported(tmp_path):
    digest = 'a' * 64
    put(tmp_path / 'requirements.txt', f'requests==2.32.3 \\\n    --hash=sha256:{digest} \\\n'
        f'    --hash=sha256:{digest}\n    # via app\ncolorama==0.4.6 ; sys_platform == "win32"\n')
    put(tmp_path / 'requirements-dev.txt', '-r ./requirements.txt\n--constraint=requirements.txt\npytest>=7\n')
    engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})


def test_environment_with_a_broken_package_is_still_identified(tmp_path, monkeypatch):
    put(tmp_path / 'broken-1.dist-info/METADATA', '')
    monkeypatch.setenv('PYTHONPATH', str(tmp_path))
    names = [name for name, _ in runner.python_environment(base=False)['distributions']]
    assert 'None' in names and 'pytest' in names


@pytest.mark.parametrize('content', [
    '[project]\ndependencies="helper"\n',
    '[project]\ndynamic="dependencies"\n',
    '[project.optional-dependencies]\ndev="helper"\n',
    '[build-system]\nrequires="helper"\n',
    '[project]\ndependencies=[" helper [extra] @ ../helper"]\n',
    '[tool.flit.metadata]\nrequires=["helper @ ./helper"]\n',
    '[tool.uv.pip]\nfind-links=["wheels"]\n',
    '[[tool.uv.dependency-metadata]]\nname="helper"\nrequires-dist=["local @ ./local"]\n',
])
def test_unsupported_or_malformed_static_python_inputs_fail_closed(tmp_path, content):
    put(tmp_path / 'uv.lock', 'version = 1\n')
    put(tmp_path / 'pyproject.toml', content)
    with pytest.raises((ValueError, TypeError)):
        engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})


def test_pyproject_without_frozen_uv_lock_requires_independent_provisioning(tmp_path, monkeypatch):
    repo(tmp_path)
    put(tmp_path / 'pyproject.toml', '[project]\ndependencies=["requests>=2"]\n')
    git(tmp_path, 'add', 'pyproject.toml')
    git(tmp_path, 'commit', '-qm', 'static project')
    monkeypatch.setattr(engine.RequiredCommands, 'run', lambda *a, **k: runner.RunOutput(0, '{}', ''))
    monkeypatch.setattr(runner, 'run_tests', lambda *a, **k: pytest.fail('missing environment evidence'))
    verdict = engine.check(str(tmp_path), measure_base_coverage=True)
    assert not verdict.passed and 'Python environment' in verdict.tool_error


@pytest.mark.parametrize('source,allowed', [
    ('{registry="https://pypi.org/simple"}', True), ('{editable="."}', True),
    ('{virtual="."}', True), ('{virtual="helper"}', False),
    ('{editable="helper"}', False), ('{directory="helper"}', False),
    ('{path="helper.whl"}', False), ('{registry="file:./wheels"}', False),
])
def test_uv_lock_sources_are_registry_or_own_root_only(tmp_path, source, allowed):
    put(tmp_path / 'pyproject.toml', '[project]\nname="fixture"\n')
    put(tmp_path / 'uv.lock', f'version=1\n[[package]]\nname="fixture"\nsource={source}\n')
    if allowed:
        engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})
    else:
        with pytest.raises(ValueError, match='independent base provisioning'):
            engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})


def test_uv_lock_registry_source_cannot_hide_local_artifact(tmp_path):
    put(tmp_path / 'pyproject.toml', '[project]\nname="fixture"\n')
    put(tmp_path / 'uv.lock', 'version=1\n[[package]]\nname="helper"\n'
        'source={registry="https://pypi.org/simple"}\nwheels=[{url="file:helper.whl"}]\n')
    with pytest.raises(ValueError, match='independent base provisioning'):
        engine._check_base_dependencies(str(tmp_path), str(tmp_path), {'python'})


def _lose_baseline_object(root, base):
    """Delete the committed baseline's object, as a damaged or partial clone would."""
    blob = git(root, 'rev-parse', f'{base}:.proofofwork/baseline.json').strip()
    path = root / '.git' / 'objects' / blob[:2] / blob[2:]
    path.chmod(0o644)
    path.unlink()


@pytest.mark.parametrize('extra', [
    ['--coverage-policy', 'test-only'], ['--measure-base-coverage'], [], ['--staged'],
])
def test_unreadable_trusted_baseline_never_counts_as_absent(tmp_path, capsys, extra):
    base = repo(tmp_path, payload(100))
    _lose_baseline_object(tmp_path, base)
    code = main(['check', '--root', str(tmp_path), '--base', base, '--json', *extra])
    verdict = json.loads(capsys.readouterr().out)
    assert code == 3, verdict['reasons']
    assert not verdict['passed'] and verdict['tool_error']
    assert 'coverage-baseline-error' in {finding['rule'] for finding in verdict['findings']}
    assert not verdict['tests']['ran']


@pytest.mark.parametrize('failing', ['ls-tree', 'show'])
def test_git_timeout_reading_baseline_blocks_test_only(monkeypatch, tmp_path, capsys, failing):
    base = repo(tmp_path, payload(100))
    real = gitdiff._git

    def flaky(root, *args):
        if args[0] in (failing, 'cat-file') and any('baseline.json' in arg for arg in args):
            raise gitdiff.GitError('git command exceeded 60 seconds')
        return real(root, *args)

    monkeypatch.setattr(gitdiff, '_git', flaky)
    code = main(['check', '--root', str(tmp_path), '--base', base, '--json',
                 '--coverage-policy', 'test-only'])
    verdict = json.loads(capsys.readouterr().out)
    assert code == 3 and not verdict['passed']
    assert 'exceeded 60 seconds' in verdict['tool_error']


def test_absent_baseline_is_still_recognized(tmp_path):
    base = repo(tmp_path)
    assert baseline_exists(str(tmp_path), base_ref=base) is False
    assert read_baseline_metadata(str(tmp_path), base_ref=base) is None


def _commit_baseline_entry(root, mode, path='.proofofwork/baseline.json'):
    """Commit an index entry directly, so a symlink needs no operating system support."""
    source = root.parent / 'floor.json'
    source.write_text(json.dumps(payload(0)))
    blob = git(root, 'hash-object', '-w', str(source)).strip()
    git(root, 'update-index', '--add', '--cacheinfo', f'{mode},{blob},{path}')
    git(root, 'commit', '-qm', 'unusual baseline')
    (root / 'app.py').write_text('value = 3\n')
    git(root, 'add', 'app.py')
    return git(root, 'rev-parse', 'HEAD').strip()


@pytest.mark.parametrize('mode, path', [
    ('120000', '.proofofwork/baseline.json'),
    ('100644', '.proofofwork/baseline.json/floor.json'),
    ('120000', '.proofofwork'),
], ids=['symlink', 'directory', 'symlinked-parent'])
@pytest.mark.parametrize('extra', [[], ['--staged'], ['--coverage-policy', 'test-only']])
def test_baseline_must_be_a_regular_committed_file(tmp_path, capsys, mode, path, extra):
    root = tmp_path / 'project'
    root.mkdir()
    repo(root)
    base = _commit_baseline_entry(root, mode, path)
    code = main(['check', '--root', str(root), '--base', base, '--json', *extra])
    verdict = json.loads(capsys.readouterr().out)
    assert code == 3 and not verdict['passed'], verdict['reasons']
    assert 'not a regular file' in verdict['tool_error']
    assert not verdict['tests']['ran']


@pytest.mark.parametrize('scenario', ['suite-base', 'staged-head'])
def test_configured_suites_find_the_baseline_from_a_nested_root(tmp_path, scenario):
    reviewed = repo(tmp_path, payload(100)).strip()
    nested = tmp_path / 'service'
    nested.mkdir()
    if scenario == 'suite-base':
        git(tmp_path, 'rm', '-q', '--cached', '.proofofwork/baseline.json')
        git(tmp_path, 'commit', '-qm', 'without baseline')
        other = git(tmp_path, 'rev-parse', 'HEAD').strip()
        options = {'commit': reviewed, 'base_ref': other, 'staged': False}
    else:
        empty = subprocess.run(['git', 'mktree'], cwd=tmp_path, input='', check=True,
                               capture_output=True, text=True).stdout.strip()
        other = git(tmp_path, 'commit-tree', empty, '-m', 'empty').strip()
        options = {'commit': other, 'base_ref': other, 'staged': True}
    with pytest.raises(ValueError, match='trusted coverage baseline exists'):
        check_coverage_policy(str(nested), update_baseline=False, **options)


def _nested_floor(root, coverage):
    """A baseline committed only under service/, where `--root service` would write it."""
    repo(root)
    put(root / 'service/.proofofwork/baseline.json', payload(coverage))
    git(root, 'add', '-f', 'service/.proofofwork/baseline.json')
    git(root, 'commit', '-qm', 'nested baseline')
    return git(root, 'rev-parse', 'HEAD')


@pytest.mark.parametrize('staged', [False, True])
def test_configured_suites_respect_a_baseline_committed_under_the_root(tmp_path, staged):
    base = _nested_floor(tmp_path, 100)
    (tmp_path / 'service/.proofofwork/baseline.json').unlink()
    with pytest.raises(ValueError, match='trusted coverage baseline exists'):
        check_coverage_policy(str(tmp_path / 'service'), base, base_ref=base, staged=staged,
                              update_baseline=False)


def test_committed_floor_is_read_from_the_root_or_the_repository_top(tmp_path):
    base = _nested_floor(tmp_path, 100)
    nested = str(tmp_path / 'service')
    assert baseline_exists(nested, base_ref=base)
    assert read_baseline_metadata(nested, base_ref=base)['coverage'] == 100
    assert not baseline_exists(str(tmp_path), base_ref=base)
    put(tmp_path / '.proofofwork/baseline.json', payload(80))
    git(tmp_path, 'add', '-f', '.proofofwork/baseline.json')
    git(tmp_path, 'commit', '-qm', 'top baseline')
    both = git(tmp_path, 'rev-parse', 'HEAD')
    assert read_baseline_metadata(nested, base_ref=both)['coverage'] == 80


# The last one is unclear, and running the suite says so.
@pytest.mark.parametrize('framework', ['jest', 'vitest', 'pnpm -r unit'])
def test_data_change_uses_reviewed_suites_even_when_candidate_hides_js(tmp_path, monkeypatch, framework):
    repo(tmp_path)
    put(tmp_path / 'package.json', {'scripts': {'test': 'npm run unit', 'unit': framework}})
    git(tmp_path, 'add', 'package.json')
    git(tmp_path, 'commit', '-qm', 'mixed project')
    base = git(tmp_path, 'rev-parse', 'HEAD')
    put(tmp_path / 'package.json', {})
    calls = []

    def run(sandbox, root, languages, **kwargs):
        calls.append(languages)
        return TestResult(ran=True, passed=False, framework='pytest+jest')

    monkeypatch.setattr(runner, 'run_tests', run)
    verdict = engine.check(str(tmp_path), base_ref=base)
    assert calls == [{'python', 'js'}]
    assert not verdict.passed


def test_first_run_uses_reviewed_pytest_and_provisioned_environment(tmp_path, capsys):
    import platform
    from importlib.metadata import version

    repo(tmp_path)
    put(tmp_path / 'pyproject.toml', '[project]\nname="fixture"\ndependencies=["pytest>=7"]\n')
    put(tmp_path / 'requirements-dev.txt', '# test tools\npytest>=7\ncoverage\n')
    git(tmp_path, 'add', '-A')
    git(tmp_path, 'commit', '-qm', 'static dependencies')
    put(tmp_path / 'page.html', 'new template')
    git(tmp_path, 'add', 'page.html')
    # A candidate-only manifest must not add a JS requirement to discovery.
    put(tmp_path / 'package.json', {'devDependencies': {'jest': '30'}})
    code = main(['check', '--root', str(tmp_path), '--measure-base-coverage', '--json'])
    verdict = json.loads(capsys.readouterr().out)
    assert code == 0, verdict['reasons']
    assert verdict['tests']['framework'] == 'pytest'
    environments = verdict['python_environments']
    assert environments['base'] == environments['candidate']
    assert environments['base']['version'] == platform.python_version()
    assert ['pytest', version('pytest')] in environments['base']['distributions']


@pytest.mark.parametrize('functions', [None, 'check', 'check_*', 'spec_* check_valu?', 'check_[uv]alue',
                                       'check_[!a]*'])
def test_docs_change_runs_tests_named_by_reviewed_pytest_config(tmp_path, functions):
    repo(tmp_path)
    git(tmp_path, 'mv', 'test_app.py', 'check_app.py')
    put(tmp_path / 'pytest.ini', '[pytest]\npython_files = check_*.py\n'
        + (f'python_functions = {functions}\n' if functions else ''))
    if functions:
        put(tmp_path / 'check_app.py', 'from app import value\n\ndef check_value():\n    assert value\n')
    git(tmp_path, 'add', '-A')
    git(tmp_path, 'commit', '-qm', 'project test names')
    put(tmp_path / 'README.md', 'docs')
    git(tmp_path, 'add', 'README.md')
    verdict = engine.check(str(tmp_path), measure_base_coverage=True)
    assert verdict.passed and verdict.tests.framework == 'pytest', verdict.reasons


@pytest.mark.parametrize('functions,product,found', [
    ('*_test', 'run_tests', set()), ('*_test', 'run_test', {'app.py'}), ('check', 'checkout', {'app.py'}),
    ('check_[ab]', 'check_a', {'app.py'}), ('check_[ab]', 'check_c', set()), ('check_[ab]', 'check_ab', set()),
    ('check_[!ab]', 'check_c', {'app.py'}), ('check_[!ab]', 'check_a', set()), ('check_[0-9]', 'check_7', {'app.py'}),
    ('check[!_]*', 'check', set()), ('check[!_]*', 'checkZero', {'app.py'}), ('check[!_]*', 'check_zero', set()),
    ('check[^a]', 'check', set()), ('check[^a]', 'checka', {'app.py'}), ('check[z-a]', 'checkb', set()),
])
def test_a_wildcard_covers_the_whole_name(tmp_path, functions, product, found):
    repo(tmp_path)
    settings = {'python_files': '*.py', 'python_functions': functions}
    put(tmp_path / 'pytest.ini', '[pytest]\npython_files = *.py\n')
    put(tmp_path / 'app.py', f'def {product}():\n    return 1\n')
    git(tmp_path, 'add', '-A')
    git(tmp_path, 'commit', '-qm', 'wide file names')
    assert pytest_config.named_tests_of(str(tmp_path), 'HEAD', 'pytest.ini', settings) == found


def test_environment_drift_is_missing_evidence(tmp_path, capsys, monkeypatch):
    base = repo(tmp_path)
    # Only the candidate inherits PYTHONPATH. The frozen checkout replaces it.
    extra = tmp_path / 'extra'
    put(extra / 'helper-1.dist-info/METADATA', 'Name: helper\nVersion: 1\n')
    monkeypatch.setenv('PYTHONPATH', str(extra))
    code = main(['check', '--root', str(tmp_path), '--base', base, '--measure-base-coverage', '--json'])
    verdict = json.loads(capsys.readouterr().out)
    assert code == 3 and not verdict['passed']
    assert 'environment' in verdict['tool_error']
    assert ['helper', '1'] not in verdict['python_environments']['base']['distributions']
    assert ['helper', '1'] in verdict['python_environments']['candidate']['distributions']


@pytest.mark.parametrize('floors', [{'python': 95}, {'python': 95, 'js': False},
                                    {'python': 95, 'js': 60}, None])
def test_invalid_language_floors_cannot_fall_back_to_minimum(tmp_path, monkeypatch, floors):
    base = repo(tmp_path, {**payload(50, ['js', 'python']), 'floors': floors})
    monkeypatch.setattr(runner, 'run_tests', lambda *a, **k: TestResult(
        ran=True, passed=True, coverage=100, js_coverage=100, framework='pytest+jest'))
    verdict = engine.check(str(tmp_path), base_ref=base)
    assert not verdict.passed and 'coverage-baseline-invalid' in rules(verdict)
