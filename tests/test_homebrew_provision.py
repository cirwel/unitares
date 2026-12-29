"""First-run safety and interruption tests; no shared service or database writes."""
import copy
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.install import homebrew_provision as provision
from scripts.install import homebrew_services as native


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def installation(tmp_path, monkeypatch):
    brew = native.Homebrew.__new__(native.Homebrew)
    brew.prefix = tmp_path / 'brew'
    brew.app = ROOT
    brew.config = brew.prefix / 'etc/unitares/native.env'
    brew.env = {'PATH': '/usr/bin:/bin', 'PGHOSTADDR': 'foreign', 'PGSERVICE': 'foreign'}
    python = brew.prefix / 'opt/unitares/libexec/venv/bin/python'
    python.parent.mkdir(parents=True)
    python.touch()
    calls = []
    monkeypatch.delenv('DB_POSTGRES_URL', raising=False)
    monkeypatch.setattr(brew, 'check_installation', lambda: None)
    monkeypatch.setattr(brew, 'check_schema', lambda: calls.append('schema-check'))
    records = {name: {'running': name not in native.WRITERS} for name in native.SERVICES}
    db = dict(cluster='1234', version=170011, extensions={'pgcrypto': '1.3', 'pg_trgm': '1.6'}, role=None, database=None)
    fault = {'sql': None, 'after': False, 'bootstrap': None}

    class FixtureProvisioner(provision.NativeProvisioner):
        def bind_redis(self):
            pass

        def preflight(self):
            return records

        def snapshot(self):
            return copy.deepcopy(db)

        def sql(self, sql, **kwargs):
            kind = ('role' if 'CREATE ROLE' in sql else
                    'database' if 'CREATE DATABASE' in sql else
                    'marker' if 'COMMENT ON DATABASE' in sql else
                    'extensions' if 'CREATE EXTENSION' in sql else 'probe')
            calls.append(kind)
            if fault['sql'] == kind and not fault['after']:
                fault['sql'] = None
                raise native.Refusal('injected before mutation')
            if kind == 'role':
                from urllib.parse import urlsplit
                assert urlsplit(self.state['config']['DB_POSTGRES_URL']).password not in sql
                assert 'PASSWORD \'SCRAM-SHA-256$' in sql
                db['role'] = {'safe': True, 'marker': self.marker + ':role'}
            elif kind == 'database':
                db['database'] = {'owner': 'unitares', 'marker': None}
            elif kind == 'marker':
                db['database']['marker'] = self.marker + ':prepared'
            if fault['sql'] == kind:
                fault['sql'] = None
                raise native.Refusal('injected after mutation')
            return '2\n1' if kind == 'probe' else ''

    def run(args, *, env, timeout):
        assert 'PGHOSTADDR' not in env and 'PGSERVICE' not in env
        assert env['PGPASSWORD'] not in ' '.join(args)
        assert '--install-id' in args
        calls.append('bootstrap')
        if fault['bootstrap'] == 'before':
            fault['bootstrap'] = None
            raise native.Refusal('injected before bootstrap')
        install_id = args[args.index('--install-id') + 1]
        db['database']['marker'] = f'unitares-install:{install_id}:bootstrapping'
        if fault['bootstrap'] == 'during':
            fault['bootstrap'] = None
            return SimpleNamespace(returncode=1)
        db['database']['marker'] = f'unitares-install:{install_id}:bootstrapped'
        if fault['bootstrap'] == 'after':
            fault['bootstrap'] = None
            raise native.Refusal('injected after bootstrap')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(provision, 'run', run)
    return SimpleNamespace(brew=brew, new=lambda: FixtureProvisioner(brew), db=db,
                           calls=calls, fault=fault, records=records)


def test_dry_run_is_read_only(installation):
    i = installation
    i.new().setup()
    assert not i.calls
    assert not i.brew.config.exists()
    assert not (i.brew.prefix / 'var/unitares').exists()


@pytest.mark.parametrize('password', ['', 'non ascii é', 'has space', "quote'"])
def test_scram_refuses_passwords_outside_generated_alphabet(password):
    with pytest.raises(native.Refusal, match='URL-safe'):
        provision.scram_verifier(password)


@pytest.mark.parametrize('occupied', ['role', 'database'])
def test_foreign_or_partial_state_is_never_adopted(installation, occupied):
    i = installation
    i.db[occupied] = {'foreign': True}
    with pytest.raises(native.Refusal, match='already exists'):
        i.new().setup(apply=True)
    assert not i.calls
    assert not i.brew.config.exists()


def test_provisioning_publishes_once_and_repeated_apply_preserves_credentials(installation):
    i = installation
    i.new().setup(apply=True)
    config = i.brew.config.read_bytes()
    journal = provision.read_journal(i.new().path)
    assert journal['stage'] == 'complete'
    assert i.brew.config.stat().st_mode & 0o777 == 0o600
    assert i.new().path.stat().st_mode & 0o777 == 0o600
    assert native.read_config(i.brew.config) == journal['config']
    assert 'SUPERUSER' not in config.decode()
    calls = i.calls.copy()
    i.new().setup(apply=True)
    assert i.calls == calls
    assert i.brew.config.read_bytes() == config


@pytest.mark.parametrize('kind,after,safe', [
    ('role', False, True), ('role', True, True),
    ('database', False, True), ('database', True, False),
    ('marker', False, False), ('marker', True, True),
    ('extensions', False, True), ('extensions', True, True),
    ('probe', False, True), ('probe', True, True),
])
def test_resume_at_database_mutation_boundaries(installation, kind, after, safe):
    i = installation
    i.fault.update(sql=kind, after=after)
    with pytest.raises(native.Refusal, match='injected'):
        i.new().setup(apply=True)
    before = provision.read_journal(i.new().path)
    with pytest.raises(native.Refusal, match='unfinished'):
        i.brew.check_setup_barrier()
    with pytest.raises(native.Refusal, match='--resume'):
        i.new().setup(apply=True)
    if safe:
        i.new().setup(apply=True, resume=True)
        assert provision.read_journal(i.new().path)['stage'] == 'complete'
        assert native.read_config(i.brew.config) == before['config']
    else:
        preserved = copy.deepcopy(i.db)
        with pytest.raises(native.Refusal, match='unmarked'):
            i.new().setup(apply=True, resume=True)
        assert i.db == preserved
        assert not i.brew.config.exists()


@pytest.mark.parametrize('when', ['before', 'during', 'after'])
def test_bootstrap_interruption_never_replays_uncertain_ddl(installation, when):
    i = installation
    i.fault['bootstrap'] = when
    with pytest.raises(native.Refusal):
        i.new().setup(apply=True)
    if when == 'during':
        with pytest.raises(native.Refusal, match='interrupted after DDL'):
            i.new().setup(apply=True, resume=True)
    else:
        i.new().setup(apply=True, resume=True)
    assert i.calls.count('bootstrap') == (2 if when == 'before' else 1)


@pytest.mark.parametrize('after', [False, True])
def test_config_publication_interruption_preserves_credentials(installation, monkeypatch, after):
    i = installation
    publish = i.brew.write_configuration
    def interrupted(config):
        if after:
            publish(config)
        raise OSError('injected publication interruption')
    monkeypatch.setattr(i.brew, 'write_configuration', interrupted)
    with pytest.raises(OSError):
        i.new().setup(apply=True)
    config = provision.read_journal(i.new().path)['config']
    monkeypatch.setattr(i.brew, 'write_configuration', publish)
    i.new().setup(apply=True, resume=True)
    assert native.read_config(i.brew.config) == config
    assert i.calls.count('bootstrap') == 1


def test_redis_changed_during_bootstrap_blocks_configuration_publication(installation, monkeypatch):
    i = installation
    i.brew.env['REDIS_ENABLED'] = '1'
    calls = []
    def bind(self):
        calls.append('binding')
        if 'bootstrap' in i.calls:
            raise native.Refusal('foreign key arrived during bootstrap')
    monkeypatch.setattr(type(i.new()), 'bind_redis', bind)
    with pytest.raises(native.Refusal, match='foreign key'):
        i.new().setup(apply=True)
    assert len(calls) == 2
    assert not i.brew.config.exists()
    assert provision.read_journal(i.new().path)['stage'] == 'bootstrapped'


def test_directory_sync_failure_keeps_journal_incomplete_and_resume_syncs_again(installation, monkeypatch):
    i = installation
    sync = i.brew.sync_configuration
    calls = []
    def interrupted():
        calls.append('sync')
        raise OSError('directory sync failed')
    monkeypatch.setattr(i.brew, 'sync_configuration', interrupted)
    with pytest.raises(OSError, match='directory sync failed'):
        i.new().setup(apply=True)
    assert i.brew.config.exists()
    assert provision.read_journal(i.new().path)['stage'] == 'bootstrapped'
    def resumed_sync():
        calls.append('sync')
        sync()
    monkeypatch.setattr(i.brew, 'sync_configuration', resumed_sync)
    i.new().setup(apply=True, resume=True)
    assert calls == ['sync', 'sync']
    assert provision.read_journal(i.new().path)['stage'] == 'complete'
    assert i.calls.count('bootstrap') == 1


def test_journal_parent_sync_failure_prevents_database_mutations(installation, monkeypatch):
    i = installation
    sync = os.fsync
    parent = i.new().directory.parent
    def fail_parent(fd):
        if parent.exists() and os.fstat(fd).st_ino == parent.stat().st_ino:
            raise OSError('journal parent sync failed')
        sync(fd)
    monkeypatch.setattr(provision.os, 'fsync', fail_parent)
    with pytest.raises(OSError, match='journal parent sync failed'):
        i.new().setup(apply=True)
    assert not i.calls
    assert not i.db['role'] and not i.db['database']
    monkeypatch.setattr(provision.os, 'fsync', sync)
    i.new().setup(apply=True, resume=True)
    assert provision.read_journal(i.new().path)['stage'] == 'complete'


@pytest.mark.parametrize('change', ['cluster', 'privileges', 'config', 'files', 'extensions'])
def test_resume_refuses_changed_evidence(installation, change, monkeypatch):
    i = installation
    i.fault['sql'] = 'extensions'
    with pytest.raises(native.Refusal):
        i.new().setup(apply=True)
    if change == 'cluster':
        i.db['cluster'] = 'different'
    elif change == 'privileges':
        i.db['role']['safe'] = False
    elif change == 'config':
        i.brew.config.parent.mkdir(parents=True)
        i.brew.config.write_text('DB_POSTGRES_URL=foreign\n')
        i.brew.config.chmod(0o600)
    elif change == 'extensions':
        i.db['extensions']['pgcrypto'] = 'different'
    else:
        monkeypatch.setattr(provision.NativeProvisioner, 'source_hash', lambda self: 'changed')
    calls = i.calls.copy()
    with pytest.raises(native.Refusal):
        i.new().setup(apply=True, resume=True)
    assert i.calls == calls


@pytest.mark.parametrize('kind', ['symlink', 'mode', 'corrupt'])
def test_untrusted_journal_blocks_writers(installation, kind):
    i = installation
    i.fault['sql'] = 'role'
    with pytest.raises(native.Refusal):
        i.new().setup(apply=True)
    path = i.new().path
    if kind == 'symlink':
        moved = path.with_suffix('.saved')
        path.rename(moved)
        path.symlink_to(moved)
    elif kind == 'mode':
        path.chmod(0o644)
    else:
        path.write_text('{}')
    with pytest.raises(native.Refusal):
        i.brew.check_setup_barrier()


@pytest.mark.parametrize('value', ['foreign', ''])
def test_existing_config_is_not_adopted_even_when_empty(installation, value):
    i = installation
    i.brew.config.parent.mkdir(parents=True)
    i.brew.config.write_text(value)
    with pytest.raises(native.Refusal, match='existing native.env'):
        i.new().setup(apply=True)
    assert i.brew.config.read_text() == value


def test_sql_redacts_credentials_and_rechecks_cluster_on_mutating_connection(installation, monkeypatch):
    i = installation
    i.new().setup(apply=True)
    p = provision.NativeProvisioner(i.brew)
    p.state = provision.read_journal(p.path)
    seen = []
    def execute(args, **kwargs):
        seen.append((args, kwargs))
        return SimpleNamespace(returncode=1, stdout='', stderr='sensitive diagnostic')
    monkeypatch.setattr(provision.subprocess, 'run', execute)
    with pytest.raises(native.Refusal) as error:
        p.sql('CREATE DATABASE example;')
    assert 'sensitive diagnostic' not in str(error.value)
    assert 'pg_control_system' in seen[0][1]['input']
    assert 'PGHOSTADDR' not in seen[0][1]['env']
    with pytest.raises(native.Refusal):
        p.sql('SELECT 1', database='unitares', application=True)
    assert seen[1][1]['env']['PGPASSWORD'] not in ' '.join(seen[1][0])


@pytest.mark.parametrize(('problem', 'expected_match'), [
    ('writer', 'Stop both native writers'),
    ('postgres-command', 'PostgreSQL has a custom service command'),
    ('redis-command', 'Redis has a custom service command'),
    ('process', 'PostgreSQL service process does not match'),
    ('docker', 'Docker postgres-age is active'),
    ('docker-compose-name', 'Docker postgres-age is active'),
    ('docker-unreadable', 'Cannot inspect Docker containers'),
    ('redis-data', 'Redis database 0 is nonempty or unreadable'),
    ('redis-unreadable', 'Redis database 0 is nonempty or unreadable'),
    ('port', 'foreign listener'),
])
def test_preflight_refuses_conflicts_before_any_mutation(installation, monkeypatch, problem, expected_match):
    i = installation
    if problem.startswith('redis-'):
        i.brew.env['REDIS_ENABLED'] = '1'
    p = provision.NativeProvisioner(i.brew)
    records = {name: {'running': name not in native.WRITERS, 'pid': 123} for name in native.SERVICES}
    for name in native.WRITERS:
        binary = 'unitares-server' if name == 'unitares' else name
        records[name]['command'] = str(i.brew.prefix / 'opt' / name / 'bin' / binary)
    postgres = str(i.brew.prefix / 'opt/postgresql@17/bin/postgres')
    records['postgresql@17']['command'] = f'LC_ALL="en_US.UTF-8" {postgres} -D {i.brew.prefix}/var/postgresql@17'
    records['redis']['command'] = f'{i.brew.prefix}/opt/redis/bin/redis-server {i.brew.prefix}/etc/redis.conf'
    monkeypatch.setattr(i.brew, 'info', lambda: records)
    def ports(records):
        if problem == 'port':
            raise native.Refusal('foreign listener')
    monkeypatch.setattr(i.brew, 'check_ports', ports)
    monkeypatch.setattr(provision.shutil, 'which', lambda *a, **kw: '/bin/docker' if problem.startswith('docker') else None)
    def run(args, **kwargs):
        if args[0] == 'ps':
            return SimpleNamespace(returncode=0, stdout='/foreign/postgres' if problem == 'process' else postgres)
        if args[0] == 'docker':
            container = 'unitares-postgres-age\n' if problem == 'docker-compose-name' else 'postgres-age\n'
            return SimpleNamespace(returncode=1 if problem == 'docker-unreadable' else 0, stdout=container)
        redis_out = '7' if problem == 'redis-data' else ('NOAUTH' if problem == 'redis-unreadable' else '0')
        return SimpleNamespace(returncode=0, stdout=redis_out)
    monkeypatch.setattr(provision, 'run', run)
    if problem == 'writer':
        records['unitares']['running'] = True
    elif problem == 'postgres-command':
        records['postgresql@17']['command'] += ' -p 6432'
    elif problem == 'redis-command':
        records['redis']['command'] = 'custom'
    with pytest.raises(native.Refusal, match=expected_match):
        p.preflight()
    assert not p.path.exists()
    assert not i.brew.config.exists()


@pytest.mark.parametrize('answer', ['0', 'NOAUTH Authentication required.'])
def test_atomic_redis_claim_refuses_foreign_or_unreadable_state(installation, monkeypatch, answer):
    p = provision.NativeProvisioner(installation.brew)
    p.state = {'install_id': 'fixture'}
    calls = []
    def redis(*args):
        calls.append(args)
        return answer
    monkeypatch.setattr(p, 'redis', redis)
    with pytest.raises(native.Refusal, match='Redis changed'):
        p.bind_redis()
    assert len(calls) == 1
    assert calls[0][0] == 'EVAL'
    assert 'DBSIZE' in calls[0][1]
    assert not any(word in calls[0][1] for word in ('FLUSH', 'DEL'))


def test_provisioning_succeeds_without_optional_redis_service(installation, monkeypatch):
    """Redis is opt-in: provisioning must preflight and complete cleanly when
    brew services reports no redis service."""
    i = installation
    i.records.pop('redis', None)

    def forbid_redis(self, *args):
        raise AssertionError(f'redis CLI must not be invoked when redis is absent: {args}')

    def forbid_bind(self):
        raise AssertionError('bind_redis must not be called when redis is absent')

    monkeypatch.setattr(type(i.new()), 'redis', forbid_redis)
    monkeypatch.setattr(type(i.new()), 'bind_redis', forbid_bind)

    i.new().setup(apply=True)
    journal = provision.read_journal(i.new().path)
    assert journal['stage'] == 'complete'
    assert native.read_config(i.brew.config) == journal['config']


def test_preflight_succeeds_without_redis_record(installation, monkeypatch):
    i = installation
    p = provision.NativeProvisioner(i.brew)
    records = {name: {'running': name not in native.WRITERS, 'pid': 123} for name in native.REQUIRED_SERVICES}
    for name in native.WRITERS:
        binary = 'unitares-server' if name == 'unitares' else name
        records[name]['command'] = str(i.brew.prefix / 'opt' / name / 'bin' / binary)
    postgres = str(i.brew.prefix / 'opt/postgresql@17/bin/postgres')
    records['postgresql@17']['command'] = f'LC_ALL="en_US.UTF-8" {postgres} -D {i.brew.prefix}/var/postgresql@17'
    monkeypatch.setattr(i.brew, 'info', lambda: records)
    monkeypatch.setattr(i.brew, 'check_ports', lambda recs: None)
    monkeypatch.setattr(provision.shutil, 'which', lambda *a, **kw: None)
    monkeypatch.setattr(
        provision, 'run', lambda args, **kw: SimpleNamespace(returncode=0, stdout=postgres)
    )

    out = p.preflight()
    assert out is records
    assert 'redis' not in i.brew.ports


def test_unrelated_nonempty_homebrew_redis_does_not_block_default_provisioning(installation, monkeypatch):
    """Claude #6: When Redis is disabled (default), an unrelated Homebrew redis
    service running with nonempty db 0 or custom command must not block
    preflight or provisioning."""
    i = installation
    p = provision.NativeProvisioner(i.brew)
    records = {name: {'running': name not in native.WRITERS, 'pid': 123} for name in native.SERVICES}
    for name in native.WRITERS:
        binary = 'unitares-server' if name == 'unitares' else name
        records[name]['command'] = str(i.brew.prefix / 'opt' / name / 'bin' / binary)
    postgres = str(i.brew.prefix / 'opt/postgresql@17/bin/postgres')
    records['postgresql@17']['command'] = f'LC_ALL="en_US.UTF-8" {postgres} -D {i.brew.prefix}/var/postgresql@17'
    records['redis']['command'] = '/custom/unrelated/redis-server'
    with monkeypatch.context() as mp:
        mp.setattr(i.brew, 'info', lambda: records)
        mp.setattr(i.brew, 'check_ports', lambda recs: None)
        mp.setattr(provision.shutil, 'which', lambda *a, **kw: None)
        mp.setattr(
            provision, 'run', lambda args, **kw: SimpleNamespace(returncode=0, stdout=postgres)
        )
        mp.setattr(
            p, 'redis', lambda *args: (_ for _ in ()).throw(AssertionError('must not inspect unrelated redis'))
        )

        out = p.preflight()
        assert out is records
        assert 'redis' not in i.brew.ports

    # Full provisioning also completes without calling bind_redis when Redis is disabled.
    monkeypatch.setattr(
        type(i.new()), 'bind_redis',
        lambda self: (_ for _ in ()).throw(AssertionError('must not bind unrelated redis')),
    )
    i.new().setup(apply=True)
    assert provision.read_journal(i.new().path)['stage'] == 'complete'


def test_redis_endpoint_uses_configured_url_db_port_and_auth(installation, monkeypatch):
    """Codex #2: preflight DBSIZE and bind_redis must target the actual host,
    port 6379, DB index, and auth from REDIS_URL rather than hardcoding DB 0."""
    i = installation
    p = provision.NativeProvisioner(i.brew)
    p.env = dict(p.env, REDIS_URL='redis://:secretpw@127.0.0.1:6379/1')
    p.env.pop('REDIS_ENABLED', None)
    records = {name: {'running': name not in native.WRITERS, 'pid': 123} for name in native.SERVICES}
    for name in native.WRITERS:
        binary = 'unitares-server' if name == 'unitares' else name
        records[name]['command'] = str(i.brew.prefix / 'opt' / name / 'bin' / binary)
    postgres = str(i.brew.prefix / 'opt/postgresql@17/bin/postgres')
    records['postgresql@17']['command'] = f'LC_ALL="en_US.UTF-8" {postgres} -D {i.brew.prefix}/var/postgresql@17'
    records['redis']['command'] = f"{i.brew.prefix}/opt/redis/bin/redis-server {i.brew.prefix}/etc/redis.conf"

    redis_calls: list[tuple[list[str], dict[str, str]]] = []
    db_sizes = {'0': '0', '1': '3'}  # DB 0 is empty, DB 1 has keys!

    def fake_run(args, **kw):
        if args[0] == 'ps':
            return SimpleNamespace(returncode=0, stdout=postgres)
        if 'redis-cli' in args[0]:
            redis_calls.append((list(args), dict(kw.get('env') or {})))
            db_idx = args[args.index('-n') + 1]
            if 'DBSIZE' in args:
                return SimpleNamespace(returncode=0, stdout=db_sizes[db_idx])
            if 'EVAL' in args:
                return SimpleNamespace(returncode=0, stdout='1')
        return SimpleNamespace(returncode=0, stdout='')

    with monkeypatch.context() as mp:
        mp.setattr(i.brew, 'info', lambda: records)
        mp.setattr(i.brew, 'check_ports', lambda recs: None)
        mp.setattr(provision.shutil, 'which', lambda *a, **kw: None)
        mp.setattr(provision, 'run', fake_run)

        # Non-empty DB 1 MUST be refused even though DB 0 is empty!
        with pytest.raises(native.Refusal, match='Redis database 1 is nonempty'):
            p.preflight()

        assert len(redis_calls) == 1
        argv, call_env = redis_calls[0]
        assert argv[argv.index('-h') + 1] == '127.0.0.1'
        assert argv[argv.index('-p') + 1] == '6379'
        assert argv[argv.index('-n') + 1] == '1'
        assert 'secretpw' not in argv  # password travels via env, never argv
        assert call_env.get('REDISCLI_AUTH') == 'secretpw'
        assert i.brew.ports['redis'] == 6379

        # Empty DB 1 -> preflight passes and bind_redis targets -n 1 with REDISCLI_AUTH.
        db_sizes['1'] = '0'
        redis_calls.clear()
        p.preflight()
        p.state = {'install_id': 'inst-db1', 'config': {'REDIS_URL': 'redis://:secretpw@127.0.0.1:6379/1'}}
        p.bind_redis()
        assert len(redis_calls) == 2
        bind_argv, bind_env = redis_calls[1]
        assert bind_argv[bind_argv.index('-n') + 1] == '1'
        assert bind_env.get('REDISCLI_AUTH') == 'secretpw'
        assert 'EVAL' in bind_argv


def test_opt_in_redis_missing_formula_or_invalid_port_fails_in_preflight_before_postgres(installation, monkeypatch):
    """Round-7 Codex #1 + Opus #3: explicit Redis opt-in with either a missing
    redis formula or a non-6379 REDIS_URL must refuse in preflight() BEFORE
    creating any PostgreSQL role or database."""
    i = installation
    sql_calls: list[str] = []

    def forbid_sql(self, sql, *args, **kwargs):
        sql_calls.append(sql)
        raise AssertionError(f'SQL must not run when Redis opt-in fails preflight: {sql[:80]}')

    records_no_redis = {name: {'running': name not in native.WRITERS, 'pid': 123} for name in native.REQUIRED_SERVICES}
    for name in native.WRITERS:
        binary = 'unitares-server' if name == 'unitares' else name
        records_no_redis[name]['command'] = str(i.brew.prefix / 'opt' / name / 'bin' / binary)
    postgres = str(i.brew.prefix / 'opt/postgresql@17/bin/postgres')
    records_no_redis['postgresql@17']['command'] = f'LC_ALL="en_US.UTF-8" {postgres} -D {i.brew.prefix}/var/postgresql@17'

    # (a) REDIS_ENABLED=1 when redis formula is absent from brew services -> fails in preflight()!
    p_missing = provision.NativeProvisioner(i.brew)
    p_missing.env = dict(p_missing.env, REDIS_ENABLED='1')
    p_missing.env.pop('REDIS_URL', None)
    with monkeypatch.context() as mp:
        mp.setattr(i.brew, 'info', lambda: records_no_redis)
        mp.setattr(i.brew, 'check_ports', lambda recs: None)
        mp.setattr(provision.shutil, 'which', lambda *a, **kw: None)
        mp.setattr(provision, 'run', lambda args, **kw: SimpleNamespace(returncode=0, stdout=postgres))
        mp.setattr(provision.NativeProvisioner, 'sql', forbid_sql)
        with pytest.raises(native.Refusal, match='Homebrew redis formula is not installed'):
            p_missing.setup(apply=True)
    assert sql_calls == []
    assert not p_missing.path.exists()

    # (b) REDIS_URL on non-6379 port must also fail in preflight() BEFORE Postgres!
    p_bad_port = provision.NativeProvisioner(i.brew)
    p_bad_port.env = dict(p_bad_port.env, REDIS_URL='redis://127.0.0.1:6380/1')
    p_bad_port.env.pop('REDIS_ENABLED', None)
    with monkeypatch.context() as mp:
        mp.setattr(i.brew, 'info', lambda: records_no_redis)
        mp.setattr(provision.NativeProvisioner, 'sql', forbid_sql)
        with pytest.raises(native.Refusal, match='local, explicitly configured service endpoints'):
            p_bad_port.setup(apply=True)
    assert sql_calls == []
    assert not p_bad_port.path.exists()

    # (c) REDIS_URL query options (e.g. ?db=1) must be rejected in preflight() so
    # preflight cannot inspect DB 0 while runtime redis.from_url() targets DB 1!
    p_query = provision.NativeProvisioner(i.brew)
    p_query.env = dict(p_query.env, REDIS_URL='redis://:topsecretpw@127.0.0.1:6379/0?db=1')
    p_query.env.pop('REDIS_ENABLED', None)
    with monkeypatch.context() as mp:
        mp.setattr(i.brew, 'info', lambda: records_no_redis)
        mp.setattr(provision.NativeProvisioner, 'sql', forbid_sql)
        with pytest.raises(native.Refusal, match='query/fragment options are not supported') as exc_q:
            p_query.setup(apply=True)
    assert 'topsecretpw' not in str(exc_q.value)
    assert sql_calls == []

    # (d) Invalid or negative REDIS_URL DB indexes must never leak credentials in Refusal!
    for bad_url in (
        'redis://:topsecretpw@127.0.0.1:6379/not-a-db',
        'redis://:topsecretpw@127.0.0.1:6379/-1',
    ):
        p_bad_db = provision.NativeProvisioner(i.brew)
        p_bad_db.env = dict(p_bad_db.env, REDIS_URL=bad_url)
        p_bad_db.env.pop('REDIS_ENABLED', None)
        with monkeypatch.context() as mp:
            mp.setattr(i.brew, 'info', lambda: records_no_redis)
            mp.setattr(provision.NativeProvisioner, 'sql', forbid_sql)
            with pytest.raises(native.Refusal, match='Invalid REDIS_URL database index') as exc_db:
                p_bad_db.setup(apply=True)
        assert 'topsecretpw' not in str(exc_db.value)
        assert sql_calls == []
