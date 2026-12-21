import contextlib
import io
import json
import os
import signal
import sqlite3
import tempfile
import runpy
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

MODULE = runpy.run_path(str(Path(__file__).resolve().parent / 'claude-accounts'))

class FailoverEligibilityTests(unittest.TestCase):
    def run_case(self, wired=True, token=True, credentials=False, limited=False, manual=False):
        fn = MODULE['cmd_use' if manual else 'cmd_auto']
        g = fn.__globals__
        readings = {
            'acct2': {'ok': True, 'windows': [{'name': 'session', 'pct': 100}]},
            'acct3': {'ok': True, 'windows': [{'name': 'session', 'pct': 100 if limited else 20}]},
        }
        with patch.dict(g, {
            'labels': lambda: ['acct2', 'acct3'],
            'active': lambda: 'acct2',
            'load_state': lambda: {},
            'save_state': lambda state: None,
            'usage': lambda label, state, **kwargs: readings[label],
            'read_credentials': lambda label: {'login': True} if credentials else None,
            'conductor_wired': lambda: wired,
            'token_present': lambda label: token,
            'retire_expiring': lambda state: None,
            'retire_exhausted': lambda state, keep: None,
            'identity': lambda label: None,
            'log': lambda msg: None,
        }), patch.dict(g, {'switch': unittest.mock.Mock()}) as _:
            switch = g['switch']
            args = SimpleNamespace(label='acct3', now=False, threshold=None, dry_run=False, verbose=False)
            with contextlib.redirect_stdout(io.StringIO()):
                result = fn(args)
            return result, switch.call_args

    def test_auto_accepts_conductor_token_without_cli_login(self):
        result, call = self.run_case()
        self.assertEqual(result, 0)
        self.assertEqual(call.args, ('acct3',))
        self.assertFalse(call.kwargs['retire'])

    def test_manual_accepts_conductor_token_without_cli_login(self):
        result, call = self.run_case(manual=True)
        self.assertEqual(result, 0)
        self.assertEqual(call.args, ('acct3',))

    def test_auto_rejects_missing_token_and_login(self):
        result, call = self.run_case(token=False)
        self.assertEqual(result, 2)
        self.assertIsNone(call)

    def test_manual_rejects_missing_token_and_login(self):
        with self.assertRaises(SystemExit):
            self.run_case(token=False, manual=True)

    def test_token_only_slot_requires_conductor_wiring(self):
        result, call = self.run_case(wired=False)
        self.assertEqual(result, 2)
        self.assertIsNone(call)

    def test_exhausted_token_slot_is_not_selected(self):
        result, call = self.run_case(limited=True)
        self.assertEqual(result, 2)
        self.assertIsNone(call)

    def test_cli_login_remains_eligible_without_conductor(self):
        result, call = self.run_case(wired=False, token=False, credentials=True)
        self.assertEqual(result, 0)
        self.assertEqual(call.args, ('acct3',))



class QuotaFreshnessTests(unittest.TestCase):
    def auto(self, current, candidates):
        fn = MODULE['cmd_auto']
        readings = {'current': current, **candidates}
        switch = unittest.mock.Mock()
        with patch.dict(fn.__globals__, {
            'labels': lambda: list(readings),
            'active': lambda: 'current',
            'load_state': lambda: {},
            'save_state': lambda state: None,
            'usage': lambda label, state, **kwargs: readings[label],
            'read_credentials': lambda label: {'login': True},
            'conductor_wired': lambda: True,
            'token_present': lambda label: True,
            'retire_expiring': lambda state: None,
            'retire_exhausted': lambda state, keep: None,
            'identity': lambda label: None,
            'log': lambda msg: None,
            'switch': switch,
        }), contextlib.redirect_stdout(io.StringIO()) as output:
            result = fn(SimpleNamespace(threshold=None, dry_run=False, verbose=True))
        return result, switch, output.getvalue()

    def reading(self, percent, stale=False):
        return {'ok': True, 'stale': stale, 'windows': [{'name': 'weekly', 'pct': percent}]}

    def test_stale_weekly_only_active_switches_to_fresh_spare(self):
        result, switch, _ = self.auto(self.reading(29, stale=True), {'spare': self.reading(16)})
        self.assertEqual(result, 0)
        self.assertEqual(switch.call_args.args, ('spare',))

    def test_unreadable_active_switches_to_fresh_spare(self):
        result, switch, _ = self.auto({'ok': False, 'error': 'not logged in'}, {'spare': self.reading(0)})
        self.assertEqual(result, 0)
        self.assertEqual(switch.call_args.args, ('spare',))

    def test_stale_candidates_do_not_cause_blind_switching(self):
        result, switch, output = self.auto(self.reading(29, stale=True), {'spare': self.reading(0, stale=True)})
        self.assertEqual(result, 2)
        switch.assert_not_called()
        self.assertIn('quota unavailable', output)
        self.assertNotIn('fine', output)

    def test_exhausted_active_ranks_fresh_headroom_above_stale(self):
        result, switch, _ = self.auto(self.reading(100), {'stale': self.reading(0, stale=True), 'fresh': self.reading(40)})
        self.assertEqual(result, 0)
        self.assertEqual(switch.call_args.args, ('fresh',))

    def test_fresh_active_does_not_switch(self):
        result, switch, _ = self.auto(self.reading(40), {'spare': self.reading(0)})
        self.assertEqual(result, 0)
        switch.assert_not_called()


class MenuQuotaFreshnessTests(unittest.TestCase):
    def test_stale_active_shows_unknown_title_and_cached_warning(self):
        plugin = runpy.run_path(str(Path(__file__).resolve().parent / 'menubar' / 'claude-accounts.3m.py'))
        render = plugin['render']
        account = {'active': True, 'identity': 'Mock account', 'label': 'slot', 'token': True,
                   'usage': {'ok': True, 'stale': True, 'windows': [{'name': 'weekly', 'pct': 29}]}}
        with patch.dict(render.__globals__, {
            'claude': lambda refresh: {'active': 'slot', 'accounts': [account]},
            'codex': lambda refresh: (None, None, False),
            'config': lambda: {},
        }), contextlib.redirect_stdout(io.StringIO()) as output:
            render(False)
        lines = output.getvalue().splitlines()
        self.assertEqual(lines[0], '✳ ?')
        self.assertTrue(any('Cached limits; current quota unavailable' in line for line in lines))


class ConductorRetirementTests(unittest.TestCase):
    SID = '00000000-0000-0000-0000-000000000001'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'conductor.db'
        with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as db:
            db.execute('CREATE TABLE sessions (id TEXT, claude_session_id TEXT, status TEXT)')
            db.execute('CREATE TABLE session_messages (session_id TEXT, role TEXT, content TEXT, created_at INTEGER)')
            db.execute('INSERT INTO sessions VALUES (?, ?, ?)', (self.SID, self.SID, 'idle'))
        fn = MODULE['conductor_quota_failed']
        self.globals = fn.__globals__
        self.mock_ps = unittest.mock.Mock(side_effect=lambda args, **kw: SimpleNamespace(
            stdout=('com.conductor.app/agent-binaries/claude/mock/claude' if 'comm=' in args
                    else 'claude --session-id ' + self.SID)))
        patcher = patch.dict(self.globals, {'CONDUCTOR_DB': self.db})
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(self.globals['subprocess'], 'run', self.mock_ps)
        patcher.start()
        self.addCleanup(patcher.stop)

    def message(self, error=True, text="You've hit your session limit", kind='result', role='assistant'):
        with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as db:
            db.execute('INSERT INTO session_messages VALUES (?, ?, ?, ?)',
                       (self.SID, role, json.dumps({'type': kind, 'is_error': error, 'result': text}), 1))

    def status(self, status):
        with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as db:
            db.execute('UPDATE sessions SET status = ?', (status,))

    def retire(self, runtimes):
        kill = unittest.mock.Mock()
        with patch.dict(self.globals, {
            'claude_runtimes': lambda: runtimes,
            'usage': lambda *args: {'ok': False, 'error': 'unavailable'},
            'log': lambda msg: None,
        }), patch.object(self.globals['os'], 'kill', kill):
            MODULE['retire_exhausted']({}, keep='selected')
        return kill

    def test_idle_limit_error_retires_without_quota_reading(self):
        self.message()
        self.retire([(123, 'old')]).assert_called_once_with(123, signal.SIGTERM)

    def test_waiting_weekly_error_retires(self):
        self.status('waiting')
        self.message(text='You’ve hit your weekly limit')
        self.retire([(123, 'old')]).assert_called_once_with(123, signal.SIGTERM)

    def test_selected_account_is_preserved(self):
        self.message()
        self.retire([(123, 'selected')]).assert_not_called()
        self.mock_ps.assert_not_called()

    def test_working_chat_is_preserved(self):
        self.status('working')
        self.message()
        self.retire([(123, 'old')]).assert_not_called()

    def test_successful_latest_result_is_preserved(self):
        self.message()
        self.message(error=False, text='Completed')
        self.retire([(123, 'old')]).assert_not_called()

    def test_unrelated_error_is_preserved(self):
        self.message(text='Network unavailable')
        self.retire([(123, 'old')]).assert_not_called()

    def test_non_result_events_do_not_hide_quota_failure(self):
        self.message()
        self.message(kind='system', text='Metadata event')
        self.retire([(123, 'old')]).assert_called_once_with(123, signal.SIGTERM)

    def test_user_quoted_quota_message_is_not_evidence(self):
        self.message(role='user')
        self.retire([(123, 'old')]).assert_not_called()

    def test_missing_database_is_safe_and_not_created(self):
        self.db.unlink()
        self.retire([(123, 'old')]).assert_not_called()
        self.assertFalse(self.db.exists())

    def test_corrupt_database_is_safe(self):
        self.db.write_text('invalid database')
        self.retire([(123, 'old')]).assert_not_called()

    def test_unknown_session_is_safe(self):
        with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as db:
            db.execute('DELETE FROM sessions')
        self.message()
        self.retire([(123, 'old')]).assert_not_called()

    def test_non_conductor_process_is_preserved(self):
        self.mock_ps.side_effect = None
        self.mock_ps.return_value = SimpleNamespace(stdout='/mock/cli/claude')
        self.message()
        self.retire([(123, 'old')]).assert_not_called()

    def test_malformed_latest_message_is_safe(self):
        self.message()
        with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as db:
            db.execute('INSERT INTO session_messages VALUES (?, ?, ?, ?)',
                       (self.SID, 'assistant', 'not JSON', 2))
        self.retire([(123, 'old')]).assert_not_called()

class ConductorLoginTests(unittest.TestCase):
    """Conductor gets a slot's own login (full scopes) before its setup-token."""
    SCOPES = ['user:inference', 'user:profile']

    def env(self, label='acct2', login_left=8 * 3600, token='sk-ant-oat01-setup', refreshed_left=None):
        fn = MODULE['conductor_env']
        g = fn.__globals__
        logins = [None if login_left is None else {
            'accessToken': 'sk-ant-oat01-login', 'scopes': self.SCOPES, 'subscriptionType': 'max',
            'expiresAt': (MODULE['time'].time() + login_left) * 1000}]
        if refreshed_left is not None:
            logins.append(dict(logins[0], accessToken='sk-ant-oat01-fresh',
                               expiresAt=(MODULE['time'].time() + refreshed_left) * 1000))
        keepalive = unittest.mock.Mock(side_effect=lambda *a, **k: logins.pop(0) if len(logins) > 1 else None)
        with patch.dict(g, {
            'login_oauth': lambda label: logins[0],
            'token_value': lambda label: token,
            'keepalive': keepalive,
            'load_state': lambda: {},
            'save_state': lambda state: None,
        }):
            return fn(label), keepalive

    def test_default_uses_its_own_config(self):
        self.assertEqual(self.env(label='default')[0], {})

    def test_login_wins_over_setup_token_and_carries_scopes(self):
        env, keepalive = self.env()
        self.assertEqual(env['CLAUDE_CODE_OAUTH_TOKEN'], 'sk-ant-oat01-login')
        self.assertEqual(env['CLAUDE_CODE_OAUTH_SCOPES'], 'user:inference user:profile')
        self.assertEqual(env['CLAUDE_ACCOUNTS_LABEL'], 'acct2')
        self.assertIn('CLAUDE_ACCOUNTS_EXPIRES_AT', env)
        keepalive.assert_not_called()

    def test_expiring_login_is_refreshed_by_the_slot_first(self):
        env, keepalive = self.env(login_left=-60, refreshed_left=8 * 3600)
        keepalive.assert_called_once()
        self.assertEqual(env['CLAUDE_CODE_OAUTH_TOKEN'], 'sk-ant-oat01-fresh')

    def test_dead_login_falls_back_to_setup_token(self):
        env, _ = self.env(login_left=-60)
        self.assertEqual(env, {'CLAUDE_CODE_OAUTH_TOKEN': 'sk-ant-oat01-setup', 'CLAUDE_ACCOUNTS_LABEL': 'acct2'})

    def test_no_login_and_no_token_uses_default(self):
        self.assertEqual(self.env(login_left=None, token=None)[0], {})

    def test_dead_login_is_not_ready_without_fallback(self):
        ready = MODULE['conductor_ready']
        with patch.dict(ready.__globals__, {
            'login_oauth': lambda label: {'accessToken': 'expired', 'expiresAt': 1},
            'token_present': lambda label: False,
        }):
            self.assertFalse(ready('acct2'))

    def test_wrapper_passes_only_access_token_to_bundle_without_shell_or_output(self):
        main = runpy.run_path(str(Path(__file__).with_name('claude-conductor')))['main']
        login = {'accessToken': "synthetic 'access'", 'refreshToken': 'synthetic-refresh',
                 'scopes': self.SCOPES}
        accounts = {'active': lambda: 'acct2', 'conductor_env': MODULE['conductor_env']}
        inherited = {'CLAUDE_CODE_OAUTH_TOKEN': 'old', 'CLAUDE_ACCOUNTS_EXPIRES_AT': '1',
                     'CLAUDE_CODE_SUBSCRIPTION_TYPE': 'old', 'ANTHROPIC_API_KEY': 'other',
                     'CLAUDE_CONFIG_DIR': 'other', 'CLAUDE_ACCOUNTS_CONDUCTOR_REAL': '/other',
                     'ANTHROPIC_BASE_URL': 'https://example.invalid'}
        output = io.StringIO()
        with patch.dict(os.environ, inherited, clear=True), \
             patch.dict(main.__globals__, {'bundled_claude': lambda: '/bundle/claude'}), \
             patch.object(runpy, 'run_path', return_value=accounts), \
             patch.dict(accounts['conductor_env'].__globals__, {'login_oauth': lambda label: login}), \
             patch.object(os, 'execve') as launch, \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            main()
        binary, argv, env = launch.call_args.args
        self.assertEqual(binary, '/bundle/claude')
        self.assertEqual(output.getvalue(), '')
        self.assertNotIn(login['accessToken'], str(argv))
        self.assertNotIn(login['refreshToken'], str(launch.call_args))
        self.assertEqual(env['CLAUDE_CODE_OAUTH_TOKEN'], login['accessToken'])
        self.assertEqual(env['CLAUDE_CODE_OAUTH_SCOPES'], ' '.join(self.SCOPES))
        for key in ('ANTHROPIC_API_KEY', 'ANTHROPIC_BASE_URL', 'CLAUDE_CONFIG_DIR', 'CLAUDE_CODE_SUBSCRIPTION_TYPE',
                    'CLAUDE_ACCOUNTS_EXPIRES_AT'):
            self.assertNotIn(key, env)

    def test_refresh_state_and_log_do_not_contain_credentials(self):
        fn = MODULE['conductor_env']
        g = fn.__globals__
        expired = {'accessToken': 'expired-access', 'refreshToken': 'private-refresh', 'expiresAt': 1}
        fresh = dict(expired, accessToken='new-access', expiresAt=(g['time'].time() + 4000) * 1000)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            state = root / 'state.json'
            with patch.dict(g, {'ROOT': root, 'STATE_FILE': state, 'LOG_FILE': root / 'auto.log',
                                'login_oauth': unittest.mock.Mock(side_effect=[expired, fresh])}), \
                 patch.object(g['subprocess'], 'run', return_value=SimpleNamespace(returncode=0)):
                self.assertEqual(fn('acct2')['CLAUDE_CODE_OAUTH_TOKEN'], 'new-access')
            self.assertEqual(state.stat().st_mode & 0o077, 0)
            self.assertIn('acct2', json.loads(state.read_text())['_keepalive'])
            for path in root.iterdir():
                for value in ('expired-access', 'new-access', 'private-refresh'):
                    self.assertNotIn(value, path.read_text())


class ExpiringLoginRetirementTests(unittest.TestCase):
    def retire(self, process_left, slot_left, status='idle', refreshed_left=None):
        fn = MODULE['retire_expiring']
        g = fn.__globals__
        now = MODULE['time'].time()
        slot = [{'accessToken': 'a', 'expiresAt': (now + slot_left) * 1000}]
        if refreshed_left is not None:
            slot.append({'accessToken': 'b', 'expiresAt': (now + refreshed_left) * 1000})
        keepalive = unittest.mock.Mock(side_effect=lambda *a, **k: slot.pop(0) if len(slot) > 1 else None)
        kill = unittest.mock.Mock()
        with patch.dict(g, {
            'claude_runtimes': lambda: [(123, 'acct2')],
            'conductor_login_expiry': lambda pid: now + process_left,
            'conductor_session_status': lambda pid: next(status) if not isinstance(status, str) else status,
            'login_oauth': lambda label: slot[0],
            'keepalive': keepalive,
            'log': lambda msg: None,
        }), patch.object(g['os'], 'kill', kill):
            fn({})
        return kill, keepalive

    def test_fresh_process_is_left_alone(self):
        kill, keepalive = self.retire(process_left=4 * 3600, slot_left=4 * 3600)
        kill.assert_not_called()
        keepalive.assert_not_called()

    def test_idle_process_moves_to_an_already_refreshed_login(self):
        kill, keepalive = self.retire(process_left=60, slot_left=8 * 3600)
        kill.assert_called_once_with(123, signal.SIGTERM)
        keepalive.assert_not_called()

    def test_slot_is_refreshed_before_the_idle_process_moves(self):
        kill, keepalive = self.retire(process_left=60, slot_left=60, refreshed_left=8 * 3600)
        keepalive.assert_called_once()
        kill.assert_called_once_with(123, signal.SIGTERM)

    def test_never_restarted_onto_the_same_expiring_login(self):
        kill, _ = self.retire(process_left=60, slot_left=60)
        kill.assert_not_called()

    def test_busy_chat_is_not_interrupted(self):
        kill, _ = self.retire(process_left=60, slot_left=8 * 3600, status='working')
        kill.assert_not_called()

    def test_chat_resumed_during_refresh_is_preserved(self):
        kill, _ = self.retire(60, 60, status=iter(['idle', 'working']), refreshed_left=8 * 3600)
        kill.assert_not_called()

    def test_newer_but_already_expired_login_is_not_a_replacement(self):
        kill, _ = self.retire(-3600, -60)
        kill.assert_not_called()


if __name__ == '__main__':
    unittest.main()
