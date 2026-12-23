"""Exercise source release refusal paths without signing or publishing anything."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / '.github/workflows/homebrew-release-sync.yml').read_text())
PUBLISH = yaml.safe_load((ROOT / '.github/workflows/homebrew-tap-publish.yml').read_text())
STEPS = WORKFLOW['jobs']['source_archive']['steps']
COMMIT = 'a' * 40


def step(prefix):
    return next(s for s in STEPS if s.get('name', '').startswith(prefix))


@pytest.fixture
def release_env(tmp_path):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    git = bin_dir / 'git'
    git.write_text('''#!/bin/bash
case "$1" in
  rev-parse|rev-list) printf '%s\\n' "$EXPECTED_COMMIT" ;;
  archive) printf 'deterministic test archive' ;;
  *) exit 98 ;;
esac
''')
    gh = bin_dir / 'gh'
    gh.write_text('''#!/bin/bash
printf '%s\\n' "$*" >> "$CALLS"
case "$1 $2" in
  'attestation verify')
    if [ "$BAD_SIGNATURE" = true ]; then exit 1; fi
    printf '%s\\n' "$VERIFICATIONS" ;;
  'release download') exit 1 ;;
  'release upload') exit 0 ;;
  *) exit 99 ;;
esac
''')
    git.chmod(0o755)
    gh.chmod(0o755)
    if shutil.which('sha256sum') is None:
        # The workflow runs on ubuntu, which ships GNU sha256sum; macOS has
        # only shasum. Same output format, so the step runs as written here.
        sha = bin_dir / 'sha256sum'
        sha.write_text('#!/bin/bash\nexec shasum -a 256 "$@"\n')
        sha.chmod(0o755)
    return {**os.environ, 'PATH': f'{bin_dir}:{os.environ["PATH"]}',
            'TAG': 'v3.7.0', 'GITHUB_REF': 'refs/tags/v3.7.0',
            'GITHUB_SHA': COMMIT, 'EXPECTED_COMMIT': COMMIT,
            'RUNNER_TEMP': str(tmp_path), 'GITHUB_ENV': str(tmp_path / 'env'),
            'GITHUB_OUTPUT': str(tmp_path / 'outputs'),
            'GITHUB_REPOSITORY': 'cirwel/unitares', 'CALLS': str(tmp_path / 'calls'),
            'UNITARES_VERSION': '3.7.0', 'UNITARES_COMMIT': COMMIT,
            'BAD_SIGNATURE': 'false', 'VERIFICATIONS': '[{"verificationResult":{}}]'}


def run_step(prefix, env):
    return subprocess.run(['bash', '-c', step(prefix)['run']], env=env,
                          text=True, capture_output=True)


@pytest.mark.parametrize('field,value', [('GITHUB_REF', 'refs/heads/master'),
                                        ('GITHUB_SHA', 'b' * 40), ('TAG', '../bad')])
def test_checkout_cannot_impersonate_release_context(release_env, field, value):
    release_env[field] = value
    result = run_step('Build or verify', release_env)
    assert result.returncode != 0
    assert not Path(release_env['CALLS']).exists()


def test_build_never_publishes_unsigned_archive(release_env):
    assert run_step('Build or verify', release_env).returncode == 0
    assert 'release upload' not in Path(release_env['CALLS']).read_text()
    assert step('Attest')['uses'].endswith('4d101475d8b20a2381f78447822ac1eab6504dd8')
    assert STEPS.index(step('Attest')) < STEPS.index(step('Verify provenance'))


@pytest.mark.parametrize('setting,value', [('BAD_SIGNATURE', 'true'), ('VERIFICATIONS', '[]')])
def test_invalid_or_empty_verification_blocks_publication(release_env, setting, value):
    release_env[setting] = value
    result = run_step('Verify provenance', release_env)
    assert result.returncode != 0
    calls = Path(release_env['CALLS']).read_text()
    assert 'release upload' not in calls
    assert 'release download' not in calls


def test_publisher_uses_fixed_signer_and_exact_source(release_env):
    result = run_step('Verify provenance', release_env)
    assert result.returncode == 0, result.stderr
    calls = Path(release_env['CALLS']).read_text()
    assert '--repo cirwel/unitares' in calls
    assert '--signer-workflow cirwel/unitares/.github/workflows/homebrew-release-sync.yml' in calls
    assert f'--source-digest {COMMIT}' in calls
    assert f'--signer-digest {COMMIT}' in calls
    assert '--source-ref refs/tags/v3.7.0' in calls
    assert '--deny-self-hosted-runners' in calls
    assert calls.index('attestation verify') < calls.index('release upload')


def test_tap_code_cannot_inherit_upstream_signing_or_release_write_authority():
    signing = WORKFLOW['jobs']['source_archive']
    rendering = WORKFLOW['jobs']['render']
    assert signing['permissions'] == {'contents': 'write', 'id-token': 'write', 'attestations': 'write'}
    assert rendering['permissions'] == {'contents': 'read', 'pull-requests': 'read'}
    assert rendering['needs'] == 'source_archive'
    assert 'environment' not in rendering
    guard = rendering['steps'][0]
    assert guard['env']['APP_KEY_PRESENT'] == "${{ secrets.UNITARES_AGENT_APP_PRIVATE_KEY != '' }}"
    assert guard['run'] == 'test "$APP_KEY_PRESENT" = false'
    assert all('create-github-app-token' not in s.get('uses', '') for s in rendering['steps'])
    source_checkout = next(s for s in rendering['steps'] if s.get('name', '').startswith('Check out the verified'))
    assert source_checkout['with']['ref'] == '${{ github.sha }}'
    # The tag-context workflow holds no secret; the key-bearing job lives in a
    # workflow_run workflow, which always runs master's copy of its file.
    assert set(WORKFLOW['jobs']) == {'source_archive', 'render'}
    assert 'environment' not in signing
    assert 'secrets.' not in yaml.safe_dump(WORKFLOW).replace("secrets.UNITARES_AGENT_APP_PRIVATE_KEY != ''", '')
    assert set(PUBLISH[True]) == {'workflow_run'}  # yaml reads the `on:` key as True
    assert PUBLISH[True]['workflow_run'] == {'workflows': [WORKFLOW['name']], 'types': ['completed']}
    verifying, publishing = PUBLISH['jobs']['verify'], PUBLISH['jobs']['publish']
    # The checks run without the key; only the job after them enters the environment.
    assert 'environment' not in verifying
    assert 'secrets.' not in yaml.safe_dump(verifying)
    assert publishing['environment'] == 'homebrew-release-sync'
    assert publishing['needs'] == 'verify'
    assert publishing['if'] == "vars.UNITARES_HOMEBREW_RELEASE_SYNC_ENABLED == 'true' && github.run_attempt == 1"
    for condition in (
        "vars.UNITARES_HOMEBREW_RELEASE_SYNC_ENABLED == 'true'",
        "github.event.workflow_run.conclusion == 'success'",
        "github.event.workflow_run.path == '.github/workflows/homebrew-release-sync.yml'",
        "github.event.workflow_run.repository.full_name == 'cirwel/unitares'",
        "github.event.workflow_run.head_repository.full_name == 'cirwel/unitares'",
    ):
        assert condition in verifying['if']
    assert verifying['permissions'] == {'contents': 'read', 'actions': 'read', 'attestations': 'read'}
    assert publishing['permissions'] == {'contents': 'read', 'actions': 'read'}
    for job in (verifying, publishing):
        assert all('python' not in s.get('run', '') for s in job['steps'])
        # Event fields reach shells only through env, never spliced into a script.
        assert all('github.event' not in s.get('run', '') for s in job['steps'])
    gate = next(s['run'] for s in verifying['steps'] if s.get('id') == 'release')
    assert 'git rev-list --first-parent "$master"' in gate and 'master=refs/remotes/origin/master' in gate
    assert '| grep -q' not in gate  # a pipe into grep -q fails under pipefail on a match
    assert 'is not the newest stable release' in gate and 'does not build on' in gate
    assert '--exclude-drafts --exclude-pre-releases' in gate
    assert '--source-ref "refs/tags/$tag"' in gate and '--signer-digest "$SOURCE_SHA"' in gate
    names = [s['name'] for s in publishing['steps']]
    assert names.index('Require the patch that verify read') < names.index('Mint a tap-scoped App token')
    assert all('_tap' not in s.get('working-directory', '') for s in signing['steps'])
    assert not any(s.get('with', {}).get('repository') == 'cirwel/homebrew-unitares' for s in signing['steps'])
    assert set(signing['outputs']) == {'version', 'commit', 'sha256', 'url'}
    assert rendering['env']['UNITARES_COMMIT'] == '${{ needs.source_archive.outputs.commit }}'


def test_archive_outputs_match_the_verified_source(release_env):
    result = run_step('Build or verify', release_env)
    assert result.returncode == 0, result.stderr
    outputs = dict(line.split('=', 1) for line in Path(release_env['GITHUB_OUTPUT']).read_text().splitlines())
    assert outputs['version'] == '3.7.0'
    assert outputs['commit'] == COMMIT
    assert len(outputs['sha256']) == 64
    assert outputs['url'] == 'https://github.com/cirwel/unitares/releases/download/v3.7.0/unitares-3.7.0.tar.gz'


def test_render_guard_refuses_a_repository_level_app_key(release_env):
    guard = WORKFLOW['jobs']['render']['steps'][0]['run']
    for present, expected in [('true', 1), ('false', 0)]:
        result = subprocess.run(['bash', '-c', guard], env={**release_env, 'APP_KEY_PRESENT': present})
        assert result.returncode == expected


@pytest.mark.parametrize('mode', ['regular', 'extra_only', 'mixed_extra', 'symlink', 'deletion', 'missing', 'empty', 'rename_from_extra', 'wrong_url', 'wrong_sha', 'empty_outdated', 'comment_decoy', 'extra_url', 'lease_plane_stale'])
def test_publisher_patch_policy_with_real_git(tmp_path, mode):
    repo = tmp_path / 'repo'
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null', *args],
                                       cwd=repo, stderr=subprocess.DEVNULL)

    git('init', '-q')
    git('config', 'user.name', 'Fixture')
    git('config', 'user.email', 'fixture@example.invalid')
    url = 'https://github.com/cirwel/unitares/releases/download/v3.7.0/unitares-3.7.0.tar.gz'
    sha = 'a' * 64
    verified = f'class U\n  url "{url}"\n  sha256 "{sha}"\nend\n'
    outdated = verified.replace('3.7.0', '3.6.0').replace(sha, 'f' * 64)
    target = repo / 'Formula/unitares.rb'
    lease = repo / 'Formula/unitares-lease-plane.rb'
    target.parent.mkdir()
    baseline = verified if mode == 'empty' else outdated
    target.write_text(baseline)
    lease.write_text(baseline)
    if mode == 'rename_from_extra':
        (repo / 'scripts').mkdir()
        (repo / 'scripts/rename-source').write_text('rename candidate\n')
    else:
        (repo / 'SOURCES.json').write_text('{}\n')
    git('add', '.')
    git('commit', '-qm', 'baseline')
    outside = tmp_path / 'untouched'
    outside.write_text('outside unchanged\n')
    if mode == 'rename_from_extra':
        git('mv', 'scripts/rename-source', 'SOURCES.json')
    if mode in ('regular', 'mixed_extra', 'wrong_url', 'wrong_sha', 'comment_decoy', 'extra_url'):
        target.write_text(verified)
        lease.write_text(verified)
    if mode == 'lease_plane_stale':
        target.write_text(verified)
    if mode == 'wrong_url':
        target.write_text(verified.replace('v3.7.0/unitares-3.7.0', 'v3.6.0/unitares-3.6.0'))
    if mode == 'wrong_sha':
        target.write_text(verified.replace(sha, 'b' * 64))
    if mode == 'comment_decoy':
        # The verified values only in a comment; the live declarations differ.
        target.write_text(f'class U\n  # url "{url}"\n  # sha256 "{sha}"\n' + outdated.split('\n', 1)[1])
    if mode == 'extra_url':
        target.write_text(verified.replace('end\n', '  stable do\n    url "https://example.invalid/x.tar.gz"\n  end\nend\n'))
    if mode in ('extra_only', 'mixed_extra'):
        (repo / 'scripts').mkdir()
        (repo / 'scripts/untrusted.py').write_text('raise RuntimeError("must never execute")\n')
    if mode in ('symlink', 'deletion'):
        target.unlink()
        if mode == 'symlink':
            target.symlink_to(outside)
    git('add', '-A')
    patch_dir = tmp_path / 'tap-transition'
    patch_dir.mkdir()
    if mode != 'missing':
        patch_bytes = git('diff', '--cached', '--binary')
        if mode == 'rename_from_extra':
            assert b'rename from scripts/rename-source' in patch_bytes
        (patch_dir / 'release.patch').write_bytes(patch_bytes)
    git('reset', '--hard', 'HEAD')
    publishing = PUBLISH['jobs']['publish']['steps'][-1]['run']
    policy = publishing[publishing.index('patch="$RUNNER_TEMP'):publishing.index('git config user.name')]
    result = subprocess.run(['bash', '-euc', policy], cwd=repo,
                            env={**os.environ, 'RUNNER_TEMP': str(tmp_path),
                                 'UNITARES_ARCHIVE_URL': url, 'UNITARES_ARCHIVE_SHA256': sha},
                            capture_output=True, text=True)
    assert (result.returncode == 0) == (mode in ('regular', 'empty')), result.stderr
    assert outside.read_text() == 'outside unchanged\n'
    assert not (repo / 'scripts/untrusted.py').exists()
    if mode in ('extra_only', 'mixed_extra', 'missing', 'empty'):
        assert git('diff', '--cached', '--name-only') == b''
    if mode == 'rename_from_extra':
        assert 'unexpected patch path: scripts/rename-source' in result.stderr
    if mode in ('wrong_url', 'wrong_sha', 'comment_decoy', 'extra_url', 'lease_plane_stale', 'empty_outdated'):
        assert 'must declare exactly the verified archive URL and SHA-256' in result.stderr
    if mode == 'regular':
        assert git('diff', '--cached', '--name-only').decode().split() == ['Formula/unitares-lease-plane.rb', 'Formula/unitares.rb']


def _gate_script():
    return next(s['run'] for s in PUBLISH['jobs']['verify']['steps'] if s.get('id') == 'release')


@pytest.fixture
def gate_repo(tmp_path):
    """master: base(v1.0.0) - mid - merge(side) - release(v1.1.0); plus an off-master commit."""
    repo = tmp_path / 'repo'
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null', *args], cwd=repo,
                                       stderr=subprocess.DEVNULL, text=True).strip()

    git('init', '-q', '-b', 'master')
    git('config', 'user.name', 'Fixture')
    git('config', 'user.email', 'fixture@example.invalid')
    shas = {}
    for name in ('base', 'mid'):
        git('commit', '-q', '--allow-empty', '-m', name)
        shas[name] = git('rev-parse', 'HEAD')
    git('checkout', '-q', '-b', 'side')
    git('commit', '-q', '--allow-empty', '-m', 'side')
    shas['side'] = git('rev-parse', 'HEAD')
    git('checkout', '-q', 'master')
    git('merge', '-q', '--no-ff', '-m', 'merge', 'side')
    git('commit', '-q', '--allow-empty', '-m', 'release')
    shas['release'] = git('rev-parse', 'HEAD')
    git('checkout', '-q', '-b', 'stray', shas['base'])
    git('commit', '-q', '--allow-empty', '-m', 'stray')
    shas['stray'] = git('rev-parse', 'HEAD')
    git('checkout', '-q', 'master')
    git('commit', '-q', '--allow-empty', '-m', 'after')
    shas['after'] = git('rev-parse', 'HEAD')
    git('update-ref', 'refs/remotes/origin/master', shas['after'])
    git('tag', 'v1.0.0', shas['base'])
    git('tag', 'v1.1.0', shas['release'])
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    (bin_dir / 'gh').write_text('''#!/bin/bash
printf '%s\\n' "$*" >> "$CALLS"
case "$1 $2" in
  'release view') printf '%s\\n' "$RELEASE_STATE" ;;
  'release list') printf '%b\\n' "$PUBLISHED_TAGS" ;;
  'release download')
    while [ $# -gt 0 ]; do [ "$1" = --output ] && { printf 'archive' > "$2"; exit 0; }; shift; done; exit 1 ;;
  'attestation verify') [ "$BAD_SIGNATURE" = true ] && exit 1; printf '[{}]\\n' ;;
  *) exit 99 ;;
esac
''')
    (bin_dir / 'gh').chmod(0o755)
    if shutil.which('sha256sum') is None:
        (bin_dir / 'sha256sum').write_text('#!/bin/bash\nexec shasum -a 256 "$@"\n')
        (bin_dir / 'sha256sum').chmod(0o755)
    env = {**os.environ, 'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'RUNNER_TEMP': str(tmp_path),
           'GITHUB_OUTPUT': str(tmp_path / 'outputs'), 'GITHUB_REPOSITORY': 'cirwel/unitares',
           'CALLS': str(tmp_path / 'calls'), 'RELEASE_STATE': 'false false', 'BAD_SIGNATURE': 'false',
           'SOURCE_REF_NAME': 'v1.1.0', 'SOURCE_SHA': shas['release'], 'PUBLISHED_TAGS': 'v1.0.0\\nv1.1.0'}
    return repo, git, shas, env


def _run_gate(repo, env):
    return subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', _gate_script()],
                          cwd=repo, env=env, capture_output=True, text=True)


def test_tap_publish_gate_accepts_the_newest_release_on_master(gate_repo, tmp_path):
    repo, _, shas, env = gate_repo
    result = _run_gate(repo, env)
    assert result.returncode == 0, result.stderr
    outputs = dict(line.split('=', 1) for line in (tmp_path / 'outputs').read_text().splitlines())
    assert outputs['tag'] == 'v1.1.0' and outputs['commit'] == shas['release']
    assert outputs['url'] == 'https://github.com/cirwel/unitares/releases/download/v1.1.0/unitares-1.1.0.tar.gz'
    calls = (tmp_path / 'calls').read_text()
    assert '--source-ref refs/tags/v1.1.0' in calls and f'--signer-digest {shas["release"]}' in calls


@pytest.mark.parametrize('case, message', [
    ('branch_name', 'not at a stable release tag'),
    ('tag_moved', 'does not point at the source run'),
    ('off_master', "not on master's first-parent history"),
    ('side_of_merge', "not on master's first-parent history"),
    ('decoy_origin_master_tag', "not on master's first-parent history"),
    ('replay_older_release', 'is not the newest stable release'),
    ('cut_from_older_history', 'does not build on'),
    ('two_tags_on_older_commit', 'does not build on'),
    ('draft_release', 'no published stable release page'),
    ('prerelease', 'no published stable release page'),
    ('bad_signature', ''),
])
def test_tap_publish_gate_refuses(gate_repo, case, message):
    repo, git, shas, env = gate_repo
    if case == 'branch_name':
        env['SOURCE_REF_NAME'] = 'master'
    elif case == 'tag_moved':
        env['SOURCE_SHA'] = shas['mid']
    elif case == 'off_master':
        git('tag', 'v1.2.0', shas['stray'])
        env.update(SOURCE_REF_NAME='v1.2.0', SOURCE_SHA=shas['stray'])
    elif case == 'side_of_merge':
        git('tag', 'v1.2.0', shas['side'])
        env.update(SOURCE_REF_NAME='v1.2.0', SOURCE_SHA=shas['side'])
    elif case == 'decoy_origin_master_tag':
        # Git resolves refs/tags/origin/master before refs/remotes/origin/master.
        git('tag', 'origin/master', shas['stray'])
        git('tag', 'v1.2.0', shas['stray'])
        env.update(SOURCE_REF_NAME='v1.2.0', SOURCE_SHA=shas['stray'])
    elif case == 'replay_older_release':
        env.update(SOURCE_REF_NAME='v1.0.0', SOURCE_SHA=shas['base'])
    elif case == 'cut_from_older_history':
        git('tag', 'v2.0.0', shas['mid'])
        env.update(SOURCE_REF_NAME='v2.0.0', SOURCE_SHA=shas['mid'], PUBLISHED_TAGS='v1.0.0\\nv1.1.0\\nv2.0.0')
    elif case == 'two_tags_on_older_commit':
        git('tag', 'v2.0.0', shas['mid'])
        git('tag', 'v2.0.1', shas['mid'])
        env.update(SOURCE_REF_NAME='v2.0.1', SOURCE_SHA=shas['mid'],
                   PUBLISHED_TAGS='v1.0.0\\nv1.1.0\\nv2.0.0\\nv2.0.1')
    elif case == 'draft_release':
        env['RELEASE_STATE'] = 'true false'
    elif case == 'prerelease':
        env['RELEASE_STATE'] = 'false true'
    elif case == 'bad_signature':
        env['BAD_SIGNATURE'] = 'true'
    result = _run_gate(repo, env)
    assert result.returncode != 0
    assert message in result.stderr
    assert not (Path(env['GITHUB_OUTPUT']).exists() and 'tag=' in Path(env['GITHUB_OUTPUT']).read_text())


@pytest.mark.parametrize('case', ['ok', 'extra_file', 'subdirectory', 'symlinked_patch', 'missing_base', 'bad_base'])
def test_tap_publish_accepts_only_the_two_artifact_files(tmp_path, case):
    script = next(s['run'] for s in PUBLISH['jobs']['verify']['steps'] if s.get('id') == 'artifact')
    d = tmp_path / 'tap-transition'
    d.mkdir()
    (d / 'release.patch').write_text('diff\n')
    if case != 'missing_base':
        (d / 'tap-commit').write_text(('z' if case == 'bad_base' else 'c') * 40 + '\n')
    if case == 'extra_file':
        (d / 'extra').write_text('x')
    if case == 'subdirectory':
        (d / 'nested').mkdir()
    if case == 'symlinked_patch':
        (tmp_path / 'elsewhere').write_text('diff\n')
        (d / 'release.patch').unlink()
        (d / 'release.patch').symlink_to(tmp_path / 'elsewhere')
    if shutil.which('sha256sum') is None:
        shim = tmp_path / 'bin'
        shim.mkdir()
        (shim / 'sha256sum').write_text('#!/bin/bash\nexec shasum -a 256 "$@"\n')
        (shim / 'sha256sum').chmod(0o755)
        path = f'{shim}:{os.environ["PATH"]}'
    else:
        path = os.environ['PATH']
    out = tmp_path / 'outputs'
    result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', script],
                            env={**os.environ, 'PATH': path, 'RUNNER_TEMP': str(tmp_path), 'GITHUB_OUTPUT': str(out)},
                            capture_output=True, text=True)
    assert (result.returncode == 0) == (case == 'ok'), result.stderr
    if case == 'ok':
        outputs = dict(line.split('=', 1) for line in out.read_text().splitlines())
        assert outputs['tap_commit'] == 'c' * 40 and len(outputs['patch_sha256']) == 64


@pytest.mark.parametrize('case', ['same', 'changed', 'symlink', 'missing'])
def test_publish_uses_only_the_patch_verify_read(tmp_path, case):
    script = next(s['run'] for s in PUBLISH['jobs']['publish']['steps'] if s['name'] == 'Require the patch that verify read')
    d = tmp_path / 'tap-transition'
    d.mkdir()
    import hashlib
    body = b'diff --git a/Formula/unitares.rb b/Formula/unitares.rb\n'
    expected = hashlib.sha256(body).hexdigest()
    if case in ('same', 'changed'):
        (d / 'release.patch').write_bytes(body if case == 'same' else body + b'+evil\n')
    if case == 'symlink':
        (tmp_path / 'elsewhere').write_bytes(body)
        (d / 'release.patch').symlink_to(tmp_path / 'elsewhere')
    path = os.environ['PATH']
    if shutil.which('sha256sum') is None:
        shim = tmp_path / 'bin'
        shim.mkdir()
        (shim / 'sha256sum').write_text('#!/bin/bash\nexec shasum -a 256 "$@"\n')
        (shim / 'sha256sum').chmod(0o755)
        path = f'{shim}:{path}'
    result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', script],
                            env={**os.environ, 'PATH': path, 'RUNNER_TEMP': str(tmp_path), 'PATCH_SHA256': expected},
                            capture_output=True, text=True)
    assert (result.returncode == 0) == (case == 'same'), result.stderr


def test_artifact_check_refuses_a_symlinked_directory(tmp_path):
    script = next(s['run'] for s in PUBLISH['jobs']['verify']['steps'] if s.get('id') == 'artifact')
    real = tmp_path / 'real'
    real.mkdir()
    (real / 'release.patch').write_text('diff\n')
    (real / 'tap-commit').write_text('c' * 40 + '\n')
    (tmp_path / 'tap-transition').symlink_to(real)
    result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', script],
                            env={**os.environ, 'RUNNER_TEMP': str(tmp_path), 'GITHUB_OUTPUT': str(tmp_path / 'o')},
                            capture_output=True, text=True)
    assert result.returncode != 0 and 'not a plain directory' in result.stderr


@pytest.mark.parametrize('case', ['stray_higher_tag_off_master', 'unpublished_higher_tag_on_master'])
def test_tap_publish_gate_ignores_tags_that_are_not_published_master_releases(gate_repo, case):
    repo, git, shas, env = gate_repo
    if case == 'stray_higher_tag_off_master':
        git('tag', 'v9.0.0', shas['stray'])
        env['PUBLISHED_TAGS'] = 'v1.0.0\\nv1.1.0\\nv9.0.0'
    else:
        git('tag', 'v1.2.0', shas['after'])  # tagged, release page not published yet
    result = _run_gate(repo, env)
    assert result.returncode == 0, result.stderr
