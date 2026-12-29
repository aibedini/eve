"""Starting EVE the two ways a newcomer does: `python app.py` and Docker Compose."""
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Runs app.py as a script, with only the blocking server loop replaced.
_RUN_AS_SCRIPT = '''
import runpy, sys
import flask

def _served(app, **_kwargs):
    main = sys.modules['__main__']
    print('SAME_MODULE', sys.modules.get('app') is main)
    with app.app_context():
        print('ADMINS', main.Admin.query.count())

flask.Flask.run = _served
sys.argv = ['app.py']
runpy.run_path('app.py', run_name='__main__')
'''


class RunAppAsScriptTests(unittest.TestCase):
    def test_app_py_prepares_an_empty_database_and_starts(self):
        """`python app.py` used to import a second copy of itself while holding the
        migration lock, and wait for that lock forever."""
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(
                os.environ, FLASK_ENV='development', TMPDIR=tmp,
                DATABASE_URL=f'sqlite:///{tmp}/eve.db',
                INITIAL_ADMIN_PASSWORD='local-only-password',
                DISABLE_BACKGROUND_THREADS='true')
            env.pop('EVE_SKIP_IMPORT_MIGRATIONS', None)
            env.pop('EVE_PROCESS_ROLE', None)
            result = subprocess.run(
                [sys.executable, '-c', _RUN_AS_SCRIPT], cwd=ROOT, env=env,
                capture_output=True, text=True, timeout=45, check=False)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        self.assertIn('SAME_MODULE True', result.stdout)
        self.assertIn('ADMINS 1', result.stdout)


class DockerTelegramBotTests(unittest.TestCase):
    def _dispatch(self, role):
        """Run the entrypoint with stub commands; return the last command it started."""
        with tempfile.TemporaryDirectory() as tmp:
            app_dir, bin_dir = Path(tmp, 'app'), Path(tmp, 'bin')
            (app_dir / 'instance').mkdir(parents=True)
            (app_dir / 'instance/docker-secrets.env').write_text(
                'SESSION_SECRET=s\nSERVER_PASSWORD_KEY=k\nEVE_BACKUP_KEY=b\n', encoding='utf-8')
            bin_dir.mkdir()
            for name in ('python', 'gunicorn'):
                stub = bin_dir / name
                stub.write_text(f'#!/bin/sh\necho "{name} $*"\n', encoding='utf-8')
                stub.chmod(0o755)
            script = (ROOT / 'docker/entrypoint.sh').read_text(encoding='utf-8')
            result = subprocess.run(
                ['sh', '-c', script.replace('/app', str(app_dir))], text=True,
                capture_output=True, check=False, timeout=20,
                env={'PATH': f'{bin_dir}:/usr/bin:/bin', 'EVE_PROCESS_ROLE': role})
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip().splitlines()[-1]

    @unittest.skipIf(os.name == 'nt', 'needs a POSIX shell')
    def test_the_entrypoint_starts_the_process_of_each_role(self):
        self.assertEqual(self._dispatch('telegram-bot'), 'python telegram_bot_worker.py')
        self.assertEqual(self._dispatch('background'), 'python background_worker.py')
        self.assertTrue(self._dispatch('web').startswith('gunicorn '))

    def test_compose_has_one_telegram_bot_service(self):
        compose = (ROOT / 'docker-compose.yml').read_text(encoding='utf-8')
        services = re.split(r'(?m)^  (?=[\w-]+:$)', compose)
        bots = [s for s in services if 'EVE_PROCESS_ROLE: telegram-bot' in s]
        self.assertEqual(len(bots), 1)
        self.assertTrue(bots[0].startswith('telegram-bot:\n'))
        # It reads the bot token with the key file kept in the shared volume, and has
        # no HTTP port for the image's own health check to reach.
        self.assertIn('eve_data:/app/instance', bots[0])
        self.assertRegex(bots[0], r'healthcheck:\s+disable: true')


if __name__ == '__main__':
    unittest.main()
