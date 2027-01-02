"""Native service controls preserve the installation and stop only their own writers."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts.install import homebrew_services as native

ROOT = Path(__file__).resolve().parents[1]
CONFIG = '''DB_POSTGRES_URL=postgresql://probe:private@localhost:5432/governance
UNITARES_LEASE_PLANE_DATABASE_URL=postgresql://probe:private@localhost:5432/governance
REDIS_URL=redis://127.0.0.1:6379/0
LEASE_PLANE_BEARER_TOKEN=fixture-only-token
UNITARES_LEASE_PLANE_HTTP_IP=127.0.0.1
UNITARES_LEASE_PLANE_HTTP_PORT=8788
UNITARES_LEASE_PLANE_URL=http://127.0.0.1:8788
LEASE_PLANE_BASE_URL=http://127.0.0.1:8788
UNITARES_GOVERNANCE_URL=http://127.0.0.1:8767
UNITARES_MODEL_ID=
'''


@pytest.mark.parametrize('entrypoint', ['script', 'module'])
@pytest.mark.parametrize('action', ['provision', 'setup', 'start'])
def test_cli_catches_provisioning_refusals(tmp_path, entrypoint, action):
    prefix = tmp_path / 'brew-prefix'
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    fake_brew = bin_dir / 'brew'
    fake_brew.write_text('#!/bin/sh\n[ "$1" = --prefix ] || exit 99\nprintf "%s\\n" "$TEST_BREW_PREFIX"\n')
    fake_brew.chmod(0o755)
    env = dict(os.environ, PATH=str(bin_dir), TEST_BREW_PREFIX=str(prefix),
               DB_POSTGRES_URL='fixture-database-secret')
    if action == 'provision':
        args = ['setup', '--provision-db']
        expected = 'Provisioning requires no existing'
    else:
        journal = prefix / 'var/unitares/native-setup.json'
        journal.parent.mkdir(parents=True, mode=0o700)
        journal.write_text('{}')
        journal.chmod(0o600)
        args = ['setup'] if action == 'setup' else ['start', '--check']
        expected = 'Invalid setup journal'
    # Exercise the installed file entrypoint and python -m on every CI OS.
    runner = '''import os, runpy, sys, urllib.request
# Import native stdlib proxy support before simulating the controller's OS gate.
sys.platform = 'darwin'
os.geteuid = lambda: 501
mode, script = sys.argv[1:3]
sys.argv = [script, *sys.argv[3:]]
if mode == 'script':
    sys.path.insert(0, os.path.dirname(script))
    runpy.run_path(script, run_name='__main__')
else:
    runpy.run_module('scripts.install.homebrew_services', run_name='__main__')
'''
    result = subprocess.run([sys.executable, '-c', runner, entrypoint,
                             str(ROOT / 'scripts/install/homebrew_services.py'), *args],
                            env=env, cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 1
    assert result.stderr.startswith('error: ' + expected)
    assert 'Traceback' not in result.stderr
    assert 'fixture-database-secret' not in result.stderr


@pytest.fixture
def manager(tmp_path, monkeypatch):
    brew = native.Homebrew.__new__(native.Homebrew)
    brew.prefix = tmp_path / 'brew'
    brew.app = brew.prefix / 'opt/unitares/libexec/app'
    brew.config = brew.prefix / 'etc/unitares/native.env'
    brew.config.parent.mkdir(parents=True)
    brew.config.write_text(CONFIG)
    brew.config.chmod(0o600)
    brew.env = {'PATH': '/usr/bin:/bin'}
    brew.brew = 'brew'
    for name, binary in (('unitares', 'unitares-server'), ('unitares-lease-plane', 'unitares-lease-plane'), ('postgresql@17', 'psql'), ('redis', 'redis-server')):
        path = brew.prefix / 'opt' / name / 'bin' / binary
        path.parent.mkdir(parents=True)
        path.write_text('#!/bin/sh\n')
        path.chmod(0o755)
    for key in ('UNITARES_NATIVE_ENV', 'HOMEBREW_USER_CONFIG_HOME'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    records = {}
    for name in native.SERVICES:
        binary = 'unitares-server' if name == 'unitares' else name
        records[name] = {'name': name, 'running': False, 'loaded': False, 'registered': False,
                         'pid': None, 'command': str(brew.prefix / 'opt' / name / 'bin' / binary)}
    monkeypatch.setattr(brew, 'info', lambda: records)
    calls = []
    def call(*args):
        calls.append(args)
        if args[0] == 'services':
            records[args[2]]['running'] = args[1] == 'start'
        return ''
    monkeypatch.setattr(brew, 'call', call)
    monkeypatch.setattr(brew, 'check_ports', lambda records: None)
    monkeypatch.setattr(brew, 'wait_port', lambda name, timeout: calls.append(('ready', name)))
    monkeypatch.setattr(brew, 'check_schema', lambda: calls.append(('schema',)))
    monkeypatch.setattr(brew, 'check_redis_reconciled', lambda: None)
    monkeypatch.setattr(brew, 'clear_redis_reconciled', lambda: None)
    monkeypatch.setattr(native.urllib.request, 'build_opener', lambda *args: SimpleNamespace(open=lambda *a, **k: io.StringIO('{"status":"healthy"}')))
    return brew, records, calls


@pytest.mark.parametrize('value', ['$(touch /never-run)', '`id`', 'foo; id', 'foo & id', '"$HOME"', 'foo\\bar'])
def test_config_refuses_shell_execution_without_echoing_value(tmp_path, value):
    path = tmp_path / 'native.env'
    path.write_text('SECRET=' + value + '\n')
    path.chmod(0o600)
    with pytest.raises(native.Refusal) as error:
        native.read_config(path)
    assert value not in str(error.value)


def test_config_accepts_literal_quoted_values_and_empty_fields(tmp_path):
    path = tmp_path / 'native.env'
    path.write_text('export DB="postgresql://user:p%26w@localhost:5432/db" # note\nTOKEN=\'a b$literal\'\nEMPTY=\n')
    path.chmod(0o600)
    assert native.read_config(path) == {'DB': 'postgresql://user:p%26w@localhost:5432/db', 'TOKEN': 'a b$literal', 'EMPTY': ''}


@pytest.mark.parametrize('mode', [0o644, 0o660])
def test_config_requires_private_permissions(manager, mode):
    brew, _, _ = manager
    brew.config.chmod(mode)
    with pytest.raises(native.Refusal, match='mode 600'):
        brew.configure()


def test_config_refuses_symlink(manager):
    brew, _, _ = manager
    target = brew.config.with_suffix('.saved')
    brew.config.rename(target)
    brew.config.symlink_to(target)
    with pytest.raises(native.Refusal, match='regular file'):
        brew.configure()


@pytest.mark.parametrize('old,new', [
    ('probe:private@localhost', 'probe:private@remote.example'),
    ('probe:private@localhost', 'probe@localhost'),
    ('http://127.0.0.1:8767', 'http://127.0.0.1:18767'),
    ('HTTP_PORT=8788', 'HTTP_PORT=8767'),
    ('HTTP_IP=127.0.0.1', 'HTTP_IP=0.0.0.0'),
    ('fixture-only-token', 'replace-before-starting'),
])
def test_incompatible_native_settings_fail_before_services(manager, old, new):
    brew, _, calls = manager
    brew.config.write_text(CONFIG.replace(old, new))
    with pytest.raises(native.Refusal):
        brew.start()
    assert calls == []


def test_shell_override_cannot_select_different_config_than_launchd(manager, monkeypatch):
    brew, _, calls = manager
    monkeypatch.setenv('UNITARES_NATIVE_ENV', '/another/native.env')
    with pytest.raises(native.Refusal, match='override'):
        brew.start()
    assert calls == []


def test_service_environment_override_requires_its_own_procedure(manager, monkeypatch, tmp_path):
    brew, _, calls = manager
    home = tmp_path / 'config'
    (home / 'services').mkdir(parents=True)
    (home / 'services/unitares.env').write_text('UNITARES_NATIVE_ENV=/another/native.env')
    monkeypatch.setenv('HOMEBREW_USER_CONFIG_HOME', str(home))
    with pytest.raises(native.Refusal, match='Custom Homebrew environment'):
        brew.start()
    assert calls == []


def test_start_orders_dependencies_schema_then_writers(manager, capsys):
    brew, _, calls = manager
    brew.start()
    assert calls == [
        ('services', 'start', 'postgresql@17'), ('ready', 'postgresql@17'),
        ('services', 'start', 'redis'), ('ready', 'redis'), ('schema',),
        ('services', 'start', 'unitares-lease-plane'), ('ready', 'unitares-lease-plane'),
        ('services', 'start', 'unitares'), ('ready', 'unitares'),
    ]
    assert 'Deep health: healthy' in capsys.readouterr().out


def test_start_plan_is_read_only(manager):
    brew, _, calls = manager
    before = brew.config.read_bytes()
    brew.start(check=True)
    assert calls == []
    assert brew.config.read_bytes() == before


def test_start_refuses_unfinished_native_update_journal(manager):
    brew, _, calls = manager
    directory = brew.prefix / 'var/unitares'
    directory.mkdir(parents=True, mode=0o700)
    journal = directory / 'native-update.json'
    journal.write_text(json.dumps({'stage': 'backed_up'}))
    journal.chmod(0o600)
    with pytest.raises(native.Refusal, match='update --resume'):
        brew.start()
    assert calls == []


@pytest.mark.parametrize('stage', ['complete', 'aborted'])
def test_start_allows_final_native_update_journal(manager, stage):
    brew, _, calls = manager
    directory = brew.prefix / 'var/unitares'
    directory.mkdir(parents=True, mode=0o700)
    journal = directory / 'native-update.json'
    journal.write_text(json.dumps({'stage': stage}))
    journal.chmod(0o600)
    brew.start()
    assert ('services', 'start', 'unitares') in calls


def test_start_reuses_running_services_without_restart(manager):
    brew, records, calls = manager
    for record in records.values():
        record['running'] = True
    brew.start()
    assert not any(call[0] == 'services' for call in calls)
    assert ('schema',) in calls


def test_schema_failure_never_starts_writers(manager, monkeypatch):
    brew, _, calls = manager
    def refuse():
        raise native.Refusal('schema is pending')
    monkeypatch.setattr(brew, 'check_schema', refuse)
    with pytest.raises(native.Refusal, match='pending'):
        brew.start()
    assert [call for call in calls if call[0] == 'services'] == [
        ('services', 'start', 'postgresql@17'), ('services', 'start', 'redis')]


def test_partial_start_failure_cleans_up_only_new_writers(manager, monkeypatch):
    brew, records, calls = manager
    records['postgresql@17']['running'] = True
    records['redis']['running'] = True
    records['unitares-lease-plane']['running'] = True
    original = brew.call
    def call(*args):
        if args == ('services', 'start', 'unitares'):
            calls.append(args)
            raise native.Refusal('start failed')
        return original(*args)
    monkeypatch.setattr(brew, 'call', call)
    with pytest.raises(native.Refusal, match='start failed'):
        brew.start()
    assert ('services', 'stop', 'unitares') in calls
    assert ('services', 'stop', 'unitares-lease-plane') not in calls
    assert records['unitares-lease-plane']['running']


def test_stop_leaves_shared_dependencies_running(manager):
    brew, records, calls = manager
    for record in records.values():
        record['running'] = True
    brew.config.unlink()  # A broken config must not make stop impossible.
    brew.stop()
    assert calls == [('services', 'stop', 'unitares'), ('services', 'stop', 'unitares-lease-plane')]
    assert records['postgresql@17']['running'] and records['redis']['running']


def test_stop_attempts_both_writers_even_when_first_fails(manager, monkeypatch):
    brew, records, calls = manager
    for name in native.WRITERS:
        records[name]['running'] = True
    original = brew.call
    def call(*args):
        if args == ('services', 'stop', 'unitares'):
            calls.append(args)
            raise native.Refusal('stop failed')
        return original(*args)
    monkeypatch.setattr(brew, 'call', call)
    with pytest.raises(native.Refusal, match='stop failed'):
        brew.stop()
    assert calls == [('services', 'stop', 'unitares'), ('services', 'stop', 'unitares-lease-plane')]


def test_service_lock_refuses_insecure_runtime_directory(manager):
    brew, _, _ = manager
    directory = brew.prefix / 'var/unitares'
    directory.mkdir(parents=True)
    directory.chmod(0o777)
    with pytest.raises(native.Refusal, match='private directory'):
        with brew.lock():
            pytest.fail('insecure lock acquired')


def test_foreign_listener_is_refused_before_start(manager, monkeypatch):
    brew, records, calls = manager
    monkeypatch.setattr(brew, 'check_ports', native.Homebrew.check_ports.__get__(brew))
    monkeypatch.setattr(native.socket, 'create_connection', lambda *a, **k: io.StringIO())
    monkeypatch.setattr(native, 'run', lambda *a, **k: SimpleNamespace(stdout='999\n'))
    records['postgresql@17'].update(running=True, pid=123)
    with pytest.raises(native.Refusal, match='occupied outside'):
        brew.start()
    assert calls == []


def test_schema_check_is_read_only_and_uses_installed_runtime(manager, monkeypatch):
    brew, _, _ = manager
    brew.configure()
    python = brew.prefix / 'opt/unitares/libexec/venv/bin/python'
    script = brew.app / 'scripts/dev/apply_migrations.py'
    for path in (python, script):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    script.write_text("""import os, subprocess, sys
assert sys.argv[1:] == ['--check', '--db-url', 'postgresql://probe@localhost:5432/governance']
assert os.environ['PGPASSWORD'] == 'p@ss:word'
# Exercise the checker's forwarding pattern in a nested subprocess too.
subprocess.run([sys.executable, '-c',
    'import os,sys; assert os.environ["PGPASSWORD"] not in str(sys.argv); assert sys.argv[1] == "postgresql://probe@localhost:5432/governance"',
    sys.argv[-1]], check=True)
""")
    brew.runtime_env['DB_POSTGRES_URL'] = 'postgresql://probe:p%40ss%3Aword@localhost:5432/governance'
    calls = []
    def execute(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.run([sys.executable, *args[1:]], env=kwargs['env'], capture_output=True)
    monkeypatch.setattr(native, 'run', execute)
    native.Homebrew.check_schema(brew)
    args, options = calls[0]
    assert args[:4] == [str(python), str(script), '--check', '--db-url']
    assert 'p%40ss%3Aword' not in ' '.join(args) and 'p@ss:word' not in ' '.join(args)
    assert options['env']['PGPASSWORD'] == 'p@ss:word'


@pytest.mark.parametrize('packaged,explicit', [(True, False), (False, True), (True, True)])
@pytest.mark.parametrize('flag_first', [True, False])
@pytest.mark.parametrize('action,options', [('start', ['--check']), ('stop', ['--check']), ('logs', ['--no-follow', '--tail', '2']), ('start', []), ('stop', []), ('logs', []), ('setup', []), ('setup', ['--apply', '--non-interactive'])])
def test_cli_selects_homebrew_package_or_explicit_option(tmp_path, packaged, explicit, flag_first, action, options):
    root = tmp_path / ('keg/libexec/app' if packaged else 'source')
    (root / 'scripts/install').mkdir(parents=True)
    cli = root / 'scripts/unitares'
    shutil.copy2(ROOT / 'scripts/unitares', cli)
    (root / 'scripts/install/homebrew_services.py').write_text('import json,sys; print(json.dumps(sys.argv[1:]))\n')
    if packaged:
        wrapper = tmp_path / 'keg/bin/unitares-server'
        wrapper.parent.mkdir()
        wrapper.write_text('#!/bin/sh\n')
        wrapper.chmod(0o755)
    selector = ['--homebrew'] if explicit else []
    args = [str(cli), action] + (selector + options if flag_first else options + selector)
    result = subprocess.run(args, capture_output=True, text=True, env=dict(os.environ, HOME=str(tmp_path)))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [action, *options]


@pytest.mark.parametrize('packaged,explicit', [(True, False), (False, True), (True, True)])
def test_cli_routes_native_update_to_the_homebrew_updater(tmp_path, packaged, explicit):
    root = tmp_path / ('keg/libexec/app' if packaged else 'source')
    (root / 'scripts/install').mkdir(parents=True)
    cli = root / 'scripts/unitares'
    shutil.copy2(ROOT / 'scripts/unitares', cli)
    (root / 'scripts/install/homebrew_update.py').write_text(
        'import json,sys; print(json.dumps(sys.argv[1:]))\n'
    )
    if packaged:
        wrapper = tmp_path / 'keg/bin/unitares-server'
        wrapper.parent.mkdir()
        wrapper.write_text('#!/bin/sh\n')
        wrapper.chmod(0o755)
    selector = ['--homebrew'] if explicit else []
    result = subprocess.run(
        [str(cli), 'update', *selector, '--check'],
        capture_output=True,
        text=True,
        env=dict(os.environ, HOME=str(tmp_path)),
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == ['--check']


@pytest.mark.parametrize('settings,expected', [
    ("UNITARES_MCP_BEARER_TOKENS=' ,native-first, native-rotated'\nUNITARES_HTTP_API_TOKEN=local-token\n", 'Bearer native-first'),
    ('UNITARES_HTTP_API_TOKEN=local-token\n', 'Bearer local-token'),
    ('', None),
])
def test_health_uses_service_credentials_without_logging_them(manager, monkeypatch, capsys, settings, expected):
    brew, _, _ = manager
    brew.config.write_text(CONFIG + settings)
    brew.env['UNITARES_MCP_BEARER_TOKENS'] = 'shell-only-token'
    brew.env['UNITARES_HTTP_API_TOKEN'] = 'shell-only-api-token'
    requests = []
    def authenticated(request, **kwargs):
        requests.append(request)
        assert request.full_url == 'http://127.0.0.1:8767/health/deep'
        assert request.get_header('Authorization') == expected
        return io.StringIO('{"status":"healthy"}')
    monkeypatch.setattr(native.urllib.request, 'build_opener', lambda *args: SimpleNamespace(open=authenticated))
    brew.start()
    assert len(requests) == 1
    output = capsys.readouterr()
    for secret in ('native-first', 'native-rotated', 'local-token', 'shell-only'):
        assert secret not in output.out + output.err


def test_invalid_health_payload_times_out_and_cleans_new_writers(manager, monkeypatch):
    brew, records, calls = manager
    ticks = iter((0, 0, 2))
    monkeypatch.setattr(native.time, 'monotonic', lambda: next(ticks))
    monkeypatch.setattr(native.time, 'sleep', lambda _: None)
    monkeypatch.setattr(native.urllib.request, 'build_opener', lambda *args: SimpleNamespace(open=lambda *a, **k: io.StringIO('[]')))
    with pytest.raises(native.Refusal, match='deep health'):
        brew.start(timeout=1)
    assert not records['unitares']['running'] and not records['unitares-lease-plane']['running']
    assert calls[-2:] == [('services', 'stop', 'unitares'), ('services', 'stop', 'unitares-lease-plane')]


def test_setup_dry_run_does_not_create_config_or_lock(manager, monkeypatch, capsys):
    brew, _, calls = manager
    brew.config.unlink()
    monkeypatch.setattr(native.getpass, 'getpass', lambda _: pytest.fail('dry run prompted'))
    brew.setup()
    assert not brew.config.exists()
    assert not (brew.prefix / 'var').exists()
    assert calls == []
    assert 'Plan:' in capsys.readouterr().out


def test_setup_creates_private_roundtrippable_shared_config(manager, monkeypatch, capsys):
    brew, _, calls = manager
    brew.config.unlink()
    url = 'postgresql://probe:p%40ss%3Aword%27%24@localhost:5432/selected'
    monkeypatch.setenv('DB_POSTGRES_URL', url)
    brew.env['UNITARES_MODEL_BASE_URL'] = 'http://inherited.example'
    brew.setup(apply=True, non_interactive=True)
    config = native.read_config(brew.config)
    assert config['DB_POSTGRES_URL'] == config['UNITARES_LEASE_PLANE_DATABASE_URL'] == url
    assert config['REDIS_URL'] == ''
    assert config['REDIS_ENABLED'] == ''
    assert len(config['LEASE_PLANE_BEARER_TOKEN']) >= 40
    assert config['UNITARES_MODEL_BASE_URL'] == config['UNITARES_MODEL_ID'] == config['UNITARES_RESIDENTS'] == ''
    assert brew.config.stat().st_mode & 0o777 == 0o600
    # The formula shell-sources the file; verify actual shell interpretation too.
    result = subprocess.run(['/bin/sh', '-c', 'set -a; . "$1"; exec "$2" -c \'import json,os; print(json.dumps(dict(os.environ)))\'', 'sh', str(brew.config), sys.executable], capture_output=True, text=True)
    assert result.returncode == 0
    sourced = json.loads(result.stdout)
    assert all(sourced[key] == value for key, value in config.items())
    before = brew.config.read_bytes()
    monkeypatch.setenv('DB_POSTGRES_URL', 'ignored-invalid-shell-url')
    brew.setup(apply=True)
    assert brew.config.read_bytes() == before
    assert calls == []
    output = capsys.readouterr().out
    assert url not in output and config['LEASE_PLANE_BEARER_TOKEN'] not in output
    assert 'unknown' in output and 'empty at inspection' not in output
    assert str(ROOT / 'docs/install/HOMEBREW_SETUP.md') in output
    assert str(brew.app / 'docs/install/HOMEBREW_SETUP.md') not in output


@pytest.mark.parametrize('kind', ['invalid', 'symlink', 'dangling', 'world-readable'])
def test_setup_preserves_invalid_existing_configuration(manager, kind):
    brew, _, calls = manager
    if kind == 'invalid':
        brew.config.write_text('DB_POSTGRES_URL=$(touch /never)\n')
    elif kind in ('symlink', 'dangling'):
        target = brew.config.with_suffix('.other')
        if kind == 'symlink':
            brew.config.rename(target)
        else:
            brew.config.unlink()
        brew.config.symlink_to(target)
    else:
        brew.config.chmod(0o644)
    before = brew.config.lstat()
    payload = os.readlink(brew.config) if brew.config.is_symlink() else brew.config.read_bytes()
    with pytest.raises(native.Refusal):
        brew.setup(apply=True)
    after = brew.config.lstat()
    # A read-only inspection can update atime on Linux; content/identity/mode cannot change.
    assert (after.st_ino, after.st_mode, after.st_mtime_ns) == (before.st_ino, before.st_mode, before.st_mtime_ns)
    assert (os.readlink(brew.config) if brew.config.is_symlink() else brew.config.read_bytes()) == payload
    assert calls == []


def test_setup_racing_file_is_never_replaced(manager, monkeypatch):
    brew, _, _ = manager
    brew.config.unlink()
    monkeypatch.setenv('DB_POSTGRES_URL', 'postgresql://probe:secret@localhost:5432/selected')
    link = os.link
    def race(source, target):
        target.write_text('other creator\n')
        return link(source, target)
    monkeypatch.setattr(native.os, 'link', race)
    with pytest.raises(FileExistsError):
        brew.setup(apply=True)
    assert brew.config.read_text() == 'other creator\n'
    assert list(brew.config.parent.glob('.native-*')) == []


@pytest.mark.parametrize('url', ['', 'postgresql://probe@localhost/db', 'postgresql://probe:secret@elsewhere/db', 'postgresql://probe:raw secret@localhost/db', 'postgresql://probe:$(secret)@localhost/db'])
def test_setup_refuses_missing_or_unsafe_database_url(manager, monkeypatch, url):
    brew, _, calls = manager
    brew.config.unlink()
    monkeypatch.setenv('DB_POSTGRES_URL', url)
    with pytest.raises(native.Refusal) as error:
        brew.setup(apply=True, non_interactive=True)
    assert 'secret' not in str(error.value)
    assert not brew.config.exists()
    assert calls == []


def test_setup_foreign_listener_prevents_configuration_creation(manager, monkeypatch):
    brew, records, _ = manager
    brew.config.unlink()
    monkeypatch.setattr(brew, 'check_ports', native.Homebrew.check_ports.__get__(brew))
    monkeypatch.setattr(native.socket, 'create_connection', lambda *a, **k: io.StringIO())
    monkeypatch.setattr(native, 'run', lambda *a, **k: SimpleNamespace(stdout='999\n'))
    records['postgresql@17'].update(running=True, pid=123)
    with pytest.raises(native.Refusal, match='occupied outside'):
        brew.setup(apply=True)
    assert not brew.config.exists()


@pytest.mark.parametrize('inspection,schema,expected', [
    ('f', True, 'freshness are not established'),
    ('t', True, 'schema verified'),
    ('t', False, 'existing registry, schema not verified'),
    ('', True, 'unknown'),
])
def test_setup_database_readiness_is_read_only_and_redacted(manager, monkeypatch, capsys, inspection, schema, expected):
    brew, records, calls = manager
    records['postgresql@17']['running'] = True
    brew.env['PGHOSTADDR'] = '203.0.113.1'
    probes = []
    def probe(args, **kwargs):
        probes.append(args)
        assert kwargs['env']['PGPASSWORD'] == 'private'
        assert 'PGHOSTADDR' not in kwargs['env']
        assert ':private@' not in repr(args)
        assert kwargs['env']['DB_POSTGRES_URL'] == 'postgresql://probe@localhost:5432/governance'
        return SimpleNamespace(returncode=0 if inspection else 1, stdout=inspection, stderr='private error')
    monkeypatch.setattr(native, 'run', probe)
    if not schema:
        def refuse():
            raise native.Refusal('private database detail')
        monkeypatch.setattr(brew, 'check_schema', refuse)
    before = brew.config.read_bytes()
    brew.setup()
    assert brew.config.read_bytes() == before
    assert len(probes) == 1 and '-X' in probes[0]
    assert calls == ([('schema',)] if inspection == 't' and schema else [])
    output = capsys.readouterr().out
    assert expected in output and 'private error' not in output and 'private database detail' not in output


def test_setup_refuses_custom_service_environment_before_writing(manager, monkeypatch, tmp_path):
    brew, _, _ = manager
    brew.config.unlink()
    home = tmp_path / 'custom'
    (home / 'services').mkdir(parents=True)
    (home / 'services/unitares.env').write_text('UNITARES_NATIVE_ENV=/another/file')
    monkeypatch.setenv('HOMEBREW_USER_CONFIG_HOME', str(home))
    with pytest.raises(native.Refusal, match='Custom Homebrew environment'):
        brew.setup(apply=True)
    assert not brew.config.exists()


def test_start_succeeds_without_redis_configured_or_installed(manager, capsys):
    brew, records, calls = manager
    # Remove redis-server binary and omit REDIS_URL from native.env.
    redis_bin = brew.prefix / 'opt/redis/bin/redis-server'
    redis_bin.unlink()
    no_redis_config = '\n'.join(
        line for line in CONFIG.splitlines() if not line.startswith('REDIS_URL=')
    ) + '\n'
    brew.config.write_text(no_redis_config)
    records.pop('redis', None)

    brew.start()
    assert calls == [
        ('services', 'start', 'postgresql@17'), ('ready', 'postgresql@17'),
        ('schema',),
        ('services', 'start', 'unitares-lease-plane'), ('ready', 'unitares-lease-plane'),
        ('services', 'start', 'unitares'), ('ready', 'unitares'),
    ]
    assert 'Deep health: healthy' in capsys.readouterr().out


def test_configure_honors_explicit_redis_enabled_without_redis_url(manager):
    brew, _, _ = manager
    config_only_enabled = '\n'.join(
        line for line in CONFIG.splitlines() if not line.startswith('REDIS_URL=')
    ) + '\nREDIS_ENABLED=1\n'
    brew.config.write_text(config_only_enabled)
    brew.configure()
    assert brew.redis_configured is True
    assert brew.active_services == native.SERVICES
    assert brew.ports['redis'] == 6379

    config_explicit_off = CONFIG + 'REDIS_ENABLED=0\n'
    brew.config.write_text(config_explicit_off)
    brew.configure()
    assert brew.redis_configured is False
    assert brew.active_services == native.REQUIRED_SERVICES
    assert 'redis' not in brew.ports


def test_freshly_provisioned_native_env_enables_redis_when_redis_url_added(manager, monkeypatch):
    """Round-28 Claude [P2] #3: freshly provisioned native.env writes empty
    REDIS_ENABLED='' (not '0') so setting REDIS_URL=redis://127.0.0.1:6379/0
    actually enables optional Redis and starts the Homebrew redis service."""
    brew, _, calls = manager
    brew.config.unlink()
    monkeypatch.setenv('DB_POSTGRES_URL', 'postgresql://probe:secret@localhost:5432/selected')
    brew.setup(apply=True, non_interactive=True)

    # Default fresh config keeps Redis off.
    brew.configure()
    assert brew.redis_configured is False
    assert brew.active_services == native.REQUIRED_SERVICES

    # Operator edits only REDIS_URL in the generated native.env (leaving REDIS_ENABLED='' intact).
    raw = brew.config.read_text(encoding='utf-8')
    assert "REDIS_ENABLED=''" in raw
    updated = raw.replace("REDIS_URL=''", "REDIS_URL='redis://127.0.0.1:6379/0'")
    assert updated != raw
    brew.config.write_text(updated, encoding='utf-8')
    brew.config.chmod(0o600)

    brew.configure()
    assert brew.redis_configured is True
    assert brew.active_services == native.SERVICES
    assert brew.ports['redis'] == 6379

    brew.start()
    assert ('services', 'start', 'redis') in calls
    assert ('ready', 'redis') in calls


def test_start_refuses_unreconciled_redis_and_allows_reconciled_or_rollback(manager, monkeypatch):
    """Round-37 Claude [P2] #1: when Redis is configured and APPLY=1, Homebrew.start()
    requires core.runtime_state session_primary_mode='postgres_reconciled' before
    starting writers; skips psql check when APPLY=0 or Redis is unconfigured."""
    brew, records, calls = manager
    psql_calls = []

    def _reset_records():
        for rec in records.values():
            rec["running"] = False

    def _fake_run(args, **kwargs):
        psql_calls.append(args)
        rc = state.get("rc", 0)
        return SimpleNamespace(returncode=rc, stdout=state["marker"] + "\n", stderr="" if rc == 0 else "pg error")

    state = {"marker": "absent", "rc": 0}
    monkeypatch.setattr(native, "run", _fake_run)
    monkeypatch.setattr(
        brew,
        "check_redis_reconciled",
        native.Homebrew.check_redis_reconciled.__get__(brew, native.Homebrew),
    )
    monkeypatch.setattr(
        brew,
        "clear_redis_reconciled",
        native.Homebrew.clear_redis_reconciled.__get__(brew, native.Homebrew),
    )

    # 1. Unreconciled PG with Redis configured -> refuses BEFORE starting writers!
    with pytest.raises(native.Refusal, match="not been reconciled"):
        brew.start()
    assert not any(c[0] == "services" and c[2] in native.WRITERS for c in calls)
    assert len(psql_calls) == 1

    # 2. Reconciled PG with Redis configured -> starts writers cleanly!
    _reset_records()
    calls.clear()
    psql_calls.clear()
    state["marker"] = "postgres_reconciled"
    brew.start()
    assert ('services', 'start', 'unitares') in calls
    assert len(psql_calls) == 1

    # 3. APPLY=0 rollback -> clears core.runtime_state marker BEFORE starting writers,
    #    and fails closed (Refusal) if psql clear fails!
    _reset_records()
    calls.clear()
    psql_calls.clear()
    state["marker"] = "postgres_reconciled"
    state["rc"] = 1
    brew.config.write_text(CONFIG + "UNITARES_SESSION_MIRROR_APPLY=0\n")
    with pytest.raises(native.Refusal, match="Could not clear PostgreSQL core.runtime_state"):
        brew.start()
    assert not any(c[0] == "services" and c[2] in native.WRITERS for c in calls)
    assert len(psql_calls) == 1
    assert "DELETE FROM core.runtime_state" in psql_calls[0][-1]

    _reset_records()
    calls.clear()
    psql_calls.clear()
    state["rc"] = 0
    brew.start()
    assert ('services', 'start', 'unitares') in calls
    assert len(psql_calls) == 1
    assert "DELETE FROM core.runtime_state" in psql_calls[0][-1]

    # 4. No Redis configured -> skips psql reconciliation check completely!
    _reset_records()
    calls.clear()
    psql_calls.clear()
    no_redis_cfg = "\n".join(line for line in CONFIG.splitlines() if not line.startswith("REDIS_")) + "\n"
    brew.config.write_text(no_redis_cfg)
    brew.start()
    assert ('services', 'start', 'unitares') in calls
    assert psql_calls == []


def test_configure_refuses_redis_sentinel_hosts_unless_explicitly_disabled(manager):
    """Round-38 Codex [P1]: Homebrew.configure() must treat REDIS_SENTINEL_HOSTS
    as configuring Redis (matching runtime is_redis_enabled()) and refuse it
    because Homebrew service control manages a local Redis endpoint only, while
    explicit REDIS_ENABLED=0 disables Redis cleanly."""
    brew, _, _ = manager
    base_no_redis = "\n".join(
        line for line in CONFIG.splitlines() if not line.startswith("REDIS_")
    ) + "\n"

    # 1. REDIS_SENTINEL_HOSTS alone (REDIS_URL/REDIS_ENABLED unset) -> Refusal!
    brew.config.write_text(base_no_redis + "REDIS_SENTINEL_HOSTS=sentinel1:26379\n")
    with pytest.raises(native.Refusal, match="REDIS_SENTINEL_HOSTS"):
        brew.configure()

    # 2. REDIS_SENTINEL_HOSTS + REDIS_ENABLED=1 -> Refusal!
    brew.config.write_text(
        base_no_redis + "REDIS_SENTINEL_HOSTS=sentinel1:26379\nREDIS_ENABLED=1\n"
    )
    with pytest.raises(native.Refusal, match="REDIS_SENTINEL_HOSTS"):
        brew.configure()

    # 3. REDIS_SENTINEL_HOSTS + REDIS_ENABLED=0 -> explicitly disabled, passes cleanly!
    brew.config.write_text(
        base_no_redis + "REDIS_SENTINEL_HOSTS=sentinel1:26379\nREDIS_ENABLED=0\n"
    )
    brew.configure()
    assert brew.redis_configured is False
    assert brew.active_services == native.REQUIRED_SERVICES


@pytest.mark.parametrize('apply_val', ['0', 'false', 'no', 'off'])
def test_configure_refuses_apply_zero_without_redis(manager, apply_val):
    """Round-52 Codex [P2] #1: Homebrew.configure() / start() must fail closed
    when native.env sets UNITARES_SESSION_MIRROR_APPLY=0 (Redis-primary rollback)
    without Redis configured (either REDIS_URL omitted or REDIS_ENABLED=0), and
    must ignore stray shell UNITARES_SESSION_MIRROR_APPLY overrides."""
    brew, _, calls = manager
    base_no_redis = "\n".join(
        line for line in CONFIG.splitlines() if not line.startswith("REDIS_")
    ) + "\n"

    # 1. APPLY=0 with no REDIS_URL -> Refusal before starting any service!
    brew.config.write_text(base_no_redis + f"UNITARES_SESSION_MIRROR_APPLY={apply_val}\n")
    with pytest.raises(native.Refusal, match="UNITARES_SESSION_MIRROR_APPLY=0"):
        brew.start()
    assert calls == []

    # 2. APPLY=0 with REDIS_URL set but REDIS_ENABLED=0 -> Refusal!
    brew.config.write_text(CONFIG + f"REDIS_ENABLED=0\nUNITARES_SESSION_MIRROR_APPLY={apply_val}\n")
    with pytest.raises(native.Refusal, match="UNITARES_SESSION_MIRROR_APPLY=0"):
        brew.configure()

    # 3. APPLY=0 with Redis configured -> succeeds and marks rollback active.
    brew.config.write_text(CONFIG + f"UNITARES_SESSION_MIRROR_APPLY={apply_val}\n")
    brew.configure()
    assert brew.redis_configured is True
    assert brew._session_mirror_apply_disabled() is True

    # 4. Stray shell UNITARES_SESSION_MIRROR_APPLY=0 cannot override native.env!
    brew.env = dict(brew.env, UNITARES_SESSION_MIRROR_APPLY=apply_val)
    brew.config.write_text(base_no_redis)
    brew.configure()
    assert brew.redis_configured is False
    assert brew._session_mirror_apply_disabled() is False
