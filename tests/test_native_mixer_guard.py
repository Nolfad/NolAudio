"""A fixed ACP playback path must not acquire a second volume owner."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import native_mixer
from native_mixer_guard import MixerGuard, MixerReading


class MixerGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='oab-guard-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.sysfs = self.root/'sys'
        self.usb = self.sysfs/'devices'/'pci0000:00'/'usb3'/'3-1'
        self.usb.mkdir(parents=True)
        (self.usb/'uevent').write_text('DEVTYPE=usb_device\n')
        card = self.usb/'3-1:1.0'/'sound'/'card1'
        card.mkdir(parents=True)
        (card/'id').write_text('Wireless\n')
        (self.sysfs/'class'/'sound').mkdir(parents=True)
        (self.sysfs/'class'/'sound'/'card1').symlink_to(card)
        self.event(self.usb, 2, 'e000000000000 0')
        paths = self.root/'stock-paths'
        paths.mkdir()
        self.source = self.root/'default.conf'
        self.source.write_text('[Mapping analog-stereo]\npaths-output = analog-output headphones\n')
        (paths/'analog-output.conf').write_text(
            '[Element Master]\nvolume = merge\n.include common.conf\n'
            '[Element Inactive]\nvolume = off\n'
            '[Element Shared]\nvolume = merge\n'
            '[Element Unreserved]\nvolume = merge\n')
        (paths/'headphones.conf').write_text(
            '[Element Master]\nvolume = off\n.include common.conf\n'
            '[Element Inactive]\nvolume = merge\n')
        (paths/'common.conf').write_text(
            '[Element PCM]\nvolume = merge\n'
            '[Element Mic]\ndirection = capture\nvolume = merge\n')
        steps = {(k, 0): 60 for k in ('Master', 'PCM', 'Inactive', 'Shared', 'Unreserved', 'Mic')}
        self.profile = native_mixer.prepare_profile(self.source, self.root/'prepared', paths, steps=steps)
        line = next(s for s in self.profile.read_text().splitlines() if s.startswith('paths-output'))
        self.primary, self.headphones = line.split('=', 1)[1].strip().split()
        self.sink = {
            'name': 'alsa_output.usb-fake.analog-stereo', 'index': 20,
            'active_port': self.primary, 'ports': [self.primary, self.headphones],
            'properties': {'device.bus':'usb', 'device.name':'alsa_card.usb-fake',
                           'device.profile.name':'analog-stereo', 'alsa.card':'1',
                           'alsa.id':'Wireless', 'object.serial':'25'}
        }
        self.managed = {'profile':str(self.profile), 'source':str(self.source), 'revision':2}
        self.backend = Mock()
        self.readings = {
            ('PCM', 0): MixerReading(60, (40, 45), (-2400, -1900), -400),
            ('Master', 0): MixerReading(60, (60, 60), (-400, -400), -400),
            ('Inactive', 0): MixerReading(60, (20, 20), (-4400, -4400), -400),
            ('Unreserved', 0): MixerReading(59, (20, 20), (-4400, -4400), -500),
            ('Mic', 0): MixerReading(60, (20,), (-4400,), -400),
        }
        self.backend.snapshot.side_effect = lambda: dict(self.readings)
        self.backend.write_if.return_value = True
        self.factory = Mock(return_value=self.backend)
        self.guard = MixerGuard(sysfs=self.sysfs, backend_factory=self.factory)
        self.addCleanup(self.guard.close)

    def event(self, usb, index, keys):
        event_device = usb/'3-1:1.3'/'input'/f'input{index}'
        event_device.mkdir(parents=True, exist_ok=True)
        (event_device/'capabilities').mkdir()
        (event_device/'capabilities'/'key').write_text(keys+'\n')
        event = event_device/f'event{index}'
        event.mkdir()
        (event/'device').symlink_to(event_device)
        folder = self.sysfs/'class'/'input'
        folder.mkdir(parents=True, exist_ok=True)
        (folder/f'event{index}').symlink_to(event)

    def test_only_active_prepared_numeric_playback_step_drift_is_repaired(self):
        drift = self.guard.inspect(self.sink, self.managed)
        self.assertEqual([(d.key, d.target, d.values, d.jump_db) for d in drift],
                         [(('PCM',0), 60, (40,45), 20.0)])
        self.assertTrue(self.guard.repair(self.sink, self.managed, drift))
        self.backend.write_if.assert_called_once_with(('PCM',0), (40,45), 60)
        self.factory.assert_called_once_with('1')

    def test_headset_with_hid_from_another_usb_device_is_not_touched(self):
        event = self.sysfs/'class'/'input'/'event2'
        event.unlink()
        other = self.usb.parent/'3-2'
        other.mkdir()
        (other/'uevent').write_text('DEVTYPE=usb_device\n')
        self.event(other,3,'e000000000000 0')
        self.assertEqual(self.guard.inspect(self.sink, self.managed), [])
        self.factory.assert_not_called()

    def test_non_usb_or_missing_volume_down_is_not_touched(self):
        self.sink['properties']['device.bus'] = 'pci'
        self.assertEqual(self.guard.inspect(self.sink, self.managed), [])
        self.sink['properties']['device.bus'] = 'usb'
        cap = self.sysfs/'class'/'input'/'event2'/'device'/'capabilities'/'key'
        cap.write_text('8000000000000 0\n') # KEY_VOLUMEUP only
        self.assertEqual(self.guard.inspect(self.sink, self.managed), [])
        self.factory.assert_not_called()

    def test_inactive_route_and_wrong_mapping_are_rejected(self):
        self.sink['active_port'] = 'foreign-port'
        self.assertEqual(self.guard.inspect(self.sink, self.managed), [])
        self.sink['active_port'] = self.primary
        self.sink['properties']['device.profile.name'] = 'not-the-current-mapping'
        self.assertEqual(self.guard.inspect(self.sink, self.managed), [])
        self.factory.assert_not_called()

    def test_no_port_only_guards_constants_shared_by_all_mapping_paths(self):
        self.sink['active_port'] = None
        self.sink['ports'] = []
        self.readings[('Master',0)] = MixerReading(60, (40,40), (-2400,-2400), -400)
        drift = self.guard.inspect(self.sink, self.managed)
        self.assertEqual([d.key for d in drift], [('PCM',0)])
        self.sink['ports'] = [self.primary, self.headphones]
        self.assertEqual(self.guard.inspect(self.sink, self.managed), [])

    def test_stale_drift_or_changed_route_is_never_written(self):
        drift = self.guard.inspect(self.sink, self.managed)
        self.readings[('PCM',0)] = MixerReading(60, (50,50), (-1400,-1400), -400)
        self.assertFalse(self.guard.repair(self.sink, self.managed, drift))
        self.readings[('PCM',0)] = MixerReading(60, (40,45), (-2400,-1900), -400)
        self.sink['active_port'] = self.headphones
        self.assertFalse(self.guard.repair(self.sink, self.managed, drift))
        self.backend.write_if.assert_not_called()

    def test_changed_card_identity_closes_old_handle_and_refuses_repair(self):
        drift = self.guard.inspect(self.sink, self.managed)
        card = self.sysfs/'class'/'sound'/'card1'
        first = card.resolve()
        card.unlink()
        second = first.parent/'new-card1'
        second.mkdir()
        (second/'id').write_text('Wireless\n')
        card.symlink_to(second)
        self.assertFalse(self.guard.repair(self.sink, self.managed, drift))
        self.backend.write_if.assert_not_called()
        self.backend.close.assert_called_once()

    def test_missing_card_or_backend_failure_fails_closed(self):
        self.backend.snapshot.side_effect = OSError('device disconnected')
        self.assertEqual(self.guard.inspect(self.sink, self.managed), [])
        self.backend.close.assert_called_once()
        (self.sysfs/'class'/'sound'/'card1').unlink()
        self.assertEqual(self.guard.inspect(self.sink, self.managed), [])
        self.backend.write_if.assert_not_called()

    def test_never_restores_raw_gain_mute_or_nonmatching_reserved_step(self):
        self.readings[('PCM',0)] = MixerReading(60, (0,40), (-9999999,-2400), -400)
        self.assertEqual(self.guard.inspect(self.sink, self.managed), [])
        self.readings[('PCM',0)] = MixerReading(59, (40,45), (-2400,-1900), -500)
        self.assertEqual(self.guard.inspect(self.sink, self.managed), [])

    def test_alien_include_is_not_followed(self):
        conf = self.profile.parent.parent/'paths'/(self.primary+'.conf')
        external = self.root/'outsider.conf'
        external.write_text('[Element PCM]\nvolume = 60\n')
        conf.write_text('.include '+str(external)+'\n')
        self.assertEqual(self.guard.inspect(self.sink, self.managed), [])
        self.factory.assert_not_called()

    def test_no_spurious_write_at_reserved_target_and_reuse_handle(self):
        self.readings[('PCM',0)] = MixerReading(60, (60,60), (-400,-400), -400)
        self.assertEqual(self.guard.inspect(self.sink, self.managed), [])
        self.assertEqual(self.guard.inspect(self.sink, self.managed), [])
        self.factory.assert_called_once_with('1')
        self.backend.write_if.assert_not_called()
        self.guard.close()
        self.backend.close.assert_called_once()


if __name__=='__main__':
    unittest.main()
