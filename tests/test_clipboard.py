import ast
from pathlib import Path
from queue import Queue
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch


class WaylandClipboardTest(unittest.TestCase):
    def setUp(self):
        source = Path(__file__).parents[1] / 'flimsy.py'
        tree = ast.parse(source.read_text(encoding='utf-8'))
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name in {'copy_to_clipboard', 'replaceNow', '_handler_impl'}]
        self.keyboard = Mock()
        self.keyboard._listener.queue = Queue()
        self.log_exception = Mock()
        self.logging = Mock()
        self.data = SimpleNamespace(delay=1, timeout=60, events=[], timer=None, event_buffer_limit=100,
                                    triggers=['ctrl', 'right ctrl', 'command', 'alt gr'], modifiers=set(),
                                    solo_trigger=None, replacements={'ssh example': 'ssh -p 22 example\r'})
        self.keyboard.KEY_DOWN = 'down'
        self.keyboard.KEY_UP = 'up'
        self.keyboard.get_typed_strings = Mock(wraps=lambda events: [
            ''.join(event.name for event in events if event.event_type == 'down' and len(event.name) == 1)
        ])
        context = {
            'subprocess': subprocess, 'WAYLAND_CLIPBOARD': True, 'XWAYLAND_CLIPBOARD': False, 'CLIPBOARD_TIMEOUT_SECONDS': 3,
            'data': self.data, 'sleep': lambda _: None, 'keyboard': self.keyboard,
            'logging': self.logging,
            'log_exception': self.log_exception, 'platform': SimpleNamespace(system=lambda: 'Linux'),
        }
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), 'exec'), context)
        self.context = context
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

    def test_waits_for_focus_after_publishing_the_clipboard(self):
        clock = 0
        focus_restored_at = 0
        text = 'ssh example'
        submitted = []

        def sleep(seconds):
            nonlocal clock
            clock += seconds

        def run(command, **options):
            nonlocal focus_restored_at
            if command[0] == 'wl-paste':
                return subprocess.CompletedProcess(command, 0, b'previous', b'')
            focus_restored_at = clock + 0.4
            return subprocess.CompletedProcess(command, 0)

        def send(key):
            nonlocal text
            if clock < focus_restored_at:
                return
            if key == 'backspace':
                text = text[:-1]
            if key == 'ctrl+shift+v':
                text += 'ssh -p 22 example'
            if key == 'enter':
                submitted.append(text)

        self.context['sleep'] = sleep
        self.keyboard.send.side_effect = send
        with patch.object(subprocess, 'run', side_effect=run):
            self.replace(text, 'ssh -p 22 example\r')
        self.assertEqual(['ssh -p 22 example'], submitted)

    def test_keeps_the_shortcut_when_input_arrives_during_clipboard_setup(self):
        def run(command, **options):
            if command[0] == 'wl-paste':
                return subprocess.CompletedProcess(command, 0, b'previous', b'')
            if options['input'] == b'snippet':
                self.keyboard._listener.queue.put('new input')
            return subprocess.CompletedProcess(command, 0)

        with patch.object(subprocess, 'run', side_effect=run) as run_command:
            self.replace('key', 'snippet\r')
        self.keyboard.send.assert_not_called()
        self.assertEqual(b'previous', run_command.call_args.kwargs['input'])

    def send_events(self, events):
        for name, kind in events:
            self.context['_handler_impl'](SimpleNamespace(name=name, event_type=kind, time=1))

    def test_does_not_expand_a_shortcut_embedded_in_a_longer_word(self):
        self.context['replaceNow'] = Mock()
        for typed, should_expand in [('sssh example', False), ('ssh example', True)]:
            with self.subTest(typed=typed):
                self.context['replaceNow'].reset_mock()
                self.data.events = []
                self.data.timer = None
                self.keyboard.get_typed_strings.return_value = [typed]
                self.send_events([('ctrl', 'down'), ('ctrl', 'up')])
                self.assertEqual(should_expand, self.context['replaceNow'].called)

    def test_ctrl_tap_accepts_a_late_key_release_and_rejects_a_chord(self):
        replace = Mock()
        self.context['replaceNow'] = replace
        self.keyboard.get_typed_strings.return_value = ['ssh example']
        for intervening_events, should_expand in [(['up'], True), (['down', 'up'], False)]:
            with self.subTest(intervening_events=intervening_events):
                replace.reset_mock()
                self.data.events = []
                self.send_events([('ctrl', 'down')] + [('e', kind) for kind in intervening_events] + [('ctrl', 'up')])
                self.assertEqual(should_expand, replace.called)

    def test_tab_separates_shortcut_from_earlier_input(self):
        replace = Mock()
        self.context['replaceNow'] = replace
        self.keyboard.get_typed_strings.side_effect = lambda events: (
            ['earlier', 'ssh example']
            if any(event.name == 'tab' and event.event_type == 'down' for event in events)
            else ['ssh example']
        )
        self.send_events([('tab', 'down'), ('tab', 'up'), ('ctrl', 'down'), ('ctrl', 'up')])
        replace.assert_called_once_with('ssh example', 'ssh -p 22 example\r')

    def test_command_chords_do_not_prefix_the_next_shortcut(self):
        replace = Mock()
        self.context['replaceNow'] = replace
        self.data.replacements = {'alias': 'snippet'}
        for keys in [('ctrl', 'c'), ('ctrl', 'v'), ('ctrl', 'a'), ('right ctrl', 'x'),
                     ('ctrl', 'shift', 's'), ('shift', 'ctrl', 'z'), ('alt', 'f'),
                     ('left windows', 'r'), ('command', 's'), ('ctrl', 'f5'), ('ctrl', 'k', 'd')]:
            for release in (keys, keys[::-1]):
                with self.subTest(keys=keys, release=release):
                    replace.reset_mock()
                    self.data.events = []
                    events = [('t', 'down'), ('t', 'up')]
                    events += [(name, 'down') for name in keys]
                    events += [(name, 'up') for name in release]
                    events += [(name, kind) for name in 'alias' for kind in ('down', 'up')]
                    events += [('ctrl', 'down'), ('ctrl', 'up')]
                    self.send_events(events)
                    replace.assert_called_once_with('alias', 'snippet')

    def test_text_modifiers_preserve_the_shortcut_and_do_not_trigger_it(self):
        replace = Mock()
        self.context['replaceNow'] = replace
        for modifiers, char in [(('shift',), 'A'), (('alt gr',), '@'), (('ctrl', 'alt gr'), '@')]:
            with self.subTest(modifiers=modifiers):
                replace.reset_mock()
                self.data.events = []
                self.data.replacements = {'a' + char: 'snippet'}
                self.send_events([('a', 'down'), ('a', 'up')])
                self.send_events([(key, 'down') for key in modifiers])
                self.send_events([(char, 'down'), (char, 'up')])
                self.send_events([(key, 'up') for key in reversed(modifiers)])
                replace.assert_not_called()
                self.send_events([('ctrl', 'down'), ('ctrl', 'up')])
                replace.assert_called_once_with('a' + char, 'snippet')

    def test_ctrl_with_another_modifier_is_not_a_solo_trigger(self):
        self.context['replaceNow'] = Mock()
        self.keyboard.get_typed_strings.return_value = ['ssh example']
        self.send_events([('shift', 'down'), ('ctrl', 'down'), ('shift', 'up'), ('ctrl', 'up')])
        self.context['replaceNow'].assert_not_called()

    def test_xwayland_clipboard_preserves_text_or_clears_non_text(self):
        self.context['XWAYLAND_CLIPBOARD'] = True
        for previous in ('Grüße\n'.encode(), b''):
            with self.subTest(previous=bool(previous)):
                self.keyboard.send.reset_mock()
                result = subprocess.CompletedProcess(['xsel'], 0, previous, b'')
                complete = subprocess.CompletedProcess(['xsel'], 0)
                with patch.object(subprocess, 'run', side_effect=[result, complete, complete]) as run:
                    self.replace('a', 'snippet')
                options = {'check': True, 'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL, 'timeout': 3}
                self.assertEqual([
                    call(['xsel', '--clipboard', '--output'], capture_output=True, check=True, timeout=3),
                    call(['xsel', '--clipboard', '--input'], input=b'snippet', **options),
                    call(['xsel', '--clipboard', '--input' if previous else '--clear'], input=previous, **options),
                ], run.call_args_list)
                self.assertEqual([call('backspace'), call('ctrl+shift+v')], self.keyboard.send.call_args_list)

    def test_xwayland_clipboard_read_failure_preserves_shortcut(self):
        self.context['XWAYLAND_CLIPBOARD'] = True
        with patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired(['xsel'], 3)):
            self.replace('a', 'snippet')
        self.keyboard.send.assert_not_called()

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
