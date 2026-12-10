"""Integration contract: repair physical mixer drift without replacing KDE's volume control."""
import contextlib
import copy
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import native
import native_volume


def sink(*, name='alsa_output.usb-test.stereo', card='alsa_card.usb-test',
         index=66, port='analog-output-speaker', volume=(33423, 26214), mute=False):
    return {
        'name': name, 'index': index, 'flags': [],
        'volume': {'front-left': {'value': volume[0]}, 'front-right': {'value': volume[1]}},
        'mute': mute, 'active_port': {'name': port},
        'properties': {'device.name': card, 'device.id': '52', 'alsa.card': '1',
                       'api.alsa.pcm.card': '1', 'device.bus': 'usb',
                       'alsa.components': 'USB1234:4567', 'device.bus-path': 'pci-usb-3:1.0'},
    }


def node(*, id=57, serial=66, owned=True):
    params = ['oab_native_volume:Curve', 1] if owned else ['foreign:gain', 1]
    return {'id': id, 'info': {'props': {'object.serial': serial, 'device.id': 52},
                               'params': {'Props': [{'params': params}]}}}


class NativeWheelGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.sink = sink()
        self.live_sink = copy.deepcopy(self.sink)
        self.node = node()
        self.live_node = copy.deepcopy(self.node)
        self.managed = {'profile': '/managed/mixer/profile-sets/default.conf',
                        'source': '/stock/default.conf', 'revision': native.MIXER_REVISION}
        self.config = {'enabled': True, 'routing': 'native', 'target': 'default', 'curve': 'boost',
                       'mixer_cards': {'alsa_card.usb-test': self.managed}}
        self.live_config = copy.deepcopy(self.config)
        self.record = {'id': self.node['id'], 'serial': native.serial(self.node),
                       'boot': native_volume.boot_id(), 'device_key': native_volume.device_key(self.sink),
                       'curve': 'boost', 'sound': {}}
        self.guard = mock.Mock(spec=['inspect', 'repair', 'rearm'])
        self.guard.inspect.return_value = []
        self.guard.repair.return_value = True
        self.guard.rearm.return_value = True
        self.stack.enter_context(mock.patch.object(native.b, 'STATE', self.root))
        self.stack.enter_context(mock.patch.object(native, 'settings', side_effect=lambda: self.live_config))
        self.stack.enter_context(mock.patch.object(native.b, 'sink_by_name', side_effect=lambda name:
            self.live_sink if self.live_sink and self.live_sink['name'] == name else None))
        self.stack.enter_context(mock.patch.object(native.b, 'sinks', side_effect=lambda:
            [self.live_sink] if self.live_sink else []))
        self.stack.enter_context(mock.patch.object(native, 'nodes', side_effect=lambda:
            {self.sink['name']: self.live_node} if self.live_node else {}))
        self.stack.enter_context(mock.patch.object(native.b, 'default_sink', side_effect=lambda: self.sink['name']))
        self.run = self.stack.enter_context(mock.patch.object(native.b, 'run', return_value=mock.Mock(returncode=0, stdout='[]')))
        self.restore = self.stack.enter_context(mock.patch.object(native, 'restore_levels'))
        self.set_props = self.stack.enter_context(mock.patch.object(native, 'set_props'))
        self.volume = self.stack.enter_context(mock.patch.object(native, 'set_volume'))
        self.mute = self.stack.enter_context(mock.patch.object(native, 'set_mute'))

    def call(self):
        return native.repair_mixer_drift(self.guard, self.sink, self.node, self.record, self.config)

    def drift(self, jump_db=1.0):
        delta = types.SimpleNamespace(key=('PCM', 0), target=60, values=(59, 59), jump_db=jump_db)
        self.guard.inspect.return_value = [delta]
        return [delta]

    def assert_no_software_volume_write(self):
        self.restore.assert_not_called()
        self.set_props.assert_not_called()
        self.volume.assert_not_called()
        # Reading live nodes or cards is allowed. A hardware correction must not
        # call pactl set-sink-volume again: KDE already translates the key event.
        commands = [c.args[0] for c in self.run.call_args_list if c.args]
        self.assertFalse(any('set-sink-volume' in command for command in commands), commands)

    def test_no_drift_never_writes_hardware_or_software_volume(self):
        self.call()
        self.guard.inspect.assert_called()
        self.guard.repair.assert_not_called()
        self.assert_no_software_volume_write()
        self.mute.assert_not_called()

    def test_small_hardware_drift_repaired_only_once_without_second_volume_delta(self):
        drift = self.drift()
        self.call()
        self.guard.repair.assert_called_once_with(self.live_sink, self.managed, drift)
        self.assert_no_software_volume_write()

    def test_disabled_or_unselected_sink_never_repaired(self):
        self.drift()
        for config in (dict(self.config, enabled=False),
                       dict(self.config, target='alsa_output.other')):
            with self.subTest(config=config):
                self.config = self.live_config = config
                self.guard.reset_mock()
                self.call()
                self.guard.inspect.assert_not_called()
                self.guard.repair.assert_not_called()
        self.assert_no_software_volume_write()

    def test_unmanaged_device_never_repaired(self):
        self.drift()
        self.config = self.live_config = dict(self.config, mixer_cards={})
        self.call()
        self.guard.inspect.assert_not_called()
        self.guard.repair.assert_not_called()
        self.assert_no_software_volume_write()

    def test_non_native_bluetooth_or_virtual_sink_never_probed(self):
        self.drift()
        for name in ('bluez_output.a.1', 'oab_output', 'alsa_input.usb-test'):
            with self.subTest(name=name):
                self.sink = sink(name=name)
                self.live_sink = copy.deepcopy(self.sink)
                self.record['device_key'] = native_volume.device_key(self.sink)
                self.guard.reset_mock()
                self.call()
                self.guard.inspect.assert_not_called()
                self.guard.repair.assert_not_called()
        self.assert_no_software_volume_write()

    def test_stale_record_never_probes_or_repairs_another_graph(self):
        self.drift()
        original = self.record.copy()
        for record in (dict(original, serial='other'),
                       dict(original, device_key='wrong-managed-port')):
            with self.subTest(record=record):
                self.record = record
                self.guard.reset_mock()
                self.call()
                self.guard.inspect.assert_not_called()
                self.guard.repair.assert_not_called()
        self.assert_no_software_volume_write()

    def test_revalidation_skips_disconnected_or_recreated_node_or_changed_port(self):
        self.drift()
        original_sink = copy.deepcopy(self.live_sink)
        original_node = copy.deepcopy(self.live_node)
        alternatives = [
            (None, original_node),
            (sink(index=166), node(id=157, serial=166)),
            (sink(port='analog-output-headphones'), original_node),
            (copy.deepcopy(original_sink), node(owned=False)),
        ]
        for new_sink, new_node in alternatives:
            with self.subTest(sink=new_sink, node=new_node):
                self.live_sink, self.live_node = new_sink, new_node
                self.guard.reset_mock()
                self.call()
                self.guard.repair.assert_not_called()
        self.assert_no_software_volume_write()

    def test_drift_waits_for_native_lock_instead_of_racing_ui_or_update(self):
        self.drift()
        with (self.root / 'native.lock').open('a') as held:
            native.b.fcntl.flock(held, native.b.fcntl.LOCK_EX)
            self.call()
        self.guard.repair.assert_not_called()
        self.assert_no_software_volume_write()

    def test_configuration_revalidated_after_lock_acquired(self):
        self.drift()
        for config in (dict(self.config, enabled=False),
                       dict(self.config, target='alsa_output.other'),
                       dict(self.config, mixer_cards={'alsa_card.usb-test':
                            dict(self.managed, profile='/managed/new/profile.conf')})):
            with self.subTest(config=config):
                self.live_config = config
                self.guard.reset_mock()
                self.call()
                self.guard.repair.assert_not_called()
        self.assert_no_software_volume_write()

    def test_muted_sink_remains_muted_after_hardware_repair(self):
        self.sink['mute'] = self.live_sink['mute'] = True
        self.drift(jump_db=20.0)
        self.call()
        self.guard.repair.assert_called_once()
        self.assert_no_software_volume_write()
        commands = [c.args[0] for c in self.run.call_args_list if c.args]
        self.assertFalse(any('set-sink-mute' in command and command[-1] in ('0', 'false') for command in commands), commands)
        self.assertFalse(any(c.args and c.args[-1] is False for c in self.mute.call_args_list))

    def test_recheck_after_lock_avoids_repair_when_hardware_is_already_correct(self):
        drift = self.drift(jump_db=20.0)
        self.guard.inspect.side_effect = [drift, []]
        self.call()
        self.assertEqual(self.guard.inspect.call_count, 2)
        self.guard.repair.assert_not_called()
        self.assert_no_software_volume_write()
        commands = [c.args[0] for c in self.run.call_args_list if c.args]
        self.assertFalse(any('set-sink-mute' in command for command in commands), commands)

    def test_hw_volume_control_never_repaired_by_software_guard(self):
        self.sink['flags'] = self.live_sink['flags'] = ['HW_VOLUME_CTRL']
        self.drift()
        self.call()
        self.guard.inspect.assert_not_called()
        self.guard.repair.assert_not_called()
        self.assert_no_software_volume_write()

    def test_large_drift_mutes_then_restores_only_mute_at_normal_logical_volume(self):
        trace = []
        self.run.side_effect = lambda command, **kwargs: (
            trace.append(tuple(command)) or mock.Mock(returncode=0, stdout='[]'))
        self.guard.repair.side_effect = lambda *args: trace.append(('repair',)) or True
        self.drift(jump_db=20.0)
        self.call()
        self.assert_no_software_volume_write()
        name = self.sink['name']
        mute = ('pactl', 'set-sink-mute', name, '1')
        unmute = ('pactl', 'set-sink-mute', name, '0')
        self.assertIn(mute, trace)
        self.assertIn(unmute, trace)
        self.assertLess(trace.index(mute), trace.index(('repair',)))
        self.assertLess(trace.index(('repair',)), trace.index(unmute))

    def test_large_drift_high_volume_reduces_balanced_logical_volume_before_restoring_audio(self):
        self.sink = sink(volume=(98304, 65536))
        self.live_sink = copy.deepcopy(self.sink)
        trace = []
        self.run.side_effect = lambda command, **kwargs: (
            trace.append(tuple(command)) or mock.Mock(returncode=0, stdout='[]'))
        self.guard.repair.side_effect = lambda *args: trace.append(('repair',)) or True
        jump = 20.0
        self.drift(jump_db=jump)
        self.call()
        commands = [c for c in trace if 'set-sink-volume' in c]
        self.assertEqual(len(commands), 1, trace)
        new_percent = min(100, native.b.inverse_percent(
            native.b.equivalent_percent(150, 'boost') * 10**(-jump/60), 'boost'))
        expected = native.b.raw_volume_args(new_percent, [1.0, 2/3])
        self.assertEqual(list(commands[0][-2:]), expected)
        self.assertLess(int(commands[0][-2]), 65536)
        name = self.sink['name']
        mute = ('pactl', 'set-sink-mute', name, '1')
        unmute = ('pactl', 'set-sink-mute', name, '0')
        self.assertLess(trace.index(mute), trace.index(('repair',)))
        self.assertLess(trace.index(commands[0]), trace.index(unmute))
        self.assertLess(trace.index(('repair',)), trace.index(unmute))

    def test_repair_exception_does_not_leave_normally_unmuted_sink_muted(self):
        self.drift(jump_db=20.0)
        self.guard.repair.side_effect = OSError('unplug or write failure')
        try:
            self.call()
        except OSError:
            pass
        commands = [tuple(c.args[0]) for c in self.run.call_args_list if c.args]
        name = self.sink['name']
        self.assertIn(('pactl', 'set-sink-mute', name, '1'), commands)
        self.assertIn(('pactl', 'set-sink-mute', name, '0'), commands)
        self.assert_no_software_volume_write()


    def rearm(self):
        return native.rearm_mixer_volume(self.guard, self.sink, self.node, self.record, self.config)

    def assert_no_volume_or_mute_write(self):
        self.assert_no_software_volume_write()
        self.mute.assert_not_called()
        commands = [c.args[0] for c in self.run.call_args_list if c.args]
        self.assertFalse(any('set-sink-mute' in command for command in commands), commands)

    def test_rearm_refreshes_fixed_gain_without_extra_logical_volume(self):
        # The hardware cache may claim equality even when the physical
        # receiver has diverged. Rearming must not require visible drift.
        self.guard.inspect.return_value = []
        self.assertTrue(self.rearm())
        self.guard.rearm.assert_called_once_with(self.live_sink, self.managed)
        self.guard.repair.assert_not_called()
        self.assert_no_volume_or_mute_write()

    def test_rearm_respects_disabled_unselected_and_unmanaged_routes(self):
        original = self.config.copy()
        for config in (dict(original, enabled=False),
                       dict(original, target='alsa_output.other'),
                       dict(original, mixer_cards={})):
            with self.subTest(config=config):
                self.config = self.live_config = config
                self.guard.reset_mock()
                self.assertFalse(self.rearm())
                self.guard.rearm.assert_not_called()
        self.assert_no_volume_or_mute_write()

    def test_rearm_does_not_touch_non_usb_outputs(self):
        self.sink['properties']['device.bus'] = 'pci'
        self.live_sink = copy.deepcopy(self.sink)
        self.assertFalse(self.rearm())
        self.guard.rearm.assert_not_called()
        self.assert_no_volume_or_mute_write()

    def test_rearm_respects_native_lock_contention(self):
        with (self.root / 'native.lock').open('a') as held:
            native.b.fcntl.flock(held, native.b.fcntl.LOCK_EX)
            self.assertFalse(self.rearm())
            self.guard.rearm.assert_not_called()
        self.assertTrue(self.rearm())
        self.guard.rearm.assert_called_once_with(self.live_sink, self.managed)
        self.assert_no_volume_or_mute_write()

    def test_rearm_revalidates_device_incarnation_and_profile_after_lock(self):
        original_sink, original_node, original_config = self.live_sink, self.live_node, self.live_config
        alternatives = [
            (None, original_node, original_config),
            (sink(index=77), node(id=77, serial=77), original_config),
            (sink(port='analog-output-other'), original_node, original_config),
            (original_sink, node(owned=False), original_config),
            (original_sink, original_node, dict(original_config, enabled=False)),
            (original_sink, original_node, dict(original_config, target='alsa_output.other')),
            (original_sink, original_node, dict(original_config, mixer_cards={
                'alsa_card.usb-test': dict(self.managed, profile='/managed/new/profile.conf')})),
        ]
        for current_sink, current_node, config in alternatives:
            with self.subTest(current_sink=current_sink, current_node=current_node, config=config):
                self.live_sink, self.live_node, self.live_config = current_sink, current_node, config
                self.guard.reset_mock()
                self.assertFalse(self.rearm())
                self.guard.rearm.assert_not_called()
        self.assert_no_volume_or_mute_write()

    def test_rearm_propagates_failure_without_altering_the_logical_level(self):
        self.guard.rearm.return_value = False
        self.assertFalse(self.rearm())
        self.guard.rearm.assert_called_once()
        self.assert_no_volume_or_mute_write()


class MixerRefreshTrackerTests(unittest.TestCase):
    def setUp(self):
        self.tracker = native.MixerRefreshTracker()
        self.sink = sink()
        self.node = node()
        self.record = self.make_record()

    def make_record(self):
        return {'id': self.node['id'], 'serial': native.serial(self.node),
                'device_key': native_volume.device_key(self.sink)}

    def due(self, now):
        return self.tracker.due(self.sink, self.node, self.record, now)

    def done(self, now, success=True):
        self.tracker.done(self.sink, self.node, self.record, now, success)

    def settle_initial(self, now=0.0):
        self.due(now)
        self.assertTrue(self.due(now + .13))
        self.done(now + .13)

    def test_initial_refresh_then_no_periodic_writes_when_level_is_unchanged(self):
        self.settle_initial()
        for now in (.14, .2, .4, 1.0, 10.0, 120.0):
            with self.subTest(now=now):
                self.assertFalse(self.due(now))

    def test_exact_volume_changes_are_debounced_not_treated_as_a_second_delta(self):
        self.settle_initial()
        self.sink['volume']['front-left']['value'] += 1
        self.assertFalse(self.due(1.0))
        self.assertFalse(self.due(1.11))
        self.assertTrue(self.due(1.13))
        self.done(1.13)
        self.assertFalse(self.due(1.14))
        self.assertFalse(self.due(2.0))

    def test_balance_and_mute_changes_also_schedule_one_refresh(self):
        self.settle_initial()
        self.sink['volume']['front-right']['value'] -= 1
        self.assertFalse(self.due(1.0))
        self.assertTrue(self.due(1.13))
        self.done(1.13)
        self.assertFalse(self.due(1.14))
        self.sink['mute'] = True
        self.assertFalse(self.due(2.0))
        self.assertTrue(self.due(2.13))
        self.done(2.13)
        self.assertFalse(self.due(3.0))

    def test_continuous_gesture_rearms_with_bounded_latency(self):
        self.settle_initial()
        for now in (1.00, 1.08, 1.16, 1.24, 1.32):
            self.sink['volume']['front-left']['value'] += 1
            self.assertFalse(self.due(now))
        self.sink['volume']['front-left']['value'] += 1
        self.assertTrue(self.due(1.41))
        self.done(1.41)
        self.assertFalse(self.due(1.42))

    def test_failed_refresh_remains_pending_without_retry_every_poll(self):
        self.due(0.0)
        self.assertTrue(self.due(.13))
        self.done(.13, False)
        self.assertFalse(self.due(.14))
        self.assertFalse(self.due(.2))
        self.assertTrue(self.due(1.0))
        self.done(1.0)
        self.assertFalse(self.due(1.01))
        self.assertFalse(self.due(2.0))

    def test_two_failed_attempts_stop_until_new_volume_event(self):
        self.assertFalse(self.due(0.0))
        self.assertTrue(self.due(.13))
        self.done(.13, False)
        self.assertFalse(self.due(.52))
        self.assertTrue(self.due(.54))
        self.done(.54, False)
        self.assertFalse(self.due(1.0))
        self.assertFalse(self.due(10.0))
        self.sink['volume']['front-left']['value'] += 1
        self.assertFalse(self.due(11.0))
        self.assertTrue(self.due(11.13))
        self.done(11.13)
        self.assertFalse(self.due(20.0))

    def test_retain_drops_disconnected_and_old_port_trackers(self):
        self.settle_initial()
        name = self.sink['name']
        self.tracker.retain({name: self.record}, {name: self.node})
        self.assertFalse(self.due(.5))
        self.tracker.retain({}, {})
        self.assertFalse(self.due(1.0))
        self.assertTrue(self.due(1.13))
        self.done(1.13)
        self.sink['active_port']['name'] = 'analog-output-other'
        self.record = self.make_record()
        self.tracker.retain({name: self.record}, {name: self.node})
        self.settle_initial(2.0)
        self.sink['active_port']['name'] = 'analog-output-speaker'
        self.record = self.make_record()
        self.tracker.retain({name: self.record}, {name: self.node})
        self.assertFalse(self.due(3.0))
        self.assertTrue(self.due(3.13))

    def test_recreated_node_and_changed_port_get_fresh_refresh(self):
        self.settle_initial()
        self.node = node(id=77, serial=77)
        self.record = self.make_record()
        self.due(1.0)
        self.assertTrue(self.due(1.13))
        self.done(1.13)
        self.assertFalse(self.due(1.2))
        self.sink['active_port']['name'] = 'analog-output-other'
        self.record = self.make_record()
        self.due(2.0)
        self.assertTrue(self.due(2.13))
        self.done(2.13)
        self.assertFalse(self.due(3.0))


if __name__ == '__main__':
    unittest.main()
