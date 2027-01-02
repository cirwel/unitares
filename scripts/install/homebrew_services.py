#!/usr/bin/env python3
"""Configure and control macOS Homebrew; database provisioning is explicit opt-in."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request

SERVICES = ('postgresql@17', 'redis', 'unitares-lease-plane', 'unitares')
REQUIRED_SERVICES = ('postgresql@17', 'unitares-lease-plane', 'unitares')
WRITERS = ('unitares', 'unitares-lease-plane')
# Literal shell words only: the formula wrappers source this same file.
WORD = r'''(?:[A-Za-z0-9_./:@%?=+,\-]+|'[^']*'|"[^"$`\\]*")*'''
ASSIGNMENT = re.compile(rf'^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=({WORD})(?:\s+#.*)?$')


class Refusal(RuntimeError):
    pass


def run(args, *, env=None, timeout=30):
    try:
        return subprocess.run(args, env=env, text=True, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refusal(f'Could not complete {Path(args[0]).name}; check the installation.') from exc


def read_config(path: Path) -> dict[str, str]:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Refusal(f'{path} must be a regular file owned by you with mode 600.')
        lines = path.read_text().splitlines()
    except OSError as exc:
        raise Refusal(f'Configure {path} before starting; see docs/install/CHOOSING_INSTALLATION.md.') from exc
    values = {}
    for number, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        match = ASSIGNMENT.fullmatch(line)
        if not match:
            raise Refusal(f'{path}:{number}: use single-line literal KEY=value assignments, without shell expansion.')
        key, value = match.groups()
        values[key] = ''.join(shlex.split(value))
    return values


def local_url(value: str, scheme: tuple[str, ...], port: int | None = None):
    from urllib.parse import urlsplit
    try:
        url = urlsplit(value)
        if url.scheme not in scheme or url.hostname not in ('localhost', '127.0.0.1'):
            raise ValueError()
        actual_port = url.port or {'postgresql': 5432, 'postgres': 5432, 'redis': 6379, 'http': 80}[url.scheme]
        if port is not None and actual_port != port:
            raise ValueError()
        return url, actual_port
    except ValueError as exc:
        raise Refusal('Homebrew service control requires local, explicitly configured service endpoints.') from exc


class Homebrew:
    def __init__(self):
        if sys.platform != 'darwin' or os.geteuid() == 0:
            raise Refusal('Homebrew service control supports a regular macOS user, without sudo.')
        self.brew = shutil.which('brew')
        if not self.brew:
            self.brew = next((p for p in ('/opt/homebrew/bin/brew', '/usr/local/bin/brew') if os.access(p, os.X_OK)), None)
        if not self.brew:
            raise Refusal('Homebrew is not installed or available on PATH.')
        self.env = dict(os.environ, HOMEBREW_NO_AUTO_UPDATE='1', HOMEBREW_NO_ANALYTICS='1')
        prefix = self.call('--prefix').strip()
        if not prefix.startswith('/') or '\n' in prefix:
            raise Refusal('Homebrew returned an invalid prefix.')
        self.prefix = Path(prefix)
        self.app = self.prefix / 'opt/unitares/libexec/app'
        self.config = self.prefix / 'etc/unitares/native.env'

    def call(self, *args):
        result = run([self.brew, *args], env=self.env)
        if result.returncode:
            # Homebrew output may include service environment values. Do not echo it.
            raise Refusal(f'Homebrew {" ".join(args)} failed; inspect it with brew services info.')
        return result.stdout

    def _inventory_services(self):
        active = getattr(self, 'active_services', None)
        if active is not None:
            return active
        if os.access(self.prefix / 'opt/redis/bin/redis-server', os.X_OK):
            return SERVICES
        return REQUIRED_SERVICES

    def info(self):
        services = self._inventory_services()
        try:
            records = json.loads(self.call('services', 'info', *services, '--json'))
            result = {record['name']: record for record in records}
            if set(result) != set(services):
                raise ValueError()
            return result
        except (ValueError, TypeError, KeyError) as exc:
            raise Refusal('Homebrew did not return a complete service inventory.') from exc

    def check_installation(self):
        require_redis = bool(getattr(self, 'redis_configured', False))
        override = os.environ.get('UNITARES_NATIVE_ENV')
        if override and Path(override).absolute() != self.config:
            raise Refusal('brew services uses its configured environment, not this shell’s UNITARES_NATIVE_ENV override. Use the canonical native.env.')
        config_home = Path(os.environ.get('HOMEBREW_USER_CONFIG_HOME', str(Path.home() / '.homebrew')))
        for name in (SERVICES if require_redis else REQUIRED_SERVICES):
            if (config_home / 'services' / f'{name}.env').exists():
                raise Refusal(f'Custom Homebrew environment for {name}: use that service’s own procedure.')
        binaries = [
            ('unitares', 'unitares-server'),
            ('unitares-lease-plane', 'unitares-lease-plane'),
            ('postgresql@17', 'psql'),
        ]
        if require_redis:
            binaries.append(('redis', 'redis-server'))
        for name, binary in binaries:
            if not os.access(self.prefix / 'opt' / name / 'bin' / binary, os.X_OK):
                raise Refusal(f'Install the {name} formula before starting.')

    def configure(self, config=None):
        if config is None:
            config = read_config(self.config)
        redis_url = (config.get('REDIS_URL') or '').strip()
        redis_sentinel_hosts = (config.get('REDIS_SENTINEL_HOSTS') or '').strip()
        redis_enabled_raw = (config.get('REDIS_ENABLED') or '').strip().lower()
        if redis_enabled_raw:
            self.redis_configured = redis_enabled_raw not in ('0', 'false', 'no', 'off')
        else:
            self.redis_configured = bool(redis_url or redis_sentinel_hosts)
        if self.redis_configured and redis_sentinel_hosts:
            raise Refusal(
                'Homebrew service control manages a local Redis endpoint only; '
                'remove REDIS_SENTINEL_HOSTS (or set REDIS_ENABLED=0) or manage '
                'this installation directly.'
            )
        apply_raw = (config.get('UNITARES_SESSION_MIRROR_APPLY') or '').strip().lower()
        self.session_mirror_apply_disabled = apply_raw in ('0', 'false', 'no', 'off')
        if self.session_mirror_apply_disabled and not self.redis_configured:
            raise Refusal(
                'UNITARES_SESSION_MIRROR_APPLY=0 (Redis-primary rollback) requires Redis '
                'to be configured; set REDIS_URL=redis://127.0.0.1:6379/0 (without '
                'REDIS_ENABLED=0) alongside UNITARES_SESSION_MIRROR_APPLY=0, or remove '
                'UNITARES_SESSION_MIRROR_APPLY=0 for PostgreSQL-primary mode.'
            )
        self.check_installation()
        required = ('DB_POSTGRES_URL', 'UNITARES_LEASE_PLANE_DATABASE_URL', 'LEASE_PLANE_BEARER_TOKEN')
        if any(not config.get(key) for key in required):
            raise Refusal('native.env is incomplete; configure both database URLs and the lease bearer.')
        if config['DB_POSTGRES_URL'] != config['UNITARES_LEASE_PLANE_DATABASE_URL']:
            raise Refusal('The server and lease plane must use the same database URL.')
        db, _ = local_url(config['DB_POSTGRES_URL'], ('postgresql', 'postgres'), 5432)
        if not db.username or not db.password or not db.path.strip('/') or db.query or db.fragment:
            raise Refusal('Use an explicit local database URL with a URL-encoded user, password and database, without query options.')
        if any(marker in config['LEASE_PLANE_BEARER_TOKEN'].lower() for marker in ('replace-before', 'change-me', 'changeme')):
            raise Refusal('Replace the template lease bearer before starting.')
        if self.redis_configured:
            local_url(redis_url or 'redis://127.0.0.1:6379/0', ('redis',), 6379)
        local_url(config.get('UNITARES_GOVERNANCE_URL', 'http://127.0.0.1:8767'), ('http',), 8767)
        try:
            lease_port = int(config.get('UNITARES_LEASE_PLANE_HTTP_PORT', '8788'))
            if not 1 <= lease_port <= 65535 or lease_port in (8767, 5432, 6379):
                raise ValueError()
        except ValueError as exc:
            raise Refusal('Configure a valid, distinct lease-plane port.') from exc
        if config.get('UNITARES_LEASE_PLANE_HTTP_IP', '127.0.0.1') != '127.0.0.1':
            raise Refusal('This Homebrew service path requires loopback-only listeners.')
        for key in ('UNITARES_LEASE_PLANE_URL', 'LEASE_PLANE_BASE_URL'):
            local_url(config.get(key, 'http://127.0.0.1:8788'), ('http',), lease_port)
        tokens = [token.strip() for token in config.get('UNITARES_MCP_BEARER_TOKENS', '').split(',') if token.strip()]
        # Use the service's configuration, never a shell-only client credential.
        self.health_token = tokens[0] if tokens else config.get('UNITARES_HTTP_API_TOKEN', '')
        self.runtime_env = dict(self.env, **config)
        self.runtime_env['PATH'] = f'{self.prefix}/opt/postgresql@17/bin:{self.env.get("PATH", "")}'
        if self.redis_configured:
            self.active_services = SERVICES
            self.ports = dict(zip(SERVICES, (5432, 6379, lease_port, 8767)))
        else:
            self.active_services = REQUIRED_SERVICES
            self.ports = dict(zip(REQUIRED_SERVICES, (5432, lease_port, 8767)))

    def check_commands(self, records):
        for name in WRITERS:
            command = records[name].get('command', '')
            binary = 'unitares-server' if name == 'unitares' else name
            if shlex.split(command) != [str(self.prefix / 'opt' / name / 'bin' / binary)]:
                raise Refusal(f'{name} has a custom service command; use its own procedure.')

    def setup(self, apply=False, non_interactive=False):
        """Create only a missing configuration; never start services or execute DDL."""
        self.check_setup_barrier()
        self.check_installation()
        records = self.info()
        self.check_commands(records)
        print(f'Installation: Homebrew\nConfiguration: {self.config}')
        # lexists includes dangling symlinks, which must never be replaced.
        if os.path.lexists(self.config):
            self.configure()
            self.check_ports(records)
            print('Existing configuration preserved. Shell database settings are ignored.')
            self.setup_next_step(records)
            return
        self.ports = dict(zip(REQUIRED_SERVICES, (5432, 8788, 8767)))
        self.check_ports(records)
        if any(records[name].get('running') or records[name].get('loaded') for name in WRITERS):
            raise Refusal('A native writer is active without canonical configuration; stop and inspect that installation first.')
        if not apply:
            print('Plan: create a private native.env using your explicit PostgreSQL URL and a generated lease bearer. Models and residents remain optional. No database or service changes.')
            print('Next: unitares setup --homebrew --apply (hidden database URL prompt; automation may supply DB_POSTGRES_URL in its environment).')
            return
        db_url = os.environ.get('DB_POSTGRES_URL', '')
        if not db_url and not non_interactive and sys.stdin.isatty():
            db_url = getpass.getpass('PostgreSQL URL for your chosen database (input hidden): ')
        if not db_url:
            raise Refusal('Supply DB_POSTGRES_URL in the environment, or run interactively for a hidden prompt. No configuration was written.')
        # Keep generated values literal in both the Python reader and shell wrappers.
        if any(char.isspace() or ord(char) < 32 or ord(char) == 127 or char in "'\"$`\\" for char in db_url):
            raise Refusal('URL-encode database credentials; the URL must be a single literal value.')
        self.write_configuration(self.default_configuration(db_url))
        print('Created private configuration (mode 600). No services or databases were changed.')
        self.setup_next_step(records)

    def default_configuration(self, db_url):
        return {
            'DB_POSTGRES_URL': db_url,
            'DB_BACKEND': 'postgres',
            'REDIS_URL': '',
            'REDIS_ENABLED': '',
            'UNITARES_KNOWLEDGE_BACKEND': 'postgres',
            'UNITARES_EMBEDDING_RUNTIME': 'numpy',
            'UNITARES_DIALECTIC_BACKEND': 'postgres',
            'UNITARES_LEASE_PLANE_DATABASE_URL': db_url,
            'UNITARES_LEASE_PLANE_HTTP_IP': '127.0.0.1',
            'UNITARES_LEASE_PLANE_HTTP_PORT': '8788',
            'UNITARES_LEASE_PLANE_URL': 'http://127.0.0.1:8788',
            'LEASE_PLANE_BASE_URL': 'http://127.0.0.1:8788',
            'UNITARES_GOVERNANCE_URL': 'http://127.0.0.1:8767',
            'LEASE_PLANE_BEARER_TOKEN': secrets.token_urlsafe(32),
            'UNITARES_MODEL_BASE_URL': '',
            'UNITARES_MODEL_ID': '',
            'UNITARES_RESIDENTS': '',
        }
    def write_configuration(self, config):
        self.configure(config)
        directory = self.config.parent
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise Refusal('The native configuration directory must be owned by you, not a symlink or writable by others.')
        # Publish a complete private file atomically, without replacing a racing creator.
        fd, temporary = tempfile.mkstemp(prefix='.native-', dir=directory)
        try:
            with os.fdopen(fd, 'w') as output:
                output.write('# UNITARES native services; private configuration.\n')
                output.writelines(f'{key}={shlex.quote(value)}\n' for key, value in config.items())
                output.flush()
                os.fsync(output.fileno())
            os.link(temporary, self.config)
        finally:
            os.unlink(temporary)
        self.sync_configuration()

    def sync_configuration(self):
        """Persist the published link and any newly created config directories."""
        for directory in (self.config.parent, self.config.parent.parent, self.prefix):
            fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def check_setup_barrier(self):
        try:
            from .homebrew_provision import check_setup_barrier
        except ImportError:
            from homebrew_provision import check_setup_barrier
        check_setup_barrier(self.prefix)

    def database_environment(self):
        from urllib.parse import unquote, urlsplit, urlunsplit
        db = urlsplit(self.runtime_env['DB_POSTGRES_URL'])
        public_url = urlunsplit(db._replace(netloc=f'{db.username}@{db.hostname}:{db.port or 5432}'))
        # libpq shell overrides (especially PGHOSTADDR) must not redirect this probe.
        env = {key: value for key, value in self.runtime_env.items() if not key.startswith('PG')}
        env.update(PGPASSWORD=unquote(db.password), PGCONNECT_TIMEOUT='5', DB_POSTGRES_URL=public_url,
                   UNITARES_LEASE_PLANE_DATABASE_URL=public_url)
        return public_url, env

    def setup_next_step(self, records):
        guide = Path(__file__).resolve().parents[2] / 'docs/install/HOMEBREW_SETUP.md'
        if not records['postgresql@17'].get('running'):
            print('Database readiness: unknown (Homebrew PostgreSQL is stopped). Start that dependency, then rerun setup. This does not establish that the database is empty.')
        else:
            url, env = self.database_environment()
            # Absence of our registry never proves absence of someone else's data.
            query = "SELECT to_regclass('core.schema_migrations') IS NOT NULL"
            result = run([str(self.prefix / 'opt/postgresql@17/bin/psql'), '-X', '-Atq',
                          '-v', 'ON_ERROR_STOP=1', url, '-c', query], env=env)
            if result.returncode or result.stdout.strip() not in ('t', 'f'):
                print('Database readiness: unknown (connection or inspection failed). Verify the selected database and credentials; do not bootstrap an unknown database.')
            elif result.stdout.strip() == 'f':
                print('Database readiness: no UNITARES migration registry. Database contents and freshness are not established. Use fresh bootstrap only for a deliberately new empty database; otherwise inspect or restore the existing database first.')
            else:
                try:
                    self.check_schema()
                except Refusal:
                    print('Database readiness: existing registry, schema not verified. Inspect the bootstrap stage and use backed-up migration recovery when the base schema is complete, never fresh bootstrap. Stop both writers before applying migrations.')
                else:
                    print('Database readiness: schema verified. Next: unitares start --homebrew --check, then unitares start --homebrew.')
        print(f'Fresh bootstrap / existing-database recovery: {guide}')

    @contextlib.contextmanager
    def lock(self):
        directory = self.prefix / 'var/unitares'
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise Refusal('The UNITARES runtime directory must be a private directory owned by you.')
        fd = os.open(directory / 'service-control.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Refusal('Another native service-control command is running.') from exc
            yield
        finally:
            os.close(fd)

    def check_update_barrier(self):
        directory = self.prefix / 'var/unitares'
        journal = directory / 'native-update.json'
        if not os.path.lexists(journal):
            return
        directory_info = directory.lstat()
        journal_info = journal.lstat()
        if (not stat.S_ISDIR(directory_info.st_mode) or directory_info.st_uid != os.getuid()
                or directory_info.st_mode & 0o022 or not stat.S_ISREG(journal_info.st_mode)
                or journal_info.st_uid != os.getuid() or journal_info.st_mode & 0o077):
            raise Refusal('The native update journal is not a private regular file owned by you.')
        try:
            state = json.loads(journal.read_text())
            stage = state['stage']
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise Refusal('The native update journal is unreadable; inspect it before starting writers.') from exc
        if stage not in ('complete', 'aborted'):
            raise Refusal(
                f'Native update stage {stage!r} is unfinished; keep writers stopped and run '
                '`unitares update --resume`.'
            )

    def check_ports(self, records):
        for name, port in self.ports.items():
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=0.3):
                    pass
            except OSError:
                continue
            owners = run(['lsof', '-nP', '-t', f'-iTCP:{port}', '-sTCP:LISTEN']).stdout.split()
            pid = records[name].get('pid')
            if not records[name].get('running') or not pid or not owners or set(owners) != {str(pid)}:
                raise Refusal(f'Port {port} is occupied outside the selected Homebrew {name} service; reuse that installation or choose separate ports.')

    def wait_port(self, name, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            records = self.info()
            self.check_ports(records)
            try:
                with socket.create_connection(('127.0.0.1', self.ports[name]), timeout=0.3):
                    if records[name].get('running'):
                        return
            except OSError:
                pass
            time.sleep(1)
        raise Refusal(f'{name} did not become ready; inspect its Homebrew logs.')

    def check_schema(self):
        python = self.prefix / 'opt/unitares/libexec/venv/bin/python'
        script = self.app / 'scripts/dev/apply_migrations.py'
        if not python.is_file() or not script.is_file():
            raise Refusal('The installed package lacks the native schema check.')
        # The checker forwards its URL to psql. Keep the password in libpq's
        # environment so neither Python nor nested psql argv contains it.
        public_url, env = self.database_environment()
        result = run([str(python), str(script), '--check', '--db-url', public_url], env=env, timeout=60)
        if result.returncode:
            raise Refusal('The installed schema check failed. Bootstrap a fresh database or use the documented backed-up native upgrade procedure before starting writers.')

    def _session_mirror_apply_disabled(self):
        return bool(getattr(self, 'session_mirror_apply_disabled', False))

    def check_redis_reconciled(self):
        """Require PG-primary reconciliation before starting writers when Redis is configured."""
        if not self.redis_configured or self._session_mirror_apply_disabled():
            return
        psql = self.prefix / 'opt/postgresql@17/bin/psql'
        public_url, env = self.database_environment()
        query = (
            "SELECT CASE WHEN to_regclass('core.runtime_state') IS NULL THEN 'absent' "
            "ELSE COALESCE((SELECT value FROM core.runtime_state WHERE key = 'session_primary_mode'), 'absent') END"
        )
        result = run(
            [str(psql), '-X', '-Atq', '-v', 'ON_ERROR_STOP=1', public_url, '-c', query],
            env=env,
            timeout=30,
        )
        if result.returncode or result.stdout.strip() != 'postgres_reconciled':
            raise Refusal(
                'PostgreSQL has not been reconciled from Redis for PG-primary sessions yet '
                "(core.runtime_state session_primary_mode != 'postgres_reconciled'). "
                'Keep writers stopped and run `unitares update --homebrew` (or quiesced '
                '`scripts/migration/migrate_redis_to_postgres.py`), or set '
                'UNITARES_SESSION_MIRROR_APPLY=0 for Redis-primary rollback before starting writers.'
            )

    def clear_redis_reconciled(self):
        """Clear core.runtime_state session_primary_mode before starting APPLY=0 rollback writers."""
        if not self._session_mirror_apply_disabled():
            return
        psql = self.prefix / 'opt/postgresql@17/bin/psql'
        public_url, env = self.database_environment()
        sql = (
            "DO $$ BEGIN IF to_regclass('core.runtime_state') IS NOT NULL THEN "
            "DELETE FROM core.runtime_state WHERE key = 'session_primary_mode'; "
            "END IF; END $$;"
        )
        result = run(
            [str(psql), '-X', '-Atq', '-v', 'ON_ERROR_STOP=1', public_url, '-c', sql],
            env=env,
            timeout=30,
        )
        if result.returncode:
            raise Refusal(
                'Could not clear PostgreSQL core.runtime_state session_primary_mode '
                'before UNITARES_SESSION_MIRROR_APPLY=0 rollback; refusing to start '
                'rollback writers while a stale reconciliation marker may survive.'
            )

    def start(self, check=False, timeout=60, allow_update_stage=False):
        self.check_setup_barrier()
        if not allow_update_stage:
            self.check_update_barrier()
        self.configure()
        records = self.info()
        self.check_commands(records)
        self.check_ports(records)
        print(f'Installation: Homebrew\nConfiguration: {self.config}\nEndpoint: http://127.0.0.1:8767')
        if check:
            order = 'PostgreSQL, Redis, lease plane, server' if self.redis_configured else 'PostgreSQL, lease plane, server'
            print(f'Plan: start missing services in order: {order}. Check the schema before starting writers; no migrations run.')
            return
        started = []
        try:
            for name in self.active_services:
                if name == 'unitares-lease-plane':
                    self.check_schema()
                    if self._session_mirror_apply_disabled():
                        self.clear_redis_reconciled()
                    elif self.redis_configured:
                        self.check_redis_reconciled()
                if not records[name].get('running'):
                    # Include a partially successful start in failure cleanup.
                    started.append(name)
                    self.call('services', 'start', name)
                self.wait_port(name, timeout)
            end = time.monotonic() + timeout
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            headers = {'Authorization': 'Bearer ' + self.health_token} if self.health_token else {}
            request = urllib.request.Request('http://127.0.0.1:8767/health/deep', headers=headers)
            while time.monotonic() < end:
                try:
                    with opener.open(request, timeout=2) as response:
                        payload = json.load(response)
                        status = payload.get('status') if isinstance(payload, dict) else None
                    if status in ('healthy', 'moderate'):
                        print(f'Deep health: {status}')
                        return
                except (OSError, ValueError):
                    pass
                time.sleep(1)
            raise Refusal('Server deep health did not become healthy/moderate; inspect unitares logs.')
        except (Refusal, KeyboardInterrupt):
            for name in reversed(started):
                if name in WRITERS:
                    try:
                        self.call('services', 'stop', name)
                    except Refusal:
                        print(f'warning: could not stop newly started {name}; inspect brew services info.', file=sys.stderr)
            print('Any dependencies started by this command remain available; pre-existing writers were not stopped.', file=sys.stderr)
            raise

    def stop(self, check=False):
        records = self.info()
        if check:
            print('Plan: stop the Homebrew server, then lease plane. Leave PostgreSQL and Redis running.')
            return
        errors = []
        for name in WRITERS:
            if records[name].get('running') or records[name].get('loaded') or records[name].get('registered'):
                try:
                    self.call('services', 'stop', name)
                except Refusal as exc:
                    errors.append(str(exc))
        if errors:
            raise Refusal('; '.join(errors))
        after = self.info()
        if any(after[name].get('running') or after[name].get('loaded') for name in WRITERS):
            raise Refusal('A Homebrew writer remains running; inspect brew services info.')
        print('Stopped Homebrew server and lease plane. PostgreSQL/Redis were left unchanged.')

    def logs(self, service, follow=True, lines=100):
        name = {'server': 'unitares', 'lease-plane': 'unitares-lease-plane'}[service]
        path = self.prefix / 'var/log' / f'{name}.log'
        if not path.is_file():
            raise Refusal(f'No log file yet: {path}')
        args = ['tail', '-n', str(lines)] + (['-F'] if follow else []) + [str(path)]
        os.execvp('tail', args)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    setup = actions.add_parser('setup', help='inspect native setup; --apply creates missing private configuration only')
    setup.add_argument('--apply', action='store_true')
    setup.add_argument('--non-interactive', action='store_true')
    setup.add_argument('--provision-db', action='store_true', help='create a new, dedicated native database with an ownership journal')
    setup.add_argument('--resume', action='store_true', help='resume this installation’s verified database provisioning stages')
    start = actions.add_parser('start')
    start.add_argument('--check', action='store_true', help='report the startup plan without changing services')
    start.add_argument('--timeout', type=int, default=60, help='readiness timeout per service, in seconds')
    stop = actions.add_parser('stop')
    stop.add_argument('--check', action='store_true', help='report the stop plan without changing services')
    logs = actions.add_parser('logs')
    logs.add_argument('service', nargs='?', choices=('server', 'lease-plane'), default='server')
    logs.add_argument('--no-follow', action='store_true')
    logs.add_argument('--tail', type=int, default=100)
    args = parser.parse_args(argv)
    if getattr(args, 'resume', False) and not (args.provision_db and args.apply):
        parser.error('--resume requires --provision-db --apply')
    if not 1 <= getattr(args, 'timeout', 60) <= 300 or not 1 <= getattr(args, 'tail', 100) <= 10000:
        parser.error('timeout must be 1–300 seconds; tail must be 1–10000 lines')
    try:
        brew = Homebrew()
        if args.action == 'setup':
            if args.provision_db:
                try:
                    from .homebrew_provision import NativeProvisioner
                except ImportError:
                    from homebrew_provision import NativeProvisioner
                provisioner = NativeProvisioner(brew)
                if args.apply:
                    with brew.lock():
                        provisioner.setup(apply=True, resume=args.resume)
                else:
                    provisioner.setup()
                return 0
            if args.apply:
                with brew.lock():
                    brew.setup(apply=True, non_interactive=args.non_interactive)
            else:
                brew.setup()
        elif args.action == 'logs':
            brew.logs(args.service, not args.no_follow, args.tail)
        elif args.check:
            getattr(brew, args.action)(check=True)
        else:
            with brew.lock():
                if args.action == 'start':
                    brew.start(timeout=args.timeout)
                else:
                    brew.stop()
        return 0
    except (Refusal, OSError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    # Use one importable module for both the controller and its provisioning
    # helper; a second Refusal class under __main__ would escape main's handler.
    if __package__:
        from .homebrew_services import main as script_main
    else:
        from homebrew_services import main as script_main
    raise SystemExit(script_main())
