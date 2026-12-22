import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'skill/scripts/claude-sessions'
loader = importlib.machinery.SourceFileLoader('claude_sessions', str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
cs = importlib.util.module_from_spec(spec)
# never the real snapshots: the module reads both paths once, when it loads
TMP = Path(tempfile.mkdtemp(prefix='claude-sessions-test-'))
unittest.addModuleCleanup(shutil.rmtree, TMP, ignore_errors=True)
with patch.dict(os.environ, {'CLAUDE_SESSIONS_STATE': str(TMP / 'state/session-restore.json'),
                             'CLAUDE_SESSIONS_HISTORY': str(TMP / 'state/session-restore.d')}):
    loader.exec_module(cs)

SID = '11111111-1111-4111-8111-111111111111'


class LaunchFlagsTest(unittest.TestCase):
    def test_keeps_skip_permissions(self):
        self.assertEqual(cs.launch_flags('claude --dangerously-skip-permissions --resume ' + SID),
                         ['--dangerously-skip-permissions'])

    def test_keeps_permission_mode_in_both_spellings(self):
        self.assertEqual(cs.launch_flags('claude --permission-mode plan'), ['--permission-mode', 'plan'])
        self.assertEqual(cs.launch_flags('claude --permission-mode=acceptEdits'), ['--permission-mode=acceptEdits'])

    def test_ignores_lookalikes_and_other_args(self):
        self.assertEqual(cs.launch_flags('claude --allow-dangerously-skip-permissions --model opus'), [])
        self.assertEqual(cs.launch_flags('claude --resume ' + SID), [])


class BuildCmdTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('CLAUDE_SESSIONS_CLAUDE_ARGS', None)

    def test_replays_recorded_flags(self):
        row = {'cwd': '/w/api', 'session': SID, 'flags': ['--dangerously-skip-permissions']}
        self.assertEqual(cs.build_cmd(row),
                         'cd /w/api && claude --dangerously-skip-permissions --resume ' + SID)

    def test_default_args_fill_in_when_nothing_recorded(self):
        os.environ['CLAUDE_SESSIONS_CLAUDE_ARGS'] = '--dangerously-skip-permissions'
        self.assertEqual(cs.build_cmd({'cwd': '/w/api', 'session': SID, 'flags': []}),
                         'cd /w/api && claude --dangerously-skip-permissions --resume ' + SID)
        self.assertEqual(cs.build_cmd({'cwd': '/w/api', 'session': None}),
                         'cd /w/api && claude --dangerously-skip-permissions')

    def test_recorded_flags_beat_the_default(self):
        os.environ['CLAUDE_SESSIONS_CLAUDE_ARGS'] = '--dangerously-skip-permissions'
        row = {'cwd': '/w/api', 'session': SID, 'flags': ['--permission-mode', 'plan']}
        self.assertEqual(cs.build_cmd(row), 'cd /w/api && claude --permission-mode plan --resume ' + SID)

    def test_repeated_flags_are_passed_once(self):
        row = {'cwd': '/w/api', 'session': SID, 'flags': ['--dangerously-skip-permissions'] * 2}
        self.assertEqual(cs.build_cmd(row),
                         'cd /w/api && claude --dangerously-skip-permissions --resume ' + SID)

    def test_dropping_repeats_keeps_values_with_their_flag_and_the_last_one_in_force(self):
        row = {'cwd': '/w/api', 'session': None,
               'flags': ['--permission-mode', 'plan', '--permission-mode', 'acceptEdits', '--permission-mode', 'plan']}
        self.assertEqual(cs.build_cmd(row),
                         'cd /w/api && claude --permission-mode acceptEdits --permission-mode plan')
        os.environ['CLAUDE_SESSIONS_CLAUDE_ARGS'] = '--add-dir /a --add-dir /b'
        self.assertEqual(cs.build_cmd({'cwd': '/w/api', 'session': None}),
                         'cd /w/api && claude --add-dir /a --add-dir /b')

    def test_no_flags_and_no_default_is_unchanged(self):
        self.assertEqual(cs.build_cmd({'cwd': '/w/my api', 'session': SID}),
                         "cd '/w/my api' && claude --resume " + SID)


class SaveDefaultTest(unittest.TestCase):
    """13 Nov 2026: a plain save records only what is open; --merge (the auto-save) keeps older windows."""
    WINDOW = {'pid': 1, 'ppid': 0, 'tty': '/dev/ttys001', 'start': 0, 'cwd': '/w/api',
              'cmd': 'claude', 'resumed': None, 'flags': [], 'session': SID, 'match': 'resume'}
    OLD = {'cwd': '/w/old', 'session': '11111111-2222-3333-4444-555555555555', 'last_seen': 10 ** 12}

    def _save(self, **kw):
        args = type('A', (), dict({'replace': False, 'merge': False, 'keep_hours': 72}, **kw))()
        with patch.object(cs, 'match_sessions', return_value=[dict(self.WINDOW)]), \
                patch.object(cs, 'discover', return_value=[]), \
                patch.object(cs, 'geometry', return_value={}), \
                patch.object(cs, 'load', return_value={'saved': [dict(self.OLD)]}) as load, \
                patch.object(cs.os.path, 'exists', return_value=True), \
                patch.object(cs, 'title', return_value=''), \
                patch.object(cs, 'write_snapshot') as write, \
                patch('builtins.print'):
            cs.cmd_save(args)
        return write.call_args[0][0], load

    def test_plain_save_keeps_only_open_windows(self):
        saved, _ = self._save()
        self.assertEqual([r['session'] for r in saved], [SID])

    def test_merge_keeps_earlier_windows(self):
        saved, _ = self._save(merge=True)
        self.assertEqual(len(saved), 2)
        self.assertFalse(saved[1]['live'])

    def test_auto_save_plist_merges(self):
        self.assertIn('<string>save</string><string>--merge</string>', cs.PLIST_TMPL)


class RestoreClosedTest(unittest.TestCase):
    """20 Nov 2026: after a crash, restore reopened 46 windows when 20 had been open.

    The merged auto-save also remembers windows closed days ago (live: False); restore must leave those closed.
    """
    OPEN = {'cwd': '/w/open', 'session': SID, 'flags': [], 'live': True}
    CLOSED = {'cwd': '/w/closed', 'session': '22222222-2222-4222-8222-222222222222', 'flags': [], 'live': False}
    LEGACY = {'cwd': '/w/legacy', 'session': '33333333-3333-4333-8333-333333333333', 'flags': []}

    def _dry_run(self, rows, **kw):
        args = type('A', (), dict({'source': None, 'include_archived': False, 'include_closed': False,
                                   'latest': False, 'force': False, 'dry_run': True, 'layout': 'none', 'cols': None}, **kw))()
        with patch.object(cs, 'load', return_value={'saved': [dict(r) for r in rows]}), \
                patch.object(cs, 'match_sessions', return_value=[]), \
                patch.object(cs, 'discover', return_value=[]), \
                patch.object(cs, 'resolve_rect', return_value=None), \
                patch.object(cs, 'layout_rects', side_effect=lambda rows, *a, **k: [None] * len(rows)), \
                patch('builtins.print') as out:
            cs.cmd_restore(args)
        return '\n'.join(' '.join(str(a) for a in c.args) for c in out.call_args_list)

    def test_leaves_windows_closed_before_the_snapshot_closed(self):
        # Arrange / Act
        printed = self._dry_run([self.OPEN, self.CLOSED])
        # Assert
        self.assertIn(self.OPEN['session'], printed)
        self.assertNotIn(self.CLOSED['session'], printed)
        self.assertIn('would reopen 1 window', printed)
        self.assertIn('1 window(s) you had already closed', printed)

    def test_include_closed_reopens_them_too(self):
        printed = self._dry_run([self.OPEN, self.CLOSED], include_closed=True)
        self.assertIn(self.CLOSED['session'], printed)
        self.assertIn('would reopen 2 window', printed)

    def test_snapshot_without_live_flags_reopens_everything(self):
        printed = self._dry_run([self.LEGACY])
        self.assertIn(self.LEGACY['session'], printed)

    def test_nothing_open_to_reopen_says_how_to_get_the_closed_ones(self):
        printed = self._dry_run([self.CLOSED])
        self.assertNotIn('would reopen', printed)
        self.assertIn('--include-closed', printed)


class SaveTest(unittest.TestCase):
    def test_save_records_each_windows_flags(self):
        window = {'pid': 1, 'ppid': 0, 'tty': '/dev/ttys001', 'start': 0, 'cwd': '/w/api',
                  'cmd': 'claude --dangerously-skip-permissions --resume ' + SID,
                  'resumed': SID, 'flags': ['--dangerously-skip-permissions'],
                  'session': SID, 'match': 'resume'}
        args = type('A', (), {'replace': True, 'keep_hours': 72})()
        with patch.object(cs, 'match_sessions', return_value=[window]), \
                patch.object(cs, 'discover', return_value=[]), \
                patch.object(cs, 'geometry', return_value={}), \
                patch.object(cs, 'write_snapshot') as write, \
                patch('builtins.print'):
            cs.cmd_save(args)
        saved = write.call_args[0][0]
        self.assertEqual(saved[0]['flags'], ['--dangerously-skip-permissions'])



class Layouts(unittest.TestCase):
    RECT = [0, 0, 1000, 600]

    def test_focus_gives_the_first_window_the_left_sixty_percent(self):
        # Arrange
        rows = [{}] * 4
        # Act
        rects = cs.layout_rects(rows, 'focus', rect=self.RECT)
        # Assert
        self.assertEqual(rects[0], [4, 4, 596, 596])
        self.assertTrue(all(r[0] >= 600 for r in rects[1:]))  # the rest share the right strip
        self.assertEqual([r[1] for r in rects[1:]], [4, 204, 404])  # stacked, one above the other

    def test_focus_with_one_window_is_just_the_grid(self):
        self.assertEqual(cs.layout_rects([{}], 'focus', rect=self.RECT), [[4, 4, 996, 596]])

    def test_columns_puts_every_window_side_by_side(self):
        rects = cs.layout_rects([{}] * 3, 'columns', rect=[0, 0, 900, 600])
        self.assertEqual([r[0] for r in rects], [4, 304, 604])
        self.assertTrue(all(r[3] == 596 for r in rects))


def area(r):
    return (r[2] - r[0]) * (r[3] - r[1])


def covers(rects, rect, gap=4):
    """The tiles, grown back by the gap, fill rect exactly: no holes, no overlaps."""
    grown = [[r[0] - gap, r[1] - gap, r[2] + gap, r[3] + gap] for r in rects]
    if sum(area(g) for g in grown) != area(rect):
        return False
    for i, a in enumerate(grown):
        for b in grown[i + 1:]:
            if min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1]):
                return False
    return all(rect[0] <= g[0] and g[2] <= rect[2] and rect[1] <= g[1] and g[3] <= rect[3] for g in grown)


class Tiling(unittest.TestCase):
    SCREEN = [0, 25, 2560, 1415]

    def test_grid_leaves_no_empty_cells(self):
        for n, cols in ((5, 3), (7, 3), (3, 2), (17, 5)):
            rects = cs.layout_rects([{}] * n, 'grid', cols=cols, rect=self.SCREEN)
            self.assertEqual(len(rects), n)
            self.assertTrue(covers(rects, self.SCREEN), (n, cols))

    def test_smart_gives_the_window_used_last_the_most_room_and_fills_the_screen(self):
        rects = cs.layout_rects([{}] * 4, 'smart', rect=self.SCREEN)
        areas = [area(r) for r in rects]
        self.assertEqual(areas, sorted(areas, reverse=True))
        self.assertGreater(areas[0], 1.5 * areas[-1])
        self.assertEqual(rects[0][:2], [4, 29])  # top left
        self.assertTrue(covers(rects, self.SCREEN))

    def test_smart_evens_out_when_there_is_no_room(self):
        small = [0, 0, 1440, 900]
        rects = cs.layout_rects([{}] * 9, 'smart', rect=small)
        self.assertTrue(covers(rects, small))
        self.assertTrue(all(r[2] - r[0] >= 400 and r[3] - r[1] >= 200 for r in rects))
        self.assertEqual(len({area(r) for r in rects}), 1)  # a plain grid: 9 equal tiles

    def test_each_window_stays_on_its_screen(self):
        screens = [{'name': 'Studio', 'rect': [0, 30, 2560, 1380]},
                   {'name': 'LG', 'rect': [2560, 110, 5120, 1550]}]
        wins = [{'id': 'a', 'bounds': [3000, 200, 3800, 900]}, {'id': 'b', 'bounds': [100, 100, 900, 700]},
                {'id': 'c', 'bounds': [5300, 300, 5900, 800]}, {'id': 'd'}]
        groups = cs.split_by_display(wins, screens)
        self.assertEqual([[w['id'] for w in g] for _, g in groups], [['b', 'd'], ['a', 'c']])
        self.assertEqual(cs.split_by_display(wins, []), [(None, wins)])

    def test_smart_arrange_puts_the_frontmost_window_first(self):
        wins = [{'tty': '/dev/ttys001', 'cwd': '/w/old'}, {'tty': '/dev/ttys002', 'cwd': '/w/front'}]
        geo = {'/dev/ttys001': {'term': 'iTerm2', 'bounds': [0, 0, 800, 600], 'z': 3},
               '/dev/ttys002': {'term': 'iTerm2', 'bounds': [800, 0, 1600, 600], 'z': 0}}
        args = type('A', (), {'mode': 'smart', 'busy_first': False, 'cols': None, 'rect': None,
                              'display': None, 'dry_run': True})()
        with patch.object(cs, 'match_sessions', return_value=wins), patch.object(cs, 'discover', return_value=[]), \
                patch.object(cs, 'geometry', return_value=geo), patch.object(cs, 'terminal_app', return_value='iTerm2'), \
                patch.object(cs, 'displays', return_value=[{'name': 'Studio', 'rect': [0, 25, 2560, 1415]}]), \
                patch('builtins.print') as out:
            cs.arrange_once(args)
        lines = [c.args[0] for c in out.call_args_list if c.args and '->' in str(c.args[0])]
        self.assertIn('/w/front', lines[0])
        first, second = [eval(line.split('->')[1]) for line in lines]
        self.assertGreater(area(first), area(second))


class Displays(unittest.TestCase):
    SCREENS = [{'name': 'Studio', 'rect': [0, 30, 2560, 1380]},
               {'name': 'LG HDR 4K', 'rect': [2560, 110, 5120, 1550]}]

    def test_screen_rect_flips_appkit_coordinates(self):
        # Arrange: a display to the right whose bottom sits 110 px below the main one's
        sc = {'name': 'LG', 'x': 2560, 'y': -110, 'w': 2560, 'h': 1440}
        # Act
        rect = cs.screen_rect(sc, 1440)['rect']
        # Assert
        self.assertEqual(rect, [2560, 110, 5120, 1550])

    def test_display_rect_by_main_number_or_name(self):
        self.assertEqual(cs.display_rect('main', self.SCREENS), [0, 30, 2560, 1380])
        self.assertEqual(cs.display_rect('2', self.SCREENS), [2560, 110, 5120, 1550])
        self.assertEqual(cs.display_rect('lg', self.SCREENS), [2560, 110, 5120, 1550])
        self.assertIsNone(cs.display_rect('3', self.SCREENS))
        self.assertIsNone(cs.display_rect('dell', self.SCREENS))


def sid(n):
    return '%08d-0000-4000-8000-000000000000' % n


class Machine(unittest.TestCase):
    """A pretend Mac: windows open and close, it crashes, the auto-save runs. Snapshots are real files in TMP."""

    def setUp(self):
        shutil.rmtree(TMP, ignore_errors=True)
        (TMP / 'live').mkdir(parents=True)
        self.clock = 1_800_000_000
        self.open = []          # the numbers of the windows open now
        self.positions = True   # does the terminal answer when asked where its windows are?
        self.running = {'login': 1000, 'iTerm2': 1005}
        self.reopened = []
        self.refuses = set()    # windows the terminal fails to open
        self.broken = set()     # windows whose terminal opens, but claude stops at once with an error
        self.fresh = set()      # windows with no conversation yet
        self.on_open = lambda n: None
        for target, name, new in (
                (cs, 'PROJ', str(TMP / 'projects')),
                (cs.namer, 'LIVE_DIR', str(TMP / 'live')),
                (cs, 'discover', lambda: []),
                (cs, 'match_sessions', lambda _: [self.window(n) for n in self.open]),
                (cs, 'geometry', self.geometry),
                (cs, 'terminal_app', lambda: 'iTerm2'),
                (cs, 'open_window', self.open_window),
                (cs.time, 'time', lambda: self.clock),
                (cs.time, 'sleep', self.sleep)):
            p = patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)
        # create=True: so the same cases can be run against a version that has no session mark
        p = patch.object(cs, 'session_mark', lambda: dict(self.running), create=True)
        p.start()
        self.addCleanup(p.stop)

    def window(self, n):
        f = TMP / 'projects' / ('-w-%d' % n) / (sid(n) + '.jsonl')
        f.parent.mkdir(parents=True, exist_ok=True)
        f.touch()
        return {'pid': n, 'tty': '/dev/ttys%03d' % n, 'cwd': '/w/%d' % n, 'cmd': 'claude', 'flags': [],
                'session': None if n in self.fresh else sid(n), 'match': 'fresh' if n in self.fresh else 'resume'}

    def geometry(self):
        return {'/dev/ttys%03d' % n: {'term': 'iTerm2', 'bounds': [n, n, n + 500, n + 300], 'z': 0}
                for n in self.open} if self.positions else {}

    def sleep(self, seconds):
        self.clock += seconds

    def open_window(self, term, command, bounds, tabs=False):
        n = int(re.match(r'cd /w/(\d+) ', command)[1])
        if n in self.refuses:
            return False, 'timed out'
        if n not in self.broken:
            self.open.append(n)
        self.reopened.append((n, bounds))
        self.on_open(n)
        return True, '/dev/ttys%03d' % n

    def run_cli(self, *argv):
        with patch.object(cs.sys, 'argv', ['claude-sessions', *argv]), patch('builtins.print') as out:
            cs.main()
        return '\n'.join(' '.join(str(a) for a in c.args) for c in out.call_args_list)

    def auto_save(self, times=1):
        for _ in range(times):
            self.clock += 600
            self.run_cli('save', '--merge')

    def crash(self, then_open=(), logout=True):
        self.clock += 60
        self.running = {'login': self.clock if logout else self.running['login'], 'iTerm2': self.clock + 5}
        self.open = list(then_open)

    def newest(self):
        return json.loads(Path(cs.STATE).read_text())


class RestoreAfterCrashTest(Machine):
    """22 Dec 2026: after a logout the first auto-save marked all 18 lost windows closed, so plain restore
    brought back almost nothing, and the good snapshot was due to be deleted five hours later."""
    BEFORE = list(range(1, 19))

    def crash_with_18_open(self):
        self.open = list(self.BEFORE)
        self.auto_save(2)
        self.good = Path(cs.HISTDIR) / ('%d.json' % self.newest()['saved_at'])
        self.crash(then_open=[21, 22, 23, 24])

    def test_dry_run_lists_the_18_and_says_which_snapshot(self):
        self.crash_with_18_open()
        self.auto_save(3)
        printed = self.run_cli('restore', '--dry-run')
        self.assertIn('would reopen 18 window(s)', printed)
        for n in self.BEFORE:
            self.assertIn(sid(n), printed)
        when = cs.time.strftime('%Y-%m-%d %H:%M', cs.time.localtime(int(self.good.stem)))
        self.assertIn('using the snapshot from %s, with 18 window(s) open' % when, printed)
        self.assertIn('before the last crash, logout or restart', printed)
        self.assertIn('--latest', printed)

    def test_windows_come_back_in_their_places(self):
        self.crash_with_18_open()
        self.auto_save()
        self.run_cli('restore')
        self.assertEqual(self.reopened, [(n, [n, n, n + 500, n + 300]) for n in self.BEFORE])

    def test_snapshot_outlives_40_more_saves(self):
        self.crash_with_18_open()
        self.auto_save(40)
        self.assertTrue(self.good.exists())
        self.assertEqual(len(cs.history()), cs.KEEP_HISTORY + 1)
        self.assertIn('would reopen 18 window(s)', self.run_cli('restore', '--dry-run'))

    def test_second_restore_reopens_nothing_even_after_closing_some_by_hand(self):
        self.crash_with_18_open()
        self.auto_save()
        self.run_cli('restore')
        self.assertEqual(len(self.reopened), 18)
        self.assertIn('nothing to reopen', self.run_cli('restore'))
        self.auto_save()
        self.open.remove(3)
        self.auto_save()
        self.assertIn('nothing to reopen', self.run_cli('restore'))
        self.assertEqual(len(self.reopened), 18)

    def test_once_used_the_snapshot_is_pruned_like_any_other(self):
        self.crash_with_18_open()
        self.auto_save()
        self.run_cli('restore')
        self.auto_save(40)
        self.assertFalse(self.good.exists())
        self.assertEqual(len(cs.history()), cs.KEEP_HISTORY)

    def test_a_dry_run_does_not_use_it_up(self):
        self.crash_with_18_open()
        self.auto_save()
        self.run_cli('restore', '--dry-run')
        self.assertIn('would reopen 18 window(s)', self.run_cli('restore', '--dry-run'))

    def test_after_7_days_it_is_let_go(self):
        self.crash_with_18_open()
        self.auto_save(31)
        self.clock += 7 * 86400
        self.assertIn('nothing to reopen', self.run_cli('restore', '--dry-run'))
        self.auto_save()
        self.assertFalse(self.good.exists())

    def test_latest_is_the_old_behaviour(self):
        self.crash_with_18_open()
        self.auto_save()
        printed = self.run_cli('restore', '--latest', '--dry-run')
        self.assertIn('nothing to reopen', printed)
        self.assertIn('with 4 window(s) open', printed)

    def test_restore_before_the_first_save_counts_as_using_it(self):
        self.crash_with_18_open()
        self.assertNotIn('--latest', self.run_cli('restore'))   # it is the newest one
        self.assertEqual(len(self.reopened), 18)
        self.auto_save()
        self.open.remove(3)
        self.auto_save()
        self.assertIn('nothing to reopen', self.run_cli('restore'))

    def test_windows_that_fail_to_open_are_retried_from_the_same_snapshot(self):
        self.crash_with_18_open()
        self.auto_save()
        self.refuses = {5, 6}
        self.assertIn('FAILED to reopen 2', self.run_cli('restore'))
        self.auto_save()
        self.refuses = set()
        self.run_cli('restore')
        self.assertEqual([n for n, _ in self.reopened[-2:]], [5, 6])

    def test_auto_save_in_the_middle_of_a_restore(self):
        self.crash_with_18_open()
        self.on_open = lambda n: self.auto_save() if n == 9 else None
        self.run_cli('restore')
        self.auto_save()
        self.open.remove(3)
        self.auto_save()
        self.assertEqual(sorted(n for n, _ in self.reopened), self.BEFORE)
        self.assertIn('nothing to reopen', self.run_cli('restore'))

    def test_terminal_app_restart_without_a_logout(self):
        self.open = [1, 2, 3]
        self.auto_save()
        self.crash(then_open=[9], logout=False)
        self.auto_save()
        self.assertIn('would reopen 3 window(s)', self.run_cli('restore', '--dry-run'))

    def test_windows_closed_by_hand_stay_closed(self):
        self.open = [1, 2, 3]
        self.auto_save()
        self.open = [1]
        self.auto_save()
        self.assertIn('nothing to reopen', self.run_cli('restore', '--dry-run'))

    def test_quitting_the_other_terminal_app_is_not_a_crash(self):
        self.running['Terminal'] = 2000
        self.open = [1, 2, 3]
        self.auto_save()
        del self.running['Terminal']
        self.open = [1]
        self.auto_save()
        self.assertIn('nothing to reopen', self.run_cli('restore', '--dry-run'))

    def test_snapshots_from_before_the_session_mark_do_not_look_like_a_crash(self):
        self.open = [1, 2, 3]
        self.auto_save()
        doc = self.newest()
        doc.pop('mark', None)
        Path(cs.STATE).write_text(json.dumps(doc))
        self.open = [1]
        self.auto_save()
        self.assertIn('nothing to reopen', self.run_cli('restore', '--dry-run'))

    def test_a_second_crash_points_at_the_set_never_restored(self):
        self.crash_with_18_open()
        self.auto_save(2)
        self.crash(then_open=[31])
        self.auto_save()
        printed = self.run_cli('restore')
        self.assertEqual([n for n, _ in self.reopened], [21, 22, 23, 24])
        self.assertIn('18 window(s)', printed)
        self.assertIn('claude-sessions restore --source %s' % self.good, printed)
        # a second plain restore still opens nothing by itself; the command it printed does
        self.run_cli('restore')
        self.assertEqual(len(self.reopened), 4)
        self.run_cli('restore', '--source', str(self.good))
        self.assertEqual(len(self.reopened), 22)
        self.assertNotIn('--source', self.run_cli('restore'))

    def test_conversations_archived_since_the_crash_stay_closed(self):
        self.crash_with_18_open()
        self.auto_save()
        self.run_cli('archive', sid(7))
        printed = self.run_cli('restore', '--dry-run')
        self.assertIn('would reopen 17 window(s)', printed)
        self.assertNotIn(sid(7), printed)

    def test_archiving_before_the_first_save_does_not_hide_the_crash(self):
        self.crash_with_18_open()
        self.run_cli('archive', sid(7))
        self.auto_save()
        self.assertIn('would reopen 17 window(s)', self.run_cli('restore', '--dry-run'))

    def offered(self, *argv):
        """{window: position} that a dry run would reopen, having checked that it changed nothing on disk."""
        def disk():
            return {str(f): f.read_bytes() for f in (TMP / 'state').rglob('*') if f.is_file()}
        before = disk()
        lines = [l for l in self.run_cli('restore', '--dry-run', *argv).splitlines() if '--resume ' in l]
        self.assertEqual(disk(), before)
        return {int(l.split('--resume ')[1][:8]): json.loads(l.split('@ ')[1]) if '@ ' in l else None for l in lines}

    def assert_offered_after_another_crash(self, windows):
        """Lose everything now, before any auto-save: the same windows are offered before and after the next one."""
        expected = {n: [n, n, n + 500, n + 300] for n in windows}
        self.crash()
        self.assertEqual(self.offered(), expected)
        self.open = [31]
        self.auto_save()
        self.assertEqual(self.offered(), expected)

    def test_second_crash_before_the_next_save(self):
        self.crash_with_18_open()
        self.auto_save()
        self.run_cli('restore')
        self.assert_offered_after_another_crash(self.BEFORE + [21, 22, 23, 24])
        self.run_cli('restore')
        self.assertEqual(sorted(self.open), self.BEFORE + [21, 22, 23, 24, 31])
        self.assertIn('nothing to reopen', self.run_cli('restore'))

    def test_second_crash_when_nothing_was_saved_since_the_first(self):
        self.crash_with_18_open()
        self.run_cli('restore')
        self.assert_offered_after_another_crash(self.BEFORE + [21, 22, 23, 24])

    def test_second_crash_after_a_source_or_include_closed_restore(self):
        for argv in (['--source', '1'], ['--include-closed']):
            with self.subTest(argv):
                shutil.rmtree(TMP / 'state', ignore_errors=True)
                self.crash_with_18_open()
                self.auto_save()
                self.run_cli('restore', *argv)
                self.assert_offered_after_another_crash(self.BEFORE + [21, 22, 23, 24])

    def test_second_crash_after_reopening_them_all_by_hand(self):
        self.crash_with_18_open()
        self.auto_save()
        self.open += self.BEFORE
        self.assertIn('nothing to reopen', self.run_cli('restore'))
        self.assert_offered_after_another_crash(self.BEFORE + [21, 22, 23, 24])

    def test_second_crash_after_an_auto_save_in_the_middle_of_the_restore(self):
        for saved_before in (0, 1):
            with self.subTest(saved_before=saved_before):
                shutil.rmtree(TMP / 'state', ignore_errors=True)
                self.crash_with_18_open()
                self.auto_save(saved_before)
                self.on_open = lambda n: self.run_cli('save', '--merge') if n == 9 else None
                self.run_cli('restore')
                self.assert_offered_after_another_crash(self.BEFORE + [21, 22, 23, 24])

    def test_auto_save_that_looked_mid_restore_but_writes_after_it(self):
        self.crash_with_18_open()
        self.auto_save()
        state = {'inside': False}

        def slow_geometry():        # the save has listed the windows; the whole restore happens before it writes
            if not state['inside']:
                state['inside'] = True
                self.run_cli('restore')
            return self.geometry()
        with patch.object(cs, 'geometry', slow_geometry):
            self.run_cli('save', '--merge')
        self.assertEqual(len(self.reopened), 18)
        self.assert_offered_after_another_crash(self.BEFORE + [21, 22, 23, 24])

    def test_auto_save_before_the_reopened_windows_have_started(self):
        self.crash_with_18_open()
        self.auto_save()
        self.run_cli('restore')
        starting, self.open = self.open, [21, 22, 23, 24, 1, 2]
        self.run_cli('save', '--merge')
        self.open = starting
        self.assert_offered_after_another_crash(self.BEFORE + [21, 22, 23, 24])

    def test_save_soon_after_a_second_crash_does_not_count_the_lost_windows_as_open(self):
        self.crash_with_18_open()
        self.auto_save()
        self.run_cli('restore')
        self.crash(then_open=[31], logout=False)
        self.clock -= 50        # within the time allowed for a reopened window to start
        self.run_cli('save', '--merge')
        self.assertEqual([r['session'] for r in self.newest()['saved'] if r['live']], [sid(31)])
        self.assertEqual(sorted(self.offered()), self.BEFORE + [21, 22, 23, 24])

    def test_reopened_then_closed_by_hand_stays_closed_once_a_save_has_looked(self):
        self.crash_with_18_open()
        self.auto_save()
        self.run_cli('restore')
        self.open.remove(3)
        self.auto_save()
        self.assertEqual(self.offered(), {})
        self.assert_offered_after_another_crash([n for n in self.BEFORE if n != 3] + [21, 22, 23, 24])

    def test_second_crash_after_a_restore_with_failures(self):
        for saved_before in (0, 1):
            with self.subTest(saved_before=saved_before):
                shutil.rmtree(TMP / 'state', ignore_errors=True)
                self.crash_with_18_open()
                self.auto_save(saved_before)
                self.refuses = {5, 6}
                self.run_cli('restore')
                self.refuses = set()
                self.assertEqual(sorted(self.offered()), [5, 6])    # no crash: the same snapshot is retried
                self.crash()
                opened = [n for n in self.BEFORE if n not in (5, 6)] + [21, 22, 23, 24]
                self.assertEqual(sorted(self.offered()), sorted(opened))
                printed = self.run_cli('restore', '--dry-run')
                self.assertIn('(2 window(s) lost in an earlier crash', printed)
                self.assertIn('--source %s' % self.good, printed)

    def test_the_position_kept_is_where_the_window_was_put(self):
        self.open = [1, 2]
        self.auto_save()
        self.crash()
        self.run_cli('restore', '--layout', 'columns', '--rect', '0,0,1000,600')
        self.crash()
        self.assertEqual(self.offered(), {1: [4, 4, 496, 596], 2: [504, 4, 996, 596]})

    def test_include_closed_still_uses_the_newest_snapshot(self):
        self.crash_with_18_open()
        self.auto_save()
        printed = self.run_cli('restore', '--include-closed')
        self.assertIn('using the latest snapshot', printed)
        self.assertEqual(len(self.reopened), 18)
        self.open.remove(3)
        self.auto_save()
        self.assertIn('nothing to reopen', self.run_cli('restore'))


class StillToRestoreTest(Machine):
    """Review of 22 Dec 2026: the snapshot from before a crash was used, or not, as a whole. Restore reopened windows
    closed on purpose since, and forgot windows in which claude never started. Now each window is tracked."""

    def crash_with(self, *windows, then_open=(9,)):
        self.open = list(windows)
        self.auto_save(2)
        self.good = Path(cs.HISTDIR) / ('%d.json' % self.newest()['saved_at'])
        self.crash(then_open=then_open)

    def offered(self, *argv):
        lines = [l for l in self.run_cli('restore', '--dry-run', *argv).splitlines() if '  cd /w/' in l]
        return sorted(int(re.search(r'cd /w/(\d+) ', l)[1]) for l in lines)

    def restored(self, *argv):
        already = len(self.reopened)
        printed = self.run_cli('restore', *argv)
        return sorted(n for n, _ in self.reopened[already:]), printed

    # ---- windows closed on purpose since the crash

    def test_reopened_by_hand_then_closed_stays_closed(self):
        self.crash_with(1, 2, 3, 4, 5, 6)
        self.auto_save()
        self.open += [1, 2, 3, 4, 5, 6]
        self.auto_save()
        self.open = [1, 2, 3, 4, 9]
        self.auto_save(3)
        self.assertEqual(self.offered(), [])

    def test_some_reopened_by_hand_leaves_only_the_others(self):
        self.crash_with(1, 2, 3)
        self.auto_save()
        self.open.append(1)
        self.auto_save()
        self.open.remove(1)
        self.auto_save()
        printed = self.run_cli('restore', '--dry-run')
        self.assertEqual(self.offered(), [2, 3])
        self.assertIn('3 window(s) open, 2 still to restore', printed)
        self.assertIn('1 window(s) you had already closed left closed', printed)

    def test_when_one_terminal_app_quits_only_its_windows_come_back(self):
        self.running['Terminal'] = 2000
        self.open = [1, 2, 3, 4, 5, 6]
        apps = {n: {'term': 'Terminal' if n == 6 else 'iTerm2', 'bounds': [n, n, 99, 99], 'z': 0} for n in self.open}
        with patch.object(cs, 'geometry', lambda: {'/dev/ttys%03d' % n: apps[n] for n in self.open}):
            self.auto_save()
            del self.running['Terminal']
            self.open = [1, 2, 3, 4, 5]
            self.assertEqual(self.offered(), [6])       # before a save has looked
            self.auto_save()
            self.open = [1]
            self.auto_save(40)
            self.assertEqual(self.restored()[0], [6])

    def test_closing_a_restored_window_while_another_failed(self):
        self.crash_with(1, 2, 3, 4, 5, 6)
        self.auto_save()
        self.refuses = {6}
        self.restored()
        self.open.remove(2)
        self.auto_save(2)
        self.refuses = set()
        self.assertEqual(self.restored()[0], [6])

    def test_reopened_by_hand_and_seen_only_by_a_restore(self):
        self.crash_with(1, 2, 3)                # nothing is saved between the crash and the restore
        self.open += [1, 2, 3]
        self.assertIn('nothing to reopen', self.run_cli('restore'))
        self.open.remove(2)
        self.auto_save()
        self.assertEqual(self.offered(), [])

    # ---- a terminal that opens is not yet a restored window

    def test_claude_never_starting_is_said_and_retried(self):
        self.crash_with(1, 2, 3, 4, 5, 6)
        self.auto_save()
        self.broken = {1, 2, 3, 4, 5, 6}
        printed = self.restored()[1]
        self.assertIn('claude has NOT STARTED in 6 of them', printed)
        self.auto_save(40)
        self.assertTrue(self.good.exists())
        self.broken = set()
        self.assertEqual(self.restored()[0], [1, 2, 3, 4, 5, 6])
        self.assertEqual(self.offered(), [])

    def test_only_the_windows_that_did_not_start_are_named_and_retried(self):
        self.crash_with(1, 2, 3)                # also when the restore comes before the first save
        self.broken = {2}
        named = self.restored()[1].split('NOT STARTED in 1 of them')[1]
        self.assertIn('/w/2 ', named)
        self.assertNotIn('/w/1 ', named)
        self.auto_save(2)
        self.assertEqual(self.offered(), [2])

    def test_starting_after_restore_has_stopped_looking_counts(self):
        self.crash_with(1, 2)
        self.auto_save()
        self.broken = {2}
        self.restored()
        self.open.append(2)                     # it was only slow
        self.auto_save()
        self.open.remove(2)
        self.auto_save()
        self.assertEqual(self.offered(), [])

    def test_the_same_without_a_crash(self):
        for problem in ('broken', 'refuses'):
            with self.subTest(problem):
                shutil.rmtree(TMP / 'state', ignore_errors=True)
                self.open = [1, 2, 3]
                self.auto_save()
                self.open = [1]
                setattr(self, problem, {3})
                self.assertEqual(self.restored()[0], [2, 3] if problem == 'broken' else [2])
                self.auto_save(2)
                setattr(self, problem, set())
                printed = self.run_cli('restore', '--dry-run')
                self.assertIn('the last restore from it did not finish', printed)
                self.assertEqual(self.offered(), [3])

    def test_a_restore_stopped_while_it_watches_forgets_nothing(self):
        self.crash_with(1, 2)
        self.auto_save()
        self.broken = {1, 2}
        with patch.object(cs, 'watch_start', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.run_cli('restore')
        self.auto_save(2)
        self.assertEqual(self.offered(), [1, 2])

    # ---- two crashes

    def test_the_older_set_never_comes_back_unasked(self):
        self.crash_with(1, 2, 3, 4, 5, 6, then_open=[7])
        self.auto_save()
        self.crash(then_open=[9])
        self.auto_save()
        self.assertEqual(self.restored()[0], [7])
        self.auto_save(80)
        opened, printed = self.restored()
        self.assertEqual(opened, [])
        self.assertIn('6 window(s) lost in an earlier crash', printed)
        self.assertEqual(self.restored('--source', str(self.good))[0], [1, 2, 3, 4, 5, 6])
        self.auto_save(40)                      # nothing waits any more, so both are pruned
        self.assertEqual(len(cs.history()), cs.KEEP_HISTORY)

    def test_an_explicit_restore_does_not_hide_the_set_that_waits(self):
        self.crash_with(1, 2, 3)
        self.auto_save()
        self.open.append(4)
        self.auto_save()
        self.open.remove(4)
        self.assertEqual(self.restored('--latest')[0], [4])
        self.assertEqual(self.offered(), [1, 2, 3])

    def test_the_hint_says_when_its_command_reopens_more(self):
        self.crash_with(1, 2, 3, then_open=[1, 7])
        self.auto_save()
        self.crash(then_open=[9])
        self.auto_save()
        printed = self.restored()[1]
        self.assertIn('2 window(s) lost in an earlier crash', printed)
        self.assertNotIn('also reopens', printed)
        self.open.remove(1)
        self.auto_save()
        self.assertIn('also reopens 1 you have closed since', self.run_cli('restore', '--dry-run'))

    # ---- the login and terminal start times can't be read

    def test_first_save_after_a_crash_cannot_read_the_mark(self):
        for argv in (['save', '--merge'], ['save']):
            with self.subTest(argv):
                shutil.rmtree(TMP / 'state', ignore_errors=True)
                self.crash_with(1, 2, 3, 4, 5, 6)
                self.clock += 600
                with patch.object(cs, 'session_mark', return_value=None):
                    self.assertIn('could not tell whether 6 missing window(s)', self.run_cli(*argv))
                self.assertEqual(self.offered(), [1, 2, 3, 4, 5, 6])
                self.auto_save(40)
                self.assertEqual(self.offered(), [1, 2, 3, 4, 5, 6])

    def test_closed_by_hand_is_settled_by_the_next_save_that_can_read_it(self):
        self.open = [1, 2]
        self.auto_save()
        self.open = [1]
        with patch.object(cs, 'session_mark', return_value=None):
            self.auto_save()
        self.auto_save()
        self.assertEqual(self.offered(), [])

    def test_a_crash_while_a_save_is_looking(self):
        def dies_after(wins):
            self.crash(then_open=[9])
            return wins
        for sees_them in (True, False):         # the windows go just after, or just before, it has listed them
            with self.subTest(sees_them=sees_them):
                shutil.rmtree(TMP / 'state', ignore_errors=True)
                self.open = [1, 2, 3]
                self.auto_save()
                found = [self.window(n) for n in ([1, 2, 3] if sees_them else [9])]
                with patch.object(cs, 'match_sessions', lambda _: dies_after(found)):
                    self.run_cli('save', '--merge')
                self.auto_save()
                self.assertEqual(self.offered(), [1, 2, 3])

    # ---- archived since the crash

    def test_archived_since_the_crash_stays_closed_whatever_is_saved_after(self):
        for hours, argv in ((0, ['save']), (73, ['save', '--merge'])):     # either way its row is dropped
            shutil.rmtree(TMP / 'state', ignore_errors=True)
            self.crash_with(1, 2, 3)
            self.auto_save()
            self.run_cli('archive', sid(2))
            self.clock += 60 + hours * 3600
            self.run_cli(*argv)
            self.assertNotIn(sid(2), [r['session'] for r in self.newest()['saved']])
            self.assertEqual(self.offered(), [1, 3])

    def test_archive_and_undo_reach_a_window_the_newest_snapshot_has_dropped(self):
        self.crash_with(1, 2, 3)
        self.run_cli('save')
        self.clock += 60
        self.run_cli('save')
        self.assertIn('archived 1 conversation(s)', self.run_cli('archive', sid(2)))
        self.assertEqual(self.offered(), [1, 3])
        self.assertIn('un-archived 1 conversation(s)', self.run_cli('archive', '--undo', sid(2)))
        self.assertEqual(self.offered(), [1, 2, 3])

    # ---- a save and a restore at the same time

    def test_a_restore_cannot_slip_between_a_saves_last_read_and_its_write(self):
        probe = ("import fcntl, sys\n"
                 "try: fcntl.flock(open(sys.argv[1], 'w'), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                 "except BlockingIOError: print('locked')")
        def is_locked():
            return 'locked' in subprocess.run([sys.executable, '-c', probe, cs.STATE + '.lock'],
                                              capture_output=True, text=True).stdout
        during, real = [], cs.write_json

        def write_json(doc, path):
            during.append(is_locked())
            real(doc, path)
        with patch.object(cs, 'write_json', write_json):
            self.crash_with(1, 2)
            self.auto_save()
            self.run_cli('archive', sid(2))
            self.run_cli('restore')
        self.assertGreater(len(during), 8)
        self.assertTrue(all(during))
        self.assertFalse(is_locked())

    def test_a_save_reads_the_snapshot_again_once_it_holds_the_lock(self):
        self.crash_with(1, 2, 3)
        self.auto_save()
        real, state = cs.snapshot_lock, {'inside': False}

        def slow_lock():                        # the whole restore happens while the save waits for the lock
            if not state['inside']:
                state['inside'] = True
                self.run_cli('restore')
            return real()
        with patch.object(cs, 'snapshot_lock', slow_lock):
            self.run_cli('save', '--merge')
        self.crash()
        self.assertEqual(self.offered(), [1, 2, 3, 9])

    def test_two_saves_do_not_share_a_temporary_file(self):
        names = []
        with patch.object(cs.os, 'replace', lambda a, b: names.append(a)):
            for pid in (11, 12):
                with patch.object(cs.os, 'getpid', return_value=pid):
                    cs.write_json({}, str(TMP / 'x.json'))
        self.assertEqual(len(set(names)), 2)

    # ---- windows with no conversation yet

    def test_a_fresh_window_comes_back_with_the_others_and_survives_a_second_crash(self):
        self.fresh = {2}
        self.crash_with(1, 2)
        self.auto_save()
        self.assertEqual(self.restored()[0], [1, 2])
        self.crash()
        self.assertEqual(self.offered(), [1, 2, 9])
        self.open = [8]
        self.auto_save()
        self.assertEqual(self.restored()[0], [1, 2, 9])
        self.auto_save(2)
        self.assertEqual(self.offered(), [])

    def test_a_fresh_window_restored_to_another_tty_is_not_offered_twice(self):
        self.fresh = {2}
        self.open = [1, 2]
        self.auto_save()
        self.open = [1]
        real = self.open_window
        with patch.object(cs, 'open_window', lambda *a, **k: (real(*a, **k)[0], '/dev/ttys777')), \
                patch.object(cs, 'watch_start', lambda rows, began: {cs.key(r) for r in rows}):
            self.assertEqual(self.restored()[0], [2])
        self.crash()
        self.assertEqual(self.offered(), [1, 2])

    def test_a_fresh_window_that_has_begun_its_conversation_is_not_lost(self):
        self.fresh = {2}
        self.open = [1, 2]
        self.auto_save()
        self.crash(then_open=[2, 9])
        self.fresh = set()
        self.auto_save()
        self.assertEqual(self.offered(), [1])

    def test_losing_only_a_fresh_window_does_not_hide_an_earlier_crash(self):
        self.fresh = {7}
        self.crash_with(1, 2, 3, then_open=[7])
        self.auto_save()
        self.crash(then_open=[9])
        self.auto_save()
        self.assertEqual(self.offered(), [1, 2, 3])


class PositionTest(Machine):
    """22 Dec 2026: with the Mac busy, iTerm took over 30 seconds to answer and every position was saved as none."""

    def rows(self):
        return {int(r['session'][:8]): r for r in self.newest()['saved']}

    def test_a_timeout_keeps_the_last_known_position(self):
        for argv in (['save'], ['save', '--merge']):
            self.open, self.positions = [1, 2], True
            self.run_cli('save')
            read_at = self.clock
            self.positions = False
            for _ in range(2):      # carried over twice, still dated when it was read
                self.clock += 1200
                printed = self.run_cli(*argv)
            self.assertEqual(self.rows()[2]['bounds'], [2, 2, 502, 302])
            self.assertEqual(self.rows()[2]['term'], 'iTerm2')
            self.assertEqual(self.rows()[2]['bounds_at'], read_at)
            self.assertIn('kept the last known one for 2 window(s)', printed)

    def test_a_fresh_reading_wins(self):
        self.open = [1]
        self.run_cli('save')
        self.clock += 600
        moved = {'/dev/ttys001': {'term': 'iTerm2', 'bounds': [9, 9, 99, 99], 'z': 0}}
        with patch.object(cs, 'geometry', return_value=moved):
            self.run_cli('save')
        self.assertEqual(self.rows()[1]['bounds'], [9, 9, 99, 99])
        self.assertEqual(self.rows()[1]['bounds_at'], self.clock)

    def test_no_position_when_the_terminal_answered_without_one(self):
        self.open = [1, 2]
        self.run_cli('save')
        with patch.object(cs, 'geometry', return_value={
                '/dev/ttys001': {'term': 'iTerm2', 'bounds': [1, 1, 9, 9], 'z': 0}}):
            self.run_cli('save')
        self.assertIsNone(self.rows()[2]['bounds'])

    def test_snapshots_without_a_reading_time_use_when_the_window_was_seen(self):
        self.open = [1]
        self.run_cli('save')
        seen, doc = self.clock, self.newest()
        doc['saved'][0].pop('bounds_at', None)
        Path(cs.STATE).write_text(json.dumps(doc))
        self.clock, self.positions = self.clock + 600, False
        self.run_cli('save')
        self.assertEqual(self.rows()[1]['bounds_at'], seen)

    def test_list_and_doctor_show_how_old_a_kept_position_is(self):
        self.open = [1]
        self.run_cli('save')
        self.assertNotIn('position', self.run_cli('list'))
        self.clock, self.positions = self.clock + 7200, False
        self.run_cli('save')
        self.assertIn('position from 2 h ago', self.run_cli('list'))
        printed = self.run_cli('doctor')
        self.assertIn('position from 2 h ago', printed)
        self.assertNotIn('unpositioned', printed)


class WaitingWindowsTest(Machine):
    """A restored window can stop at Claude Code's "Resume from summary?" question and wait there."""

    def report(self, n, status, waiting=None, started=None):
        (TMP / 'live' / ('%d.json' % n)).write_text(json.dumps({
            'pid': n, 'sessionId': sid(n), 'cwd': '/w/%d' % n, 'status': status, 'waitingFor': waiting,
            'startedAt': int((started or self.clock) * 1000)}))

    def crashed_with(self, *windows):
        self.open = list(windows)
        self.auto_save()
        self.crash()

    def test_names_the_windows_waiting_at_a_question(self):
        self.crashed_with(1, 2)
        self.on_open = lambda n: self.report(n, *(('waiting', 'dialog open') if n == 2 else ('idle',)))
        began = self.clock
        printed = self.run_cli('restore')
        waiting = printed.split('waiting for an answer')[1]
        self.assertIn('/w/2', waiting)
        self.assertNotIn('/w/1', waiting)
        self.assertLess(self.clock - began, 30)     # both had settled: no need for the full minute

    def test_says_nothing_when_the_question_is_answered_in_time(self):
        self.crashed_with(1)
        self.on_open = lambda n: self.report(n, 'waiting', 'dialog open')
        real = self.sleep

        def sleep(seconds):
            real(seconds)
            self.report(1, 'idle')
        with patch.object(cs.time, 'sleep', sleep):
            self.assertNotIn('waiting for an answer', self.run_cli('restore'))

    def test_ignores_what_a_window_reported_before_the_crash(self):
        self.crashed_with(1)
        self.report(1, 'waiting', 'dialog open', started=self.clock - 5000)
        began = self.clock
        self.assertNotIn('waiting for an answer', self.run_cli('restore'))
        self.assertLessEqual(self.clock - began, 65)

    def test_a_half_written_file_does_no_harm(self):
        self.crashed_with(1)
        self.on_open = lambda n: (TMP / 'live/1.json').write_text('{"pid": 1, "sess')
        self.assertIn('reopened 1 of 1', self.run_cli('restore'))


class SessionMarkTest(unittest.TestCase):
    PS = """    0 Tue Dec 22 11:01:30 2026     /sbin/launchd
   88 Tue Dec 22 10:00:00 2026     /System/Library/CoreServices/loginwindow.app/Contents/MacOS/loginwindow
%5d Tue Dec 22 11:01:42 2026     /System/Library/CoreServices/loginwindow.app/Contents/MacOS/loginwindow
%5d Fri Dec  4 09:02:05 2026     /Applications/iTerm.app/Contents/MacOS/iTerm2
%5d Tue Dec 22 11:02:41 2026     /Users/me/Library/Application Support/iTerm2/iTermServer-3.6.9
""" % ((os.getuid(),) * 3)

    def test_reads_this_users_login_and_terminal_start_times(self):
        with patch.object(cs, 'sh', return_value=(0, self.PS, '')):
            self.assertEqual(cs.session_mark(), {'login': 1797937302, 'iTerm2': 1796374925})

    def test_unreadable_is_none(self):
        with patch.object(cs, 'sh', return_value=(1, '', 'timed out')):
            self.assertIsNone(cs.session_mark())


if __name__ == '__main__':
    unittest.main()
