"""A fixed ACP playback path must not acquire a second volume owner."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch, call

import native_mixer
import native_mixer_guard
from native_mixer_guard import MixerGuard, MixerReading, _AlsaMixer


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

    def test_observation_reuses_topology_but_write_revalidates_route(self):
        # Repeated raw reads in the steady-state loop must not reparse the
        # profile and enumerate USB input interfaces on every tick.
        with patch.object(native_mixer_guard, '_route_targets', wraps=native_mixer_guard._route_targets) as parse:
            first=self.guard.inspect(self.sink,self.managed)
            second=self.guard.inspect(self.sink,self.managed)
            self.assertEqual(first,second)
            self.assertEqual(parse.call_count,1)
            # A changed physical route invalidates the cached read immediately.
            self.sink['active_port']=self.headphones
            self.assertNotEqual(self.guard.inspect(self.sink,self.managed),first)
            self.assertEqual(parse.call_count,2)
            self.sink['active_port']=self.primary
            # A write must consult the actual file even if cached observations
            # still believe the old route is valid.
            common=next((self.profile.parent.parent/'paths').glob('*common.conf'))
            common.write_text(common.read_text().replace('volume = 60','volume = off'))
            self.assertFalse(self.guard.repair(self.sink,self.managed,first))
            self.backend.write_if.assert_not_called()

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

    def unity_path(self):
        common = next((self.profile.parent.parent/'paths').glob('*common.conf'))
        common.write_text(common.read_text().replace('volume = 60', 'volume = 61'))
        self.readings[('PCM',0)] = MixerReading(60, (40,45), (-2400,-1900), -400, -300)

    def test_only_explicit_unity_policy_repairs_verified_numeric_high(self):
        self.unity_path()
        self.assertEqual(self.guard.inspect(self.sink, self.managed), [])
        self.managed['policy'] = 'unity'
        drift = self.guard.inspect(self.sink, self.managed)
        self.assertEqual([(d.key, d.target, d.values, d.jump_db) for d in drift],
                         [(('PCM',0),61,(40,45),21.0)])
        self.assertTrue(self.guard.repair(self.sink, self.managed, drift))
        self.backend.write_if.assert_called_once_with(('PCM',0),(40,45),61)

    def test_unity_drift_requires_current_policy_and_valid_unity_db(self):
        self.unity_path()
        self.managed['policy'] = 'unity'
        drift = self.guard.inspect(self.sink, self.managed)
        self.managed.pop('policy')
        self.assertFalse(self.guard.repair(self.sink,self.managed,drift))
        self.managed['policy'] = 'unity'
        self.readings[('PCM',0)] = MixerReading(60,(40,45),(-2400,-1900),-400)
        self.assertEqual(self.guard.inspect(self.sink,self.managed), [])
        self.backend.write_if.assert_not_called()

    def test_unity_policy_never_repairs_a_reserved_step_or_already_full_channel(self):
        self.managed['policy']='unity'
        self.assertEqual(self.guard.inspect(self.sink,self.managed), [])
        self.unity_path()
        self.readings[('PCM',0)] = MixerReading(60,(61,61),(-300,-300),-400,-300)
        self.assertEqual(self.guard.inspect(self.sink,self.managed), [])
        self.backend.write_if.assert_not_called()

    def test_backend_accepts_only_observed_reserved_or_validated_unity_raw(self):
        mixer=object.__new__(_AlsaMixer)
        mixer.lib=Mock()
        mixer.lib.snd_mixer_selem_set_playback_volume_all.return_value=0
        key=('PCM',0)
        mixer._elements=Mock(return_value={key:(9,MixerReading(60,(40,45),(-2400,-1900),-400,-300))})
        self.assertFalse(mixer.write_if(key,(40,45),62))
        self.assertFalse(mixer.write_if(key,(41,45),61))
        mixer.lib.snd_mixer_selem_set_playback_volume_all.assert_not_called()
        self.assertTrue(mixer.write_if(key,(40,45),61))
        mixer.lib.snd_mixer_selem_set_playback_volume_all.assert_called_once_with(9,61)
        mixer.lib.snd_mixer_selem_set_playback_volume_all.reset_mock()
        mixer._elements.return_value={key:(9,MixerReading(60,(40,45),(-2400,-1900),-400))}
        self.assertFalse(mixer.write_if(key,(40,45),61))
        mixer.lib.snd_mixer_selem_set_playback_volume_all.assert_not_called()

    def test_rearm_healthy_cached_unity_pulses_only_active_verified_control(self):
        self.unity_path()
        self.managed['policy']='unity'
        self.readings[('PCM',0)] = MixerReading(60,(61,61),(-300,-300),-400,-300)
        self.backend.rearm_if.return_value=True
        self.assertEqual(self.guard.inspect(self.sink,self.managed), [])
        self.assertTrue(self.guard.rearm(self.sink,self.managed))
        self.backend.rearm_if.assert_called_once_with(('PCM',0),61)
        self.backend.write_if.assert_not_called()
        self.factory.assert_called_once_with('1')

    def test_rearm_cached_reserve_and_refuse_devices_with_raw_drift(self):
        self.backend.rearm_if.return_value=True
        self.assertFalse(self.guard.rearm(self.sink,self.managed))
        self.backend.rearm_if.assert_not_called()
        self.readings.pop(('Master',0))
        self.readings[('PCM',0)] = MixerReading(60,(60,60),(-400,-400),-400,-300)
        self.assertTrue(self.guard.rearm(self.sink,self.managed))
        self.backend.rearm_if.assert_called_once_with(('PCM',0),60)

    def test_rearm_refuses_changed_identity_or_route(self):
        self.unity_path()
        self.managed['policy']='unity'
        self.readings[('PCM',0)] = MixerReading(60,(61,61),(-300,-300),-400,-300)
        context=self.guard._context(self.sink,self.managed)
        with patch.object(self.guard,'_context',side_effect=[context,None]):
            self.assertFalse(self.guard.rearm(self.sink,self.managed))
        self.backend.rearm_if.assert_not_called()

    def fake_rearm_mixer(self,target):
        mixer=object.__new__(_AlsaMixer)
        mixer.lib=Mock()
        lib=mixer.lib
        key=('PCM',0)
        db=-300 if target==61 else -400
        mixer._elements=Mock(return_value={key:(9,MixerReading(60,(target,target),(db,db),-400,-300))})
        def volume_range(element,low,high):
            low._obj.value=0
            high._obj.value=61
            return 0
        def volume_db(element,raw,result):
            result._obj.value=(-6400+raw*100)
            return 0
        lib.snd_mixer_selem_get_playback_volume_range.side_effect=volume_range
        lib.snd_mixer_selem_ask_playback_vol_dB.side_effect=volume_db
        lib.snd_mixer_selem_set_playback_volume_all.return_value=0
        return mixer,key

    def test_backend_rearm_writes_only_safe_lower_then_exact_target(self):
        for target in (60,61):
            mixer,key=self.fake_rearm_mixer(target)
            self.assertTrue(mixer.rearm_if(key,target))
            self.assertEqual(mixer.lib.snd_mixer_selem_set_playback_volume_all.call_args_list,
                             [call(9,target-1),call(9,target)])

    def test_backend_rearm_refuses_raw_mismatch_and_coarse_or_mute_neighbor(self):
        for db in (-1000,-9999999):
            mixer,key=self.fake_rearm_mixer(60)
            def neighbor_db(element,raw,result):
                result._obj.value=db
                return 0
            mixer.lib.snd_mixer_selem_ask_playback_vol_dB.side_effect=neighbor_db
            self.assertFalse(mixer.rearm_if(key,60))
            mixer.lib.snd_mixer_selem_set_playback_volume_all.assert_not_called()
        mixer,key=self.fake_rearm_mixer(60)
        self.assertFalse(mixer.rearm_if(key,61)) # cached value does not match
        mixer.lib.snd_mixer_selem_set_playback_volume_all.assert_not_called()

    def test_backend_rearm_attempts_restore_even_if_lower_write_failed(self):
        mixer,key=self.fake_rearm_mixer(61)
        setter=mixer.lib.snd_mixer_selem_set_playback_volume_all
        setter.side_effect=[-5,0]
        with self.assertRaises(OSError):
            mixer.rearm_if(key,61)
        self.assertEqual(setter.call_args_list,[call(9,60),call(9,61)])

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
