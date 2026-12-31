"""Offline checks for perdstellar. Run with python -m unittest -v ConnectionDiagnostics."""
import configparser
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch

import BiomeMacro as macro


SERVER = 'https://www.roblox.com/games/123/Sols?privateServerLinkCode=456'


def presence(state):
    return macro.RPC_MARKER + json.dumps(
        {'command': 'SetRichPresence', 'data': {'state': state}}, ensure_ascii=False
    ) + '\n'


JOIN = 'Connection accepted from server\n'
PLAYING = JOIN + presence('Equipped "Solar Flare"')


class WithLog(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = temp.name
        self.path = Path(self.folder, 'a_Player_test.log')
        self.watch = macro.Watch(self.folder)
        clock = patch.object(macro.time, 'monotonic', return_value=1000.)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def advance(self, seconds):
        self.clock.return_value += seconds
        return True

    def append(self, text):
        with self.path.open('ab') as stream:
            stream.write(text.encode('utf-8'))


class WatchTests(WithLog):
    def test_all_markers_and_first_reason(self):
        self.assertIsNone(self.watch.poll())
        self.append(JOIN)
        for i, marker in enumerate(macro.LOST):
            with self.subTest(marker=marker):
                self.append(marker + ': 277\nID_CONNECTION_LOST\n')
                self.assertEqual(self.watch.poll(), 'lost')
                self.assertIn('277', self.watch.why)
                self.assertIn('277', self.watch.trouble(check_process=False))
                self.assertIsNone(self.watch.dropped)
                self.append(macro.JOINED[i % 2] + '\n')
                self.assertEqual(self.watch.poll(), 'joined')
                self.assertEqual(self.watch.why, '')
                self.assertIsNone(self.watch.trouble(check_process=False))

    def test_old_drop_and_creator_output_are_ignored(self):
        self.append('ID_CONNECTION_LOST\n' + JOIN + '[FLog::CreatorLog] ID_CONNECTION_LOST\n')
        self.assertEqual(self.watch.poll(), 'joined')
        self.assertIsNone(self.watch.trouble(check_process=False))
        self.append('ID_CONNECTION_LOST\n[FLog::Creator] ' + JOIN)
        self.assertEqual(self.watch.poll(), 'lost')

    def test_dropped_is_sticky_until_consumed_once(self):
        self.append(JOIN)
        self.watch.poll()
        self.append('Lost connection with reason: 277\n' + PLAYING)
        self.assertEqual(self.watch.poll(), 'joined')
        self.assertEqual(self.watch.dropped, '277')
        self.assertEqual(self.watch.trouble(check_process=False),
                         'disconnected (277) and came back by itself')
        self.assertIsNone(self.watch.trouble(check_process=False))

    def test_tail_truncate_and_unicode_across_polls(self):
        self.append('Connection acc')
        self.assertIsNone(self.watch.poll())
        self.assertEqual(self.watch.tail, 'Connection acc')
        self.append('epted from server\n')
        rpc = presence('Equipped "\u2605 Light"').encode()
        split = rpc.index(b'\xe2') + 1
        with self.path.open('ab') as f:
            f.write(rpc[:split])
        self.assertEqual(self.watch.poll(), 'joined')
        with self.path.open('ab') as f:
            f.write(rpc[split:])
        self.watch.poll()
        self.assertEqual(self.watch.aura, '\u2605 Light')
        self.assertEqual(self.watch.pos, self.path.stat().st_size)
        self.path.write_bytes(b'ID_CONNECTION_LOST\n')
        self.assertEqual(self.watch.poll(), 'lost')
        self.assertIsNone(self.watch.aura)

    def test_rotation_skips_tray_crashhandler_and_unjoined_stub(self):
        self.append(PLAYING)
        self.watch.poll()
        os.utime(self.path, (1, 1))
        Path(self.folder, 'z_Player_CrashHandler.log').write_text(JOIN)
        other = Path(self.folder, 'b_Player_test.log')
        other.write_bytes(b'AppState/TrayMode\n')
        self.assertEqual(macro.player_logs(self.folder), [str(self.path)])
        with other.open('a') as f:
            f.write('! Joining game\n')
        real_stat = macro._stat

        def stat(path, field):
            if field == 'st_ctime':
                return 2 if path == str(other) else 1
            return real_stat(path, field)

        with patch.object(macro, '_stat', side_effect=stat):
            self.watch.poll()
            self.assertEqual(self.watch.path, str(self.path))
            with other.open('a') as f:
                f.write(JOIN)
            self.assertEqual(self.watch.poll(), 'joined')
        self.assertEqual(self.watch.path, str(other))
        self.assertIsNone(self.watch.aura)
        self.assertEqual(self.watch.dropped, 'the client started again')
        self.assertIn('by itself', self.watch.trouble(check_process=False))
        self.assertIsNone(self.watch.trouble(check_process=False))

    def test_quiet_requires_growth_and_current_log(self):
        self.append(JOIN)
        self.watch.poll()
        self.advance(301)
        with self.assertLogs(macro.logger, level='WARNING'):
            self.assertIsNone(self.watch.trouble(check_process=False))
        self.append('heartbeat\n')
        self.watch.poll()
        self.advance(300)
        self.assertIsNone(self.watch.trouble(check_process=False))
        self.advance(1)
        self.assertEqual(self.watch.quiet_for(), 301)
        self.assertTrue(self.watch.trouble(check_process=False).startswith(macro.FROZEN))
        os.utime(self.path, (1, 1))
        Path(self.folder, 'b_Player_test.log').write_bytes(b'launching\n')
        self.assertIsNone(self.watch.trouble(check_process=False))

    def test_existing_tray_becomes_game_despite_newer_starter_and_old_log_flush(self):
        tray = Path(self.folder, 'tray_Player_test.log')
        tray.write_bytes(b'AppState/TrayMode\n')
        self.append(PLAYING)
        self.watch.follow_from_end()
        self.assertIsNone(self.watch.poll())
        with tray.open('a') as f:
            f.write('! Joining game\n' + JOIN + presence('In Main Menu'))
        os.utime(tray, (1, 1))
        stub = Path(self.folder, 'stub_Player_test.log')
        stub.write_bytes(b'[FLog::RobloxStarter] started\n')
        self.append('leaveUGCGameInternal\n')
        self.assertEqual(self.watch.poll(), 'joined')
        self.assertEqual(self.watch.path, str(tray))
        self.assertEqual(self.watch.session_start, len(b'AppState/TrayMode\n'))
        self.assertTrue(self.watch.in_menu)
        self.append(presence('Equipped Old') + 'old client closed\n')
        self.assertEqual(self.watch.poll(), 'joined')
        self.assertEqual(self.watch.path, str(tray))
        self.assertNotIn(str(stub), macro.player_logs(self.folder))

    def test_no_old_join_from_marker_overlap_or_inactive_files(self):
        old = Path(self.folder, 'previous_Player_test.log')
        old.write_text(PLAYING)
        self.append(JOIN)
        self.watch.follow_from_end()
        self.append('late shutdown\n')
        self.assertIsNone(self.watch.poll())
        self.assertIsNone(self.watch.path)
        self.append(PLAYING)
        self.assertEqual(self.watch.poll(), 'joined')
        self.assertEqual(self.watch.path, str(self.path))
        self.assertEqual(self.watch.session_start, len(JOIN))

    def test_menu_presence_and_timestamp(self):
        self.append(PLAYING)
        self.watch.poll()
        self.assertTrue(macro.in_game(self.watch))
        self.append('2020-01-01T00:00:00.000Z ' + presence('In Main Menu'))
        self.watch.poll()
        self.assertEqual(self.watch.menu_at, 1577836800)
        with patch.object(macro.time, 'time', return_value=self.watch.menu_at + 1):
            self.assertFalse(macro.in_game(self.watch))
        self.append(presence('Equipped _None_'))
        self.watch.poll()
        self.assertFalse(macro.in_game(self.watch))


class ReconnectTests(WithLog):
    def setUp(self):
        super().setUp()
        self.client = Mock(spec=macro.RobloxClient)
        self.client.roblox_running.return_value = True
        self.client.roblox_hung.return_value = self.client.roblox_gone.return_value = False
        self.client.find_play.return_value = None
        self.notify = Mock()
        self.run_loop = macro.Connection(self.client, self.folder, SERVER, True, on_disconnect=self.notify)
        self.run_loop.need_rejoin = 'disconnected (277)'
        self.run_loop.nap = Mock(side_effect=self.advance)
        launch = patch.object(macro, 'open_link')
        self.launch = launch.start()
        self.addCleanup(launch.stop)
        log = patch.object(macro, 'logger')
        log.start()
        self.addCleanup(log.stop)

    def test_reconnect_success_after_grace_and_real_join_lines(self):
        self.append('ID_CONNECTION_LOST\n')
        self.launch.side_effect = lambda _: self.append('leaveUGCGameInternal\n' + PLAYING)
        self.assertTrue(self.run_loop.reconnect())
        self.assertIsNone(self.run_loop.need_rejoin)
        self.assertFalse(self.run_loop.rejoining)
        self.assertTrue(self.run_loop.connected())
        self.launch.assert_called_once_with('roblox://placeId=123&linkCode=456')
        self.client.close_roblox.assert_called_once()
        self.assertEqual(self.clock.return_value, 1000 + 30 + 2 + 8)
        self.assertIsNone(self.run_loop.watch.trouble())

    def test_came_back_during_grace(self):
        self.append('ID_CONNECTION_LOST\n')

        def recover(seconds):
            self.append(PLAYING)
            return self.advance(seconds)

        self.run_loop.nap.side_effect = recover
        self.assertTrue(self.run_loop._reconnect())
        self.run_loop.nap.assert_called_once_with(3)
        self.launch.assert_not_called()
        self.client.close_roblox.assert_not_called()

    def test_backoff_and_fresh_trigger_for_each_attempt(self):
        run = self.run_loop
        run.rejoin = Mock(side_effect=[OSError(), False, False, False, True])
        self.assertTrue(run._reconnect())
        self.assertEqual(run.rejoin.call_args_list,
                         [call(frozen=False, trigger_at=1000)] +
                         [call(frozen=True, trigger_at=t) for t in (1015, 1045, 1105, 1165)])
        self.assertEqual(run.nap.call_args_list, [call(15), call(30), call(60), call(60)])
        self.notify.assert_called_once_with(True)

    def test_abort_before_and_during_attempt(self):
        run = self.run_loop
        run.rejoin = Mock()
        run.wait_in_game = Mock()
        run.abort.set()
        self.assertFalse(run._reconnect())
        run.rejoin.assert_not_called()
        run.abort.clear()
        run.rejoin.side_effect = lambda **kwargs: run.abort.set() or True
        self.assertFalse(run._reconnect())
        run.wait_in_game.assert_not_called()
        run.nap.assert_not_called()

    def test_abort_during_grace_does_not_close_or_open(self):
        run = self.run_loop
        run.nap.side_effect = lambda _: run.abort.set() or False
        self.assertFalse(run._reconnect())
        self.client.close_roblox.assert_not_called()
        self.launch.assert_not_called()

    def test_no_window_five_consecutive_failures_and_closed_wait(self):
        run = self.run_loop
        self.client.roblox_running.return_value = False
        run.rejoin = Mock(return_value=False)
        self.assertFalse(run._reconnect())
        self.assertTrue(run.abort.is_set())
        self.assertEqual(run.rejoin.call_count, 5)
        self.assertEqual(run.nap.call_args_list, [call(10), call(15), call(30), call(60), call(60)])

    def test_window_resets_failure_count(self):
        run = self.run_loop
        run.need_rejoin = 'Roblox is not running'
        self.client.roblox_running.side_effect = [False] * 4 + [True] + [False] * 4
        run.rejoin = Mock(side_effect=[False] * 9 + [True])
        self.assertTrue(run._reconnect())
        self.assertFalse(run.abort.is_set())

    def test_initial_manual_wait_presses_play_and_never_reports_crash(self):
        run = self.run_loop
        run.reconnect_on = False
        self.client.roblox_gone.return_value = True
        self.assertFalse(run.ready_to_play())
        self.client.find_play.return_value = (170, 900)
        self.client.click.side_effect = lambda *_: self.append(PLAYING)
        self.assertTrue(run.reconnect())
        self.assertEqual(run.nap.call_args_list, [call(5), call(5)])
        self.client.click.assert_called_once()
        self.notify.assert_not_called()
        self.assertFalse(run.starting_without_window)
        self.launch.assert_not_called()
        self.client.close_roblox.assert_not_called()

    def test_disabled_stops_on_loss_crash_or_freeze_even_with_link(self):
        for reason in ('disconnected (277)', 'Roblox is not running', 'frozen: idle log'):
            with self.subTest(reason=reason):
                notify = Mock()
                run = macro.Connection(self.client, self.folder, SERVER, False, on_disconnect=notify)
                run.need_rejoin = reason
                run.wait_for_game = Mock()
                self.assertFalse(run.reconnect())
                notify.assert_called_once_with(False)
                run.wait_for_game.assert_not_called()
                self.assertTrue(run.abort.is_set())
                self.assertTrue(run.stopped_by_disconnect)
        self.launch.assert_not_called()
        self.client.close_roblox.assert_not_called()

    def test_once_per_disconnect_even_across_pause(self):
        run = self.run_loop
        def pause(**kwargs):
            run.paused = True
            return False
        run.rejoin = Mock(side_effect=pause)
        self.assertFalse(run.reconnect())
        run.paused = False
        run.rejoin = Mock(return_value=True)
        self.assertTrue(run.reconnect())
        self.notify.assert_called_once_with(True)
        run.need_rejoin = 'Roblox is not running'
        self.assertTrue(run.reconnect())
        self.assertEqual(self.notify.call_args_list, [call(True), call(True)])

    def test_cursor_untouched_until_play_appears(self):
        run = self.run_loop
        self.append(JOIN)
        play = (175, 916)
        def find_play():
            return play if self.clock.return_value >= 1050 and not self.client.click.called else None
        self.client.find_play.side_effect = find_play
        self.assertTrue(run._join(run.watch))
        self.client.click.assert_called_once_with(play, run.stopped)
        self.assertGreaterEqual(self.clock.return_value, 1050)

    def test_reconnect_tracks_biomes_before_play_and_accepts_no_equipped_aura(self):
        run = self.run_loop
        tray = Path(self.folder, 'tray_Player_test.log')
        tray.write_bytes(b'AppState/TrayMode\n')
        self.append(PLAYING)
        tracker = macro.BiomeTracker.__new__(macro.BiomeTracker)
        tracker.log_file_path, tracker.last_position = str(self.path), self.path.stat().st_size
        tracker.current_biome = 'WINDY'
        tracker.biome_data = {'SNOWY': {}, 'RAINY': {}}
        tracker.biome_callback = None
        tracker.lock = threading.Lock()
        tracker._tracker_log = Mock()
        run.on_game_log = tracker.detect_once
        run.need_rejoin = 'frozen'
        observed = []

        def append_biome(state, name):
            payload = {'command': 'SetRichPresence', 'data': {
                'state': state, 'largeImage': {'hoverText': name}}}
            with tray.open('a') as f:
                f.write(macro.RPC_MARKER + json.dumps(payload) + '\n')

        def launch(_):
            with tray.open('a') as f:
                f.write('! Joining game\n' + JOIN)
            append_biome('In Main Menu', 'SNOWY')
            self.append('leaveUGCGameInternal\n')

        def click(*args):
            observed.append((tracker.log_file_path, tracker.current_biome))
            append_biome('Equipped _None_', 'RAINY')
            return True

        self.launch.side_effect = launch
        self.client.click.side_effect = click
        self.assertTrue(run.reconnect())
        self.assertEqual(observed, [(str(tray), 'SNOWY')])
        self.assertEqual(tracker.current_biome, 'RAINY')
        self.assertEqual(tracker.last_position, tray.stat().st_size)
        self.assertTrue(run.connected())
        self.launch.assert_called_once()

    def test_focus_every_three_seconds_across_first_click_and_retries(self):
        run = self.run_loop
        self.append(JOIN)
        self.client.roblox_running.side_effect = lambda: self.clock.return_value >= 1003
        events = []

        def focus():
            events.append(('focus', self.clock.return_value))
            return 123

        def click(*args):
            events.append(('click', self.clock.return_value))
            return True

        self.client.focus_roblox.side_effect = focus
        self.client.prepare_play.side_effect = lambda stop: events.append(('prepare', self.clock.return_value)) or True
        self.client.click.side_effect = click
        self.client.find_play.side_effect = lambda: (150, 920) if self.clock.return_value >= 1015 else None
        self.assertFalse(run._join(run.watch))
        self.assertEqual([t for event, t in events if event == 'focus'], list(range(1003, 1180, 3)))
        self.assertEqual([t for event, t in events if event == 'prepare'], list(range(1033, 1180, 5)))
        self.assertEqual([t for event, t in events if event == 'click'], list(range(1033, 1180, 5)))
        self.assertEqual(self.clock.return_value, 1180)

    def test_60_seconds_includes_self_rejoin_and_shutdown(self):
        self.append('ID_CONNECTION_LOST\n')
        self.launch.side_effect = lambda _: self.append(JOIN)
        self.client.find_play.return_value = (170, 920)
        clicks = []

        def click(*args):
            clicks.append(self.clock.return_value)
            if len(clicks) == 4:
                self.append(PLAYING)
            return True

        self.client.click.side_effect = click
        self.assertTrue(self.run_loop.reconnect())
        self.assertEqual(clicks, [1060, 1065, 1070, 1075])
        self.launch.assert_called_once()

    def test_window_arriving_after_60_seconds_clicks_as_soon_as_available(self):
        self.append(JOIN + presence('In Main Menu'))
        self.client.roblox_running.side_effect = lambda: self.clock.return_value >= 1072
        self.client.roblox_starting.return_value = True
        clicks = []

        def click(*args):
            clicks.append(self.clock.return_value)
            self.append(PLAYING)
            return True

        self.client.click.side_effect = click
        self.assertTrue(self.run_loop._join(self.run_loop.watch))
        self.assertEqual(clicks, [1072])

    def test_unavailable_play_reopens_at_three_minutes_and_resets_the_clock(self):
        run = self.run_loop
        run.need_rejoin = 'frozen: idle log'
        launches, closes, clicks = [], [], []

        def launch(_):
            launches.append(self.clock.return_value)
            self.append(JOIN)

        def click(*args):
            clicks.append(self.clock.return_value)
            self.append(PLAYING)
            return True

        self.launch.side_effect = launch
        self.client.close_roblox.side_effect = lambda *_: closes.append(self.clock.return_value) or True
        self.client.find_play.side_effect = lambda: (150, 920) if len(launches) >= 2 else None
        self.client.click.side_effect = click
        self.assertTrue(run.reconnect())
        self.assertEqual(closes, [1000, 1180])
        self.assertEqual(launches, [1002, 1182])
        self.assertEqual(clicks, [1212])
        self.notify.assert_called_once_with(True)

    def test_failed_clicks_repeat_every_five_seconds_until_entry(self):
        run = self.run_loop
        self.append(JOIN + presence('In Main Menu'))
        clicks = []

        def click(*args):
            clicks.append(self.clock.return_value)
            if len(clicks) < 3:
                return False
            if len(clicks) == 5:
                self.append(PLAYING)
            return True

        self.client.click.side_effect = click
        self.assertTrue(run._join(run.watch))
        self.assertEqual(clicks, [1030, 1035, 1040, 1045, 1050])
        self.assertEqual(self.client.prepare_play.call_count, 5)

    def test_menu_without_entry_does_not_time_out_as_success(self):
        run = self.run_loop
        self.append(JOIN + presence('In Main Menu'))
        self.client.click.return_value = True
        self.assertFalse(run._join(run.watch))
        self.assertEqual(self.clock.return_value, 1180)
        self.assertEqual(self.client.click.call_count, 30)

    def test_stop_before_play_prevents_all_clicks(self):
        run = self.run_loop
        self.append(JOIN)
        self.client.find_play.return_value = (150, 920)

        def stop_after_ten(seconds):
            self.advance(seconds)
            if self.clock.return_value >= 1010:
                run.abort.set()
            return not run.stopped()

        run.nap.side_effect = stop_after_ten
        self.assertFalse(run._join(run.watch))
        self.client.click.assert_not_called()

    def test_failed_focus_before_play_is_retried_without_clicking_other_windows(self):
        run = self.run_loop
        self.append(JOIN + presence('In Main Menu'))
        self.client.prepare_play.side_effect = [False, False, True]
        clicks = []

        def click(*args):
            clicks.append(self.clock.return_value)
            self.append(PLAYING)
            return True

        self.client.click.side_effect = click
        self.assertTrue(run._join(run.watch))
        self.assertEqual(clicks, [1040])
        self.assertEqual(self.client.prepare_play.call_count, 3)

    def test_title_screen_fallback_still_presses_play(self):
        run = self.run_loop
        self.append(JOIN + presence('In Main Menu'))
        self.client.click.side_effect = lambda *_: self.append(PLAYING)
        self.assertTrue(run._join(run.watch))
        self.client.click.assert_called_once_with(None, run.stopped)

    def test_returning_window_must_not_reuse_closed_session(self):
        run = self.run_loop
        self.append(PLAYING)
        run.watch.poll()
        self.client.roblox_gone.return_value = True
        self.assertEqual(run.watch.trouble(), 'Roblox is not running')
        self.client.roblox_gone.return_value = False
        self.assertFalse(run.connected())
        self.append(PLAYING)
        self.assertTrue(run.connected())

    def test_watcher_flags_drop_and_play_handles_it(self):
        run = self.run_loop
        self.append(PLAYING)
        self.assertTrue(run.ready_to_play())
        self.append('Disconnection Notification\n' + PLAYING)
        with patch.object(run.abort, 'wait', side_effect=[False, True]):
            run._watch_connection(Mock())
        self.assertIn('by itself', run.need_rejoin)
        self.assertTrue(run.reconnect())
        self.assertIsNone(run.need_rejoin)
        self.launch.assert_not_called()

    def test_worker_stop_interrupts_real_manual_wait(self):
        run = self.run_loop
        run.reconnect_on = False
        self.client.roblox_running.return_value = False
        self.client.roblox_gone.return_value = True
        app = macro.BiomeMacroApp.__new__(macro.BiomeMacroApp)
        app.tracker = Mock()
        app._hotkey_commands = queue.Queue()
        waiting = threading.Event()
        nap = macro.Connection.nap.__get__(run)
        run.nap = lambda seconds: waiting.set() or nap(seconds)
        worker = threading.Thread(target=app._run_macro, args=(run,), daemon=True)
        worker.start()
        try:
            self.assertTrue(waiting.wait(2))
        finally:
            run.abort.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(app._hotkey_commands.get_nowait(), ('stop', run))
        self.launch.assert_not_called()
        self.client.close_roblox.assert_not_called()

    def test_frozen_skips_grace_and_opens_browser(self):
        run = self.run_loop
        run.browser_rejoin = True
        run.need_rejoin = 'frozen: idle log'
        self.launch.side_effect = lambda _: self.append(PLAYING)
        self.assertTrue(run.reconnect())
        self.launch.assert_called_once_with(SERVER)
        self.assertEqual(run.nap.call_args_list, [call(2), call(8)])

    def test_wait_in_game_limit_and_no_log_fallback(self):
        self.client.find_play.return_value = (200, 200)
        self.assertFalse(self.run_loop.wait_in_game())
        self.assertEqual(self.clock.return_value, 1150)
        self.assertEqual(self.client.click.call_count, 30)
        self.client.find_play.return_value = None
        self.assertTrue(self.run_loop.wait_in_game())
        self.assertEqual(self.clock.return_value, 1171)

    def test_out_timeout(self):
        run = self.run_loop
        run.need_rejoin = None
        self.client.find_play.return_value = (10, 10)
        run.check_in_game()
        self.advance(181)
        run.check_in_game()
        self.assertIn('not in a game', run.need_rejoin)

    def test_sleep_is_not_stall_and_stall_restarts(self):
        run = self.run_loop
        run.beat = 0
        restart = Mock()
        with patch.object(run.abort, 'wait', side_effect=[False, False, True]), \
                patch.object(macro.time, 'time', side_effect=[1, 101, 102]):
            run._watch_connection(restart)
        restart.assert_not_called()
        self.advance(601)
        with patch.object(run.abort, 'wait', return_value=False):
            run._watch_connection(restart)
        restart.assert_called_once()
        self.assertTrue(run.abort.is_set())

    def test_play_pauses_anti_afk_timer_during_reconnect(self):
        run = self.run_loop
        app = macro.BiomeMacroApp.__new__(macro.BiomeMacroApp)
        app.tracker = Mock()
        app.config = configparser.ConfigParser()
        app.config['Macro'] = {'anti_afk': 'True', 'anti_afk_interval': '1'}
        app._perform_anti_afk_action = Mock()
        self.append(PLAYING)
        ticks = []

        def tick(elapsed):
            ticks.append(elapsed)
            app._tick(run, elapsed)
            if len(ticks) == 2:
                run.need_rejoin = 'lost'
            if len(ticks) == 4:
                run.abort.set()

        run.rejoin = Mock(side_effect=lambda **kw: self.advance(55))
        with patch.object(macro.threading, 'Thread'), patch.object(run.abort, 'wait', side_effect=self.advance):
            run.play(tick, Mock())
        self.assertEqual(ticks, [0, 1, 0, 1])
        self.assertEqual(run.afk_left, 58)
        run.rejoin.assert_called_once()
        app._perform_anti_afk_action.assert_not_called()


class FocusTests(WithLog):
    def setUp(self):
        super().setUp()
        self.app = macro.BiomeMacroApp.__new__(macro.BiomeMacroApp)
        self.app.config = configparser.ConfigParser()
        self.app.config['Macro'] = {'anti_afk': 'True'}
        self.app.tracker = Mock()
        self.run_loop = macro.Connection(macro.RobloxClient(lambda: 22), self.folder, SERVER, True)
        self.run_loop.nap = Mock(side_effect=self.advance)
        self.foreground = 11
        self.events = []

        def activate(hwnd):
            self.foreground = hwnd
            self.events.append(('focus', hwnd))

        windows = patch.multiple(macro.win32gui, IsIconic=Mock(return_value=False),
                                 IsWindow=Mock(return_value=True), ShowWindow=Mock(),
                                 GetForegroundWindow=lambda: self.foreground,
                                 SetForegroundWindow=Mock(side_effect=activate))
        windows.start()
        self.addCleanup(windows.stop)
        keyboard = patch.object(macro.pyautogui, 'press',
                                side_effect=lambda key: self.events.append((key, self.foreground)))
        self.press = keyboard.start()
        self.addCleanup(keyboard.stop)

        # Decode the native input without ever moving the real desktop cursor.
        send = patch.object(macro, '_send_input', side_effect=self.simulate_mouse)
        self.send_input = send.start()
        self.addCleanup(send.stop)
        release = patch.object(macro.win32api, 'mouse_event')
        self.release = release.start()
        self.addCleanup(release.stop)
        self.cursor = (151, 1002)
        self.desktop = (-1920, -180, 3840, 1260)

    def simulate_mouse(self, count, ptr, size):
        self.assertEqual(count, 1)
        self.assertEqual(size, 40 if macro.ctypes.sizeof(macro.ctypes.c_void_p) == 8 else 28)
        event = macro.ctypes.cast(ptr, macro.ctypes.POINTER(macro._Input)).contents
        self.assertEqual(event.type, 0)
        mi = event.mi
        flags = mi.dwFlags
        if flags & macro.win32con.MOUSEEVENTF_MOVE:
            self.assertTrue(flags & macro.win32con.MOUSEEVENTF_MOVE_NOCOALESCE)
            if flags & macro.win32con.MOUSEEVENTF_ABSOLUTE:
                self.assertTrue(flags & macro.win32con.MOUSEEVENTF_VIRTUALDESK)
                left, top, width, height = self.desktop
                self.cursor = left + mi.dx * width // 65536, top + mi.dy * height // 65536
                self.events.append(('move', self.cursor))
            else:
                self.cursor = self.cursor[0] + mi.dx, self.cursor[1] + mi.dy
                self.events.append(('relative', mi.dx, mi.dy))
        else:
            self.events.append(('mouse', flags))
        return 1

    def setup_play_window(self):
        self.foreground = 22
        client = self.run_loop.client
        metrics = dict(zip((76, 77, 78, 79), self.desktop))
        patches = [
            patch.object(macro.pyautogui, 'failSafeCheck'),
            patch.object(macro.win32api, 'GetSystemMetrics', side_effect=metrics.__getitem__),
            patch.object(macro.win32gui, 'WindowFromPoint', return_value=22),
            patch.object(macro.win32gui, 'GetCursorPos', side_effect=lambda: self.cursor),
            patch.object(macro.win32gui, 'GetCursorInfo', return_value=(1, 123, self.cursor)),
            patch.object(client, '_client', return_value=(22, (0, 0, 1920, 1080))),
            patch.object(client, 'find_play', return_value=(151, 1002)),
            patch.object(macro.time, 'sleep', side_effect=lambda delay: self.events.append(delay)),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_play_reenters_button_with_relative_motion_and_holds_after_hover(self):
        self.setup_play_window()
        run = self.run_loop
        point = (151, 1002)
        self.assertTrue(run.press_play(point, focus=True))
        self.assertTrue(run.press_play(point))
        top = macro._play_box((0, 0, 1920, 1080))[1]
        above = self.events[1][1]
        self.assertLess(above[1], top)
        click = [('move', above), .08, ('move', point),
                 .05, ('relative', 2, 0), .05, ('relative', -2, 0),
                 .15, ('mouse', macro.win32con.MOUSEEVENTF_LEFTDOWN),
                 .08, ('mouse', macro.win32con.MOUSEEVENTF_LEFTUP)]
        self.assertEqual(self.events, [.25] + click * 2)
        self.assertEqual(self.cursor, point)
        self.release.assert_not_called()

    def test_play_does_not_click_after_user_moves_cursor(self):
        self.setup_play_window()
        def move_away(seconds):
            if seconds == .15:
                self.cursor = (300, 300)
        macro.time.sleep.side_effect = move_away
        self.assertFalse(self.run_loop.press_play((151, 1002)))
        self.assertFalse(any(event[0] == 'mouse' for event in self.events))

    def test_entry_during_focus_settle_prevents_extra_mouse_input(self):
        self.setup_play_window()
        self.append(JOIN + presence('In Main Menu'))
        self.run_loop.watch.poll()
        macro.time.sleep.side_effect = lambda _: self.append(presence('Equipped Solar'))
        self.assertFalse(self.run_loop.press_play((151, 1002), focus=True))
        self.send_input.assert_not_called()
        self.assertTrue(macro.in_game(self.run_loop.watch))

    def test_play_cancels_when_foreground_changes_during_motion(self):
        self.setup_play_window()
        macro.time.sleep.side_effect = lambda _: setattr(self, 'foreground', 33)
        self.assertFalse(self.run_loop.press_play((151, 1002)))
        self.assertEqual(self.send_input.call_count, 1)

    def test_rejected_sendinput_never_presses_button(self):
        self.setup_play_window()
        def reject_relative(*args):
            return 0 if self.send_input.call_count == 3 else self.simulate_mouse(*args)
        self.send_input.side_effect = reject_relative
        with self.assertLogs(macro.logger, level='WARNING'):
            self.assertFalse(self.run_loop.press_play((151, 1002)))
        self.assertEqual(self.send_input.call_count, 3)
        self.release.assert_not_called()

    def test_mouse_up_has_fallback_on_windows_error(self):
        self.setup_play_window()
        def fail_release(count, ptr, size):
            if self.send_input.call_count == 6:
                return 0
            return self.simulate_mouse(count, ptr, size)
        self.send_input.side_effect = fail_release
        with self.assertLogs(macro.logger, level='WARNING'):
            self.assertTrue(self.run_loop.press_play((151, 1002)))
        self.release.assert_called_once_with(macro.win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)

    def test_focus_lost_during_settle_cancels_click(self):
        self.foreground = 22
        with patch.object(macro.time, 'sleep', side_effect=lambda _: setattr(self, 'foreground', 33)), \
                patch.object(self.run_loop.client, 'click') as click:
            self.assertFalse(self.run_loop.press_play((151, 1002), focus=True))
            click.assert_not_called()
        self.assertEqual(self.events, [])
        self.assertEqual(self.foreground, 33)

    def test_rejoin_recovers_focus_during_load_and_after_play_then_stops(self):
        run = self.run_loop
        self.append(JOIN + presence('In Main Menu'))
        activated = []

        def activate(hwnd):
            activated.append((self.clock.return_value, hwnd))
            self.foreground = hwnd

        def advance(seconds):
            self.advance(seconds)
            if self.clock.return_value in (1002, 1031, 1034):
                self.foreground = 11
            if self.clock.return_value == 1037:
                self.append(PLAYING)
            return True

        macro.win32gui.SetForegroundWindow.side_effect = activate
        run.nap.side_effect = advance
        with patch.object(run.client, 'find_play', return_value=(151, 1002)), \
                patch.object(run.client, 'click', return_value=True) as click, \
                patch.object(macro.time, 'sleep'):
            self.assertTrue(run._join(run.watch))
            self.assertEqual(click.call_count, 2)
        self.assertEqual(activated, [(1000, 22), (1003, 22), (1033, 22), (1035, 22)])
        self.foreground = 11
        self.advance(10)
        run.need_rejoin = None
        run.check_in_game()
        self.assertEqual(self.foreground, 11)

    def test_pause_stops_focus_loop(self):
        run = self.run_loop
        self.append(JOIN)

        def pause(seconds):
            self.advance(seconds)
            self.foreground = 11
            run.paused = True
            return False

        run.nap.side_effect = pause
        self.assertFalse(run._join(run.watch))
        self.assertEqual(self.events, [('focus', 22)])
        self.assertEqual(self.foreground, 11)

    def test_disabled_anti_afk_and_background_menu_never_take_focus(self):
        run = self.run_loop
        self.app.config.set('Macro', 'anti_afk', 'False')
        self.append(JOIN + presence('In Main Menu'))
        run.watch.poll()
        run.afk_left = 0
        for minimized in (False, True):
            macro.win32gui.IsIconic.return_value = minimized
            run.check_in_game()
            self.app._tick(run, 600)
            self.assertFalse(run.client.click(None, run.stopped))
            self.advance(25)
        macro.win32gui.ShowWindow.assert_not_called()
        self.assertEqual(self.events, [])

    def test_anti_afk_restores_previous_window(self):
        self.app._perform_anti_afk_action(self.run_loop)
        self.assertEqual(self.events, [('focus', 22), ('space', 22), ('focus', 11)])

    def test_anti_afk_avoids_reactivating_foreground_roblox(self):
        self.foreground = 22
        self.app._perform_anti_afk_action(self.run_loop)
        self.assertEqual(self.events, [('space', 22)])

    def test_anti_afk_restores_even_if_keypress_fails(self):
        self.press.side_effect = RuntimeError('input unavailable')
        with self.assertLogs(macro.logger, level='ERROR'):
            self.app._perform_anti_afk_action(self.run_loop)
        self.assertEqual(self.events, [('focus', 22), ('focus', 11)])

    def test_user_window_switch_during_anti_afk_takes_precedence(self):
        def switch(seconds):
            self.foreground = 33
            return True

        self.run_loop.nap.side_effect = switch
        self.app._perform_anti_afk_action(self.run_loop)
        self.assertEqual(self.events, [('focus', 22)])
        self.assertEqual(self.foreground, 33)

    def test_no_input_if_windows_refuses_activation(self):
        macro.win32gui.SetForegroundWindow.side_effect = lambda hwnd: None
        self.app._perform_anti_afk_action(self.run_loop)
        self.press.assert_not_called()
        self.assertEqual(self.foreground, 11)


class AppTests(WithLog):
    def test_new_config_only_has_links_and_macro_settings(self):
        app = macro.BiomeMacroApp.__new__(macro.BiomeMacroApp)
        app.config_name = str(Path(self.folder, 'config.ini'))
        config = app._load_config()
        self.assertEqual(set(config.sections()), {'Webhook', 'Macro'})
        self.assertEqual(set(config['Webhook']), {'webhook_url', 'private_server'})

    def test_legacy_ping_options_are_ignored(self):
        app = macro.BiomeMacroApp.__new__(macro.BiomeMacroApp)
        app.started, app.paused = True, False
        app.config = configparser.ConfigParser()
        app.config['Webhook'] = {'private_server': SERVER, 'discord_user_id': '123'}
        app.config['Biomes'] = {'windy': 'Nothing', 'snowy': 'Ping'}
        app.tracker = macro.BiomeTracker()
        app.webhook_urls = ['https://discord.invalid/test']
        with patch.object(macro.requests, 'post') as post:
            app.on_biome_change('SNOWY', 'WINDY')
            app.on_biome_change('GLITCHED', 'SNOWY')
        payloads = [request.kwargs['json'] for request in post.call_args_list]
        self.assertEqual([payload['content'] for payload in payloads], ['', '', '', '@everyone'])
        self.assertNotIn('fields', payloads[0]['embeds'][0])
        self.assertEqual(payloads[1]['embeds'][0]['fields'][0]['value'], SERVER)

    def test_tracker_does_not_create_another_window(self):
        with patch.object(macro.customtkinter, 'CTk') as window:
            macro.BiomeTracker()
            window.assert_not_called()

    def test_application_assets(self):
        for name in ('icon.ico', 'maxstellar.png', 'perd.png', 'sols_sniper.png'):
            with self.subTest(asset=name), macro.Image.open(macro._asset_path(name)) as asset:
                asset.load()
                self.assertGreater(min(asset.size), 0)

    def test_toggle_affects_next_disconnect_without_restart(self):
        app = macro.BiomeMacroApp.__new__(macro.BiomeMacroApp)
        app.started = True
        app.config = configparser.ConfigParser()
        app.config['Macro'] = {'auto_reconnect': 'True'}
        app.config_name = str(Path(self.folder, 'config.ini'))
        app.auto_reconnect = Mock()
        app.auto_reconnect.get.return_value = False
        notify = Mock()
        app.connection = macro.Connection(Mock(), self.folder, SERVER, True, on_disconnect=notify)
        app._save_reconnect_settings()
        app.connection.need_rejoin = 'Roblox is not running'
        self.assertFalse(app.connection.reconnect())
        notify.assert_called_once_with(False)
        self.assertTrue(app.connection.stopped_by_disconnect)

    def test_webhook_messages_without_sending_to_discord(self):
        app = macro.BiomeMacroApp.__new__(macro.BiomeMacroApp)
        app.webhook_urls = ['https://discord.invalid/test']
        for enabled, expected in (
            (True, 'Roblox disconnected/crashed. Reconnecting...'),
            (False, 'Roblox disconnected/crashed. Stopping the detection...'),
        ):
            sent = threading.Event()
            with self.subTest(enabled=enabled), patch.object(macro.requests, 'post') as post:
                post.side_effect = lambda *args, **kwargs: sent.set()
                app._notify_disconnect(enabled)
                self.assertTrue(sent.wait(2))
                post.assert_called_once()
                embed = post.call_args.kwargs['json']['embeds'][0]
                self.assertEqual(embed['description'].split(']: ', 1)[1], expected)

    def test_no_generic_stop_webhook_after_disconnect(self):
        app = macro.BiomeMacroApp.__new__(macro.BiomeMacroApp)
        app.started, app.worker = True, None
        app.connection = Mock(stopped_by_disconnect=True)
        app.tracker, app.ui = Mock(), Mock()
        app._send_status_webhook = Mock()
        app.stop_macro()
        self.assertFalse(app.started)
        app.tracker.stop_detection.assert_called_once()
        app._send_status_webhook.assert_not_called()

    def test_existing_config_and_worker_lifecycle(self):
        path = Path(self.folder, 'config.ini')
        path.write_text('[Macro]\nanti_afk=False\nroblox_monitor=False\n'
                        '[Webhook]\nprivate_server=' + SERVER + '\n[Biomes]\n')
        app = macro.BiomeMacroApp.__new__(macro.BiomeMacroApp)
        app.config_name = str(path)
        app.config = app._load_config()
        self.assertFalse(app.config.getboolean('Macro', 'auto_reconnect'))
        self.assertFalse(app.config.getboolean('Macro', 'rejoin_browser'))
        self.assertEqual(app.config.get('Macro', 'server_link'), '')
        app.tracker = Mock(logs_dir=self.folder)
        app.started = False
        app.auto_reconnect = Mock()
        app.auto_reconnect.get.return_value = True
        app._save_reconnect_settings()
        app._hotkey_commands = queue.Queue()
        app.paused = app.started = app.destroyed = False
        app.updates = Mock(installing=False)
        app.root = Mock()
        app.ui = Mock()
        app.ui.webhook.entry.get.return_value = 'https://discord.invalid/test'
        app.ui.server.entry.get.return_value = app.config.get('Webhook', 'private_server')
        app._send_status_webhook = Mock()
        opened = threading.Event()
        with patch.object(app, '_find_roblox_window', return_value=None), \
                patch.object(macro, 'open_link', side_effect=lambda uri: opened.set()) as launch, \
                patch.object(macro.RobloxClient, 'close_roblox') as close:
            app.start_macro()
            try:
                self.assertTrue(opened.wait(2))
                launch.assert_called_once_with('roblox://placeId=123&linkCode=456')
                app._send_status_webhook.assert_called_once_with("Macro started!", 0x64ff5e)
                app.pause_macro()
                self.assertTrue(app.connection.paused)
                app.start_macro()
                self.assertFalse(app.connection.paused)
            finally:
                app.stop_macro()
            self.assertFalse(app.worker.is_alive())
            close.assert_not_called()
            app._dispatch_global_hotkeys()
            self.assertFalse(app.started)


class ClientTests(unittest.TestCase):
    def test_window_grace_and_continuous_hang(self):
        window = Mock(return_value=123)
        client = macro.RobloxClient(window)
        with patch.object(macro.time, 'monotonic', return_value=1000) as now, \
                patch.object(macro.ctypes.windll.user32, 'IsHungAppWindow', return_value=1) as hung:
            self.assertFalse(client.roblox_gone())
            window.return_value = None
            now.return_value += 15
            self.assertFalse(client.roblox_gone())
            now.return_value += 1
            self.assertTrue(client.roblox_gone())
            window.return_value = 456
            self.assertFalse(client.roblox_hung())
            now.return_value += 299
            self.assertFalse(client.roblox_hung())
            now.return_value += 1
            self.assertTrue(client.roblox_hung())
            hung.return_value = 0
            self.assertFalse(client.roblox_hung())

    def test_private_link_validation(self):
        code = 'a' * 32
        self.assertEqual(macro.deeplink(f'https://roblox.com/share?code={code}&type=Server'),
                         f'roblox://navigation/share_links?code={code}&type=Server')
        self.assertIsNone(macro.deeplink('https://roblox.com.fake.com/games/123'))
        self.assertIsNone(macro.deeplink('https://roblox.com/games/123?privateServerLinkCode='))

    def test_play_both_colours_and_reject_grass(self):
        box = (0, 720, 1000, 1000)
        button = (30, 890, 255, 965)
        for ref in macro.PLAY_RGBS:
            image = macro.Image.new('RGB', (1000, 280))
            image.paste(ref, (30, 170, 255, 245))
            self.assertEqual(macro._play_at(macro.play_mask(image, ref), box, button), (142, 927))
            image.paste(ref, (30, 0, 255, 60))
            self.assertIsNone(macro._play_at(macro.play_mask(image, ref), box, button))


def run_diagnostics(report_path):
    """Write the test report even when the Windows build has no console."""
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    with open(report_path, 'w', encoding='utf-8') as report:
        result = unittest.TextTestRunner(stream=report, verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == '__main__':
    unittest.main()
