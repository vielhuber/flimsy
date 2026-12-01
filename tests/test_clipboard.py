import ast
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch


class WaylandClipboardTest(unittest.TestCase):
    def setUp(self):
        source = Path(__file__).parents[1] / 'flimsy.py'
        tree = ast.parse(source.read_text(encoding='utf-8'))
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name in {'copy_to_clipboard', 'replaceNow'}]
        self.keyboard = Mock()
        self.log_exception = Mock()
        self.logging = Mock()
        context = {
            'subprocess': subprocess, 'WAYLAND_CLIPBOARD': True, 'CLIPBOARD_TIMEOUT_SECONDS': 3,
            'data': SimpleNamespace(delay=1), 'sleep': lambda _: None, 'keyboard': self.keyboard,
            'logging': self.logging,
            'log_exception': self.log_exception, 'platform': SimpleNamespace(system=lambda: 'Linux'),
        }
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), 'exec'), context)
        self.replace = context['replaceNow']

    def test_clipboard_timeouts_preserve_the_typed_shortcut(self):
        for failure in ('wl-paste', 'wl-copy'):
            with self.subTest(command=failure):
                def run(command, **options):
                    self.assertEqual(3, options['timeout'])
                    if command[0] == failure:
                        raise subprocess.TimeoutExpired(command, options['timeout'])
                    return subprocess.CompletedProcess(command, 0, b'previous', b'')

                with patch.object(subprocess, 'run', side_effect=run):
                    self.replace('key', 'snippet\r')
                self.keyboard.send.assert_not_called()

    def test_paste_failure_logs_stderr_and_preserves_the_typed_shortcut(self):
        command = ['wl-paste', '-n', '-t', 'text']
        error = b'Failed to connect to a Wayland server'
        failed = subprocess.CompletedProcess(command, 1, b'clipboard data', error + b'\n')
        with patch.object(subprocess, 'run', return_value=failed) as run:
            self.replace('key', 'snippet')

        run.assert_called_once_with(command, capture_output=True, timeout=3)
        self.keyboard.send.assert_not_called()
        self.logging.error.assert_called_once()
        message, *arguments = self.logging.error.call_args.args
        self.assertIn(error.decode(), message % tuple(arguments))
        self.assertNotIn('clipboard data', message % tuple(arguments))

    def test_pastes_with_an_image_in_the_clipboard(self):
        original = subprocess.CompletedProcess(
            ['wl-paste'], 1, b'',
            b'Clipboard content is not available as requested type "text"\n'
            b'Use "wl-paste --list-types" to view available types.\n',
        )
        complete = subprocess.CompletedProcess(['wl-copy'], 0)
        with patch.object(subprocess, 'run', side_effect=[original, complete, complete]) as run:
            self.replace('a', 'snippet')

        self.assertEqual([call('backspace'), call('ctrl+shift+v')], self.keyboard.send.call_args_list)
        self.assertEqual([['wl-copy'], ['wl-copy', '--clear']], [entry.args[0] for entry in run.call_args_list[1:]])
        self.assertEqual([b'snippet', b''], [entry.kwargs['input'] for entry in run.call_args_list[1:]])
        self.logging.error.assert_not_called()

    def test_copy_before_typing_and_restore_an_empty_clipboard(self):
        original = subprocess.CompletedProcess(['wl-paste'], 1, b'', b'Nothing is copied\n')
        complete = subprocess.CompletedProcess(['wl-copy'], 0)
        with patch.object(subprocess, 'run', side_effect=[original, complete, complete]) as run:
            events = Mock()
            events.attach_mock(run, 'run')
            events.attach_mock(self.keyboard.send, 'key')
            self.replace('a', 'snippet\r')
        options = {'check': True, 'stdout': subprocess.DEVNULL,
                   'stderr': subprocess.DEVNULL, 'timeout': 3}
        self.assertEqual([
            call.run(['wl-paste', '-n', '-t', 'text'], capture_output=True, timeout=3),
            call.run(['wl-copy'], input=b'snippet', **options),
            call.key('backspace'), call.key('ctrl+shift+v'), call.key('enter'),
            call.run(['wl-copy', '--clear'], input=b'', **options),
        ], events.mock_calls)
        self.log_exception.assert_not_called()
