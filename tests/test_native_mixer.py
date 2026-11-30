"""ACP output profiles must never rewrite the microphone's mixer configuration."""
import os
import resource
import shutil
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from native_mixer import find_profile, prepare_profile, prepared_paths
import native_mixer


class PlaybackStepProbeTests(unittest.TestCase):
    def fake_mixer(self):
        # These tuples emulate the ALSA-reported, *raw* ranges and centi-dB
        # values; no named headset/percentage heuristic is involved.
        controls = {
            1: ('Wireless Speaker', 0, 0, 64, 64, 0, -100, True, False),
            2: ('PCM', 1, 1, 255, 255, 0, -20, True, False),
            3: ('Capture', 0, 0, 20, 20, 0, -100, False, False),
            4: ('Shared gain', 0, 0, 50, 50, 0, -100, True, True),
            5: ('Has analog boost', 0, 0, 50, 30, 0, 1900, True, False),
            6: ('Coarse step', 0, 0, 20, 20, 0, -400, True, False),
            7: ('Next step muted', 0, 0, 1, 1, 0, -9999999, True, False),
            8: ('Invalid range', 0, 10, 10, 10, 0, -100, True, False),
            9: ('Missing dB data', 0, 0, 64, None, 0, None, True, False),
            10: ('Already attenuated', 0, 0, 60, 60, -600, -650, True, False),
            11: ('Reversed dB', 0, 0, 30, 30, -100, 100, True, False),
        }
        def output(arg, value):
            if value is None:
                return -22
            arg._obj.value = value
            return 0
        def open_mixer(handle, mode):
            return output(handle, 42)
        def volume_range(e, low, high):
            return output(low, controls[e][2]) or output(high, controls[e][3])
        def volume_db(e, step, db):
            return output(db, controls[e][5 if step == controls[e][3] else 6])
        lib = Mock(spec=[
            'snd_mixer_open', 'snd_mixer_attach', 'snd_mixer_selem_register',
            'snd_mixer_load', 'snd_mixer_close', 'snd_mixer_first_elem',
            'snd_mixer_elem_next', 'snd_mixer_selem_is_active',
            'snd_mixer_selem_get_name', 'snd_mixer_selem_get_index',
            'snd_mixer_selem_has_playback_volume', 'snd_mixer_selem_has_common_volume',
            'snd_mixer_selem_get_playback_volume_range', 'snd_mixer_selem_ask_playback_dB_vol',
            'snd_mixer_selem_ask_playback_vol_dB',
        ])
        lib.snd_mixer_open.side_effect = open_mixer
        lib.snd_mixer_attach.return_value = 0
        lib.snd_mixer_selem_register.return_value = 0
        lib.snd_mixer_load.return_value = 0
        lib.snd_mixer_close.return_value = 0
        lib.snd_mixer_first_elem.return_value = 1
        lib.snd_mixer_elem_next.side_effect = lambda e: e + 1 if e < len(controls) else None
        lib.snd_mixer_selem_is_active.return_value = 1
        lib.snd_mixer_selem_get_name.side_effect = lambda e: controls[e][0].encode()
        lib.snd_mixer_selem_get_index.side_effect = lambda e: controls[e][1]
        lib.snd_mixer_selem_has_playback_volume.side_effect = lambda e: controls[e][7]
        lib.snd_mixer_selem_has_common_volume.side_effect = lambda e: controls[e][8]
        lib.snd_mixer_selem_get_playback_volume_range.side_effect = volume_range
        lib.snd_mixer_selem_ask_playback_dB_vol.side_effect = lambda e, db, rounding, step: output(step, controls[e][4])
        lib.snd_mixer_selem_ask_playback_vol_dB.side_effect = volume_db
        return lib

    def test_reads_attached_card_and_reserves_only_safe_playback_controls(self):
        lib = self.fake_mixer()
        with patch('ctypes.CDLL', return_value=lib):
            result = native_mixer.reserved_playback_steps('7')
        self.assertEqual(result, {('Wireless Speaker', 0): 63,
                                  ('PCM', 1): 254, ('Already attenuated', 0): 59})
        self.assertEqual(lib.snd_mixer_attach.call_args.args[1], b'hw:7')
        self.assertTrue(all(args[1:3] == (0, 1)
                            for args, kwargs in lib.snd_mixer_selem_ask_playback_dB_vol.call_args_list))
        lib.snd_mixer_close.assert_called_once()

    def test_mixer_open_or_load_failure_is_distinguished_from_no_safe_step(self):
        lib = self.fake_mixer()
        lib.snd_mixer_load.return_value = -19
        with patch('ctypes.CDLL', return_value=lib), self.assertRaises(OSError):
            native_mixer.reserved_playback_steps('7')
        lib.snd_mixer_close.assert_called_once()
        lib = self.fake_mixer()
        lib.snd_mixer_first_elem.return_value = None
        with patch('ctypes.CDLL', return_value=lib):
            self.assertEqual(native_mixer.reserved_playback_steps('7'), {})


class NativeMixerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.paths = self.root / 'paths'
        self.paths.mkdir()
        self.profile = self.root / 'default.conf'
        self.profile.write_text('[General]\nauto-profiles = yes\n.include mappings.conf\n')
        (self.root / 'mappings.conf').write_text(
            '[Mapping analog-stereo]\ndevice-strings = front:%f\n'
            'paths-output = analog-output\npaths-input = analog-input-mic\n')
        (self.paths / 'analog-output.conf').write_text(
            '[General]\npriority = 99\n[Jack Headphone]\nstate.plugged = yes\n'
            '.include analog-output.conf.common\n')
        (self.paths / 'analog-output.conf.common').write_text(
            '[Element PCM]\nvolume = merge\nswitch = mute\n'
            '[Element Master]\nvolume = merge # keep this comment\n')
        (self.paths / 'analog-input-mic.conf').write_text('[Element Mic]\nvolume = merge\n')
        self.out = self.root / 'generated'

    def test_preserves_input_ports_and_recursive_output_includes(self):
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        result = prepare_profile(self.profile, self.out, self.paths)
        self.assertEqual(result, self.out / 'profile-sets/default.conf')
        self.assertIn('paths-input = analog-input-mic', result.read_text())
        published = prepared_paths(result)
        token = next(n[:-5] for n in published if n.endswith('-analog-output.conf'))
        self.assertIn('paths-output = ' + token, result.read_text())
        self.assertNotIn('/', token)
        output = published[token + '.conf'].read_text()
        self.assertIn('[Jack Headphone]\nstate.plugged = yes', output)
        common = next(p for n, p in published.items() if n.endswith('-analog-output.conf.common')).read_text()
        self.assertIn('volume = zero', common)
        self.assertIn('switch = mute', common)
        self.assertNotIn('volume = merge', common)
        self.assertFalse((self.out / 'paths/analog-input-mic.conf').exists())
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_fixed_pcm_does_not_apply_to_other_elements(self):
        prepare_profile(self.profile, self.out, self.paths, fixed_pcm=61)
        common = next(self.out.glob('paths/*-analog-output.conf.common')).read_text()
        self.assertIn('[Element PCM]\nvolume = 61', common)
        self.assertIn('[Element Master]\nvolume = zero', common)

    def test_generic_steps_match_quoted_and_indexed_output_elements_only(self):
        common = self.paths / 'analog-output.conf.common'
        common.write_text('[Element "Wireless Speaker",2]\nvolume = merge # preserve comment\n'
                          'switch = mute\n[Element Wireless Speaker]\nvolume = merge\n'
                          '[Element PCM,1]\nvolume = merge\n[Element PCM]\nvolume = merge\n'
                          '[Element Capture]\nvolume = merge\ndirection = capture\n'
                          '[Element Limited]\nvolume = merge\nvolume-limit = 31\n'
                          '[Element Within Limit]\nvolume = merge\nvolume-limit = 63\n')
        mic = self.paths / 'analog-input-mic.conf'
        mic_before = mic.read_bytes()
        steps = {('Wireless Speaker', 2): 31, ('PCM', 1): 127,
                 ('Capture', 0): 10, ('Mic', 0): 20, ('Limited', 0): 63,
                 ('Within Limit', 0): 63}
        applied = set()
        prepare_profile(self.profile, self.out, self.paths, steps=steps, applied=applied)
        common = next(self.out.glob('paths/*-analog-output.conf.common')).read_text()
        self.assertIn('[Element "Wireless Speaker",2]\nvolume = 31 # preserve comment\nswitch = mute', common)
        self.assertIn('[Element Wireless Speaker]\nvolume = zero', common)
        self.assertIn('[Element PCM,1]\nvolume = 127', common)
        self.assertIn('[Element PCM]\nvolume = zero', common)
        self.assertNotIn('volume = 10', common)
        self.assertIn('[Element Limited]\nvolume = zero\nvolume-limit = 31', common)
        self.assertIn('[Element Within Limit]\nvolume = 63\nvolume-limit = 63', common)
        self.assertEqual(applied, {('Wireless Speaker', 2), ('PCM', 1), ('Within Limit', 0)})
        self.assertEqual(mic.read_bytes(), mic_before)

    def test_shared_output_include_respects_capture_and_limit_overrides(self):
        (self.paths / 'analog-output.conf').write_text(
            '.include analog-output.conf.common\n[Element PCM]\nvolume-limit = 31\n'
            '[Element Master]\ndirection = capture\n')
        applied = set()
        prepare_profile(self.profile, self.out, self.paths,
                        steps={('PCM', 0): 63, ('Master', 0): 63}, applied=applied)
        common = next(self.out.glob('paths/*-analog-output.conf.common')).read_text()
        self.assertEqual(applied, set())
        self.assertNotIn('volume = 63', common)

    def test_explicit_profile_decibel_fix_retains_stock_unity_mapping(self):
        # A profile can supply its own calibration, superseding ALSA's dB map.
        (self.root / 'mappings.conf').write_text(
            (self.root / 'mappings.conf').read_text() + '\n[DecibelFix PCM]\ndB-values = 0:-64.0 64:12.0\n')
        applied = set()
        prepare_profile(self.profile, self.out, self.paths,
                        steps={('PCM', 0): 63, ('Master', 0): 63}, applied=applied)
        common = next(self.out.glob('paths/*-analog-output.conf.common')).read_text()
        self.assertIn('[Element PCM]\nvolume = zero', common)
        self.assertIn('[Element Master]\nvolume = 63', common)
        self.assertEqual(applied, {('Master', 0)})

    def test_missing_output_fails_without_publishing_profile(self):
        (self.paths / 'analog-output.conf.common').unlink()
        with self.assertRaises(FileNotFoundError):
            prepare_profile(self.profile, self.out, self.paths)
        self.assertFalse((self.out / 'profile-sets/default.conf').exists())

    def test_traversal_rejected(self):
        (self.root / 'mappings.conf').write_text('[Mapping a]\npaths-output = ../escape\n')
        with self.assertRaises(ValueError):
            prepare_profile(self.profile, self.out, self.paths)

    def test_duplicate_basenames_rejected(self):
        (self.paths / 'nested').mkdir()
        (self.paths / 'nested/analog-output.conf').write_text('[Element PCM]\nvolume = merge\n')
        (self.root / 'mappings.conf').write_text('[Mapping a]\npaths-output = analog-output nested/analog-output\n')
        with self.assertRaises(ValueError):
            prepare_profile(self.profile, self.out, self.paths)

    def test_recursive_include_cycle_rejected(self):
        (self.paths / 'analog-output.conf.common').write_text('.include analog-output.conf\n')
        with self.assertRaises(ValueError):
            prepare_profile(self.profile, self.out, self.paths)

    def test_nested_include_preserves_parent_section(self):
        self.profile.write_text('[General]\n.include mappings.conf\nauto-profiles = yes\n')
        (self.paths / 'analog-output.conf.common').write_text('.include pcm.conf\n')
        (self.paths / 'pcm.conf').write_text('[Element PCM]\nvolume = merge\nswitch = mute\n')
        result = prepare_profile(self.profile, self.out, self.paths)
        self.assertTrue(result.read_text().endswith('[General]\nauto-profiles = yes\n'))
        self.assertIn('volume = zero', next(self.out.glob('paths/*-pcm.conf')).read_text())

    def test_include_symlink_cannot_escape_source_root(self):
        (self.paths / 'analog-output.conf.common').unlink()
        (self.paths / 'analog-output.conf.common').symlink_to(self.profile)
        with self.assertRaises(ValueError):
            prepare_profile(self.profile, self.out, self.paths)

    def test_destination_symlink_cannot_overwrite_input(self):
        prepared = prepare_profile(self.profile, self.out, self.paths)
        original = self.paths / 'analog-input-mic.conf'
        before = original.read_bytes()
        output = next(p for n, p in prepared_paths(prepared).items() if n.endswith('-analog-output.conf'))
        output.unlink()
        output.symlink_to(original)
        with self.assertRaises(ValueError):
            prepare_profile(self.profile, self.out, self.paths)
        self.assertEqual(original.read_bytes(), before)

    def test_repeated_mappings_use_same_basename_lookup_key(self):
        mappings = self.root / 'mappings.conf'
        mappings.write_text(mappings.read_text() + '[Mapping second]\npaths-output = analog-output\n')
        result = prepare_profile(self.profile, self.out, self.paths)
        tokens = [line.split('=', 1)[1].strip() for line in result.read_text().splitlines()
                  if line.startswith('paths-output')]
        self.assertEqual(tokens[0], tokens[1])
        self.assertEqual(tokens[0], Path(tokens[0]).name)
        self.assertTrue((self.out / 'paths' / (tokens[0] + '.conf')).is_file())

    def test_private_profiles_get_distinct_output_names(self):
        first = prepare_profile(self.profile, self.out, self.paths)
        second = prepare_profile(self.profile, self.root / 'second', self.paths)
        self.assertFalse(set(prepared_paths(first)) & set(prepared_paths(second)))

    @unittest.skipUnless(os.environ.get('OAB_TEST_ACP_CARD') and shutil.which('spa-acp-tool'),
                         'Set OAB_TEST_ACP_CARD for the read-only native ACP regression test')
    def test_actual_acp_reuses_paths_across_null_pcm_mappings(self):
        # Null PCMs exercise ACP's actual path hashmaps even while real audio is busy.
        # No profile is activated, and mixer path selection is explicitly disabled.
        self.profile.write_text('[General]\nauto-profiles = yes\n' + ''.join(
            f'[Mapping output-{i}]\ndirection = output\ndevice-strings = null\n'
            'channel-map = left,right\npaths-output = analog-output\n' for i in range(2)))
        prepared = prepare_profile(self.profile, self.out, self.paths)
        env = dict(os.environ, ACP_PATHS_DIR=str(self.out / 'paths'))

        def probe(profile):
            props = (f'device.profile-set={profile} api.acp.auto-profile=false '
                     'api.acp.auto-port=false api.alsa.disable-mixer-path=true '
                     'api.acp.disable-pro-audio=true')
            return subprocess.run(['spa-acp-tool', '-c', os.environ['OAB_TEST_ACP_CARD'],
                                   '-p', props, 'list-profiles'], env=env,
                                  capture_output=True, text=True, timeout=20,
                                  preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_CORE, (0, 0)))

        good = probe(prepared)
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertIn('output:output-0', good.stderr)
        self.assertIn('output:output-1', good.stderr)
        token = next(line.split('=', 1)[1].strip() for line in prepared.read_text().splitlines()
                     if line.startswith('paths-output'))
        old = self.root / 'absolute-path-regression.conf'
        old.write_text(prepared.read_text().replace('paths-output = ' + token,
                       'paths-output = ' + str(self.out / 'paths' / token)))
        broken = probe(old)
        self.assertEqual(broken.returncode, -6, broken.stderr)
        self.assertIn('profile_set_add_path', broken.stderr)

    def test_profile_search_environment_and_absolute_paths(self):
        with patch.dict(os.environ, {'ACP_PROFILES_DIR': str(self.root)}, clear=False):
            self.assertEqual(find_profile(), self.profile)
            self.assertEqual(find_profile(str(self.profile)), self.profile)
        with self.assertRaises(FileNotFoundError):
            find_profile(str(self.root / 'absent.conf'))

    def test_user_profile_search_before_system(self):
        preferred = self.root / 'alsa-card-profile/mixer/profile-sets/default.conf'
        preferred.parent.mkdir(parents=True)
        preferred.write_text('[General]\nauto-profiles = yes\n')
        with patch.dict(os.environ, {'ACP_PROFILES_DIR': '', 'XDG_CONFIG_HOME': str(self.root)}):
            self.assertEqual(find_profile(), preferred)


if __name__ == '__main__':
    unittest.main()
