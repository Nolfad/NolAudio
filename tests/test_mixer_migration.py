"""Test software/hardware volume compatibility across install, upgrade and hotplug."""
import contextlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

import native
import native_mixer


class MixerMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stock = self.root / 'stock'
        self.stock.mkdir()
        self.paths = self.stock / 'paths'
        self.paths.mkdir()
        self.source = self.stock / 'default.conf'
        self.source.write_text('[Mapping stereo]\npaths-output = speaker\npaths-input = mic\n')
        (self.paths / 'speaker.conf').write_text('[Element Speaker]\nvolume = merge\n')
        (self.paths / 'mic.conf').write_text('[Element Mic]\nvolume = merge\n')
        self.app = self.root / 'app'
        self.name = 'alsa_card.usb-test'
        self.old = native_mixer.prepare_profile(self.source, self.app / 'mixer' / 'old', self.paths)
        self.old_files = {p: p.read_bytes() for p in (self.app / 'mixer').rglob('*') if p.is_file()}
        self.known = {'profile': str(self.old), 'source': str(self.source)}
        self.config = {'enabled': True, 'target': 'default', 'curve': 'boost', 'mixer_cards': {self.name: self.known}}
        for key, val in {'APP': self.app, 'SETTINGS': self.root / 'settings.json'}.items():
            self.stack.enter_context(patch.object(native.b, key, val))
        for key, val in {'RULE': self.root / 'rule', 'BASE': self.root / 'baseline.json',
                         'ACP_PATHS': self.root / 'user-paths', 'ACP_STOCK_PATHS': self.paths}.items():
            self.stack.enter_context(patch.object(native, key, val, create=True))
        native.b.save(native.b.SETTINGS, self.config)
        native.b.save(native.BASE, {'files': {str(native.RULE): None}})
        rules = [{'matches': [{'device.name': self.name}], 'actions': {'update-props': {'device.profile-set': self.known['profile']}}}]
        self.rule = native.MARKER + '\nmonitor.alsa.rules = ' + json.dumps(rules, indent=2) + '\n'
        native.b.atomic(native.RULE, self.rule)
        self.sink = {'name': 'alsa_output.usb-test.stereo', 'flags': [], 'mute': False,
                     'volume': {'L': {'value': 24000}, 'R': {'value': 22000}},
                     'properties': {'device.name': self.name, 'device.id': '42'}}
        self.card = {'name': self.name, 'properties': {'device.name': self.name, 'object.id': '42',
                                                       'api.alsa.card': '7', 'device.profile-set': str(self.old)}}
        self.sinks = [self.sink]
        self.cards = [self.card]
        self.stack.enter_context(patch.object(native.b, 'sinks', side_effect=lambda: self.sinks))
        self.stack.enter_context(patch.object(native.b, 'run', side_effect=lambda *args, **kw: Mock(stdout=json.dumps(self.cards))))
        self.levels = {self.sink['name']: {'volume': [24000, 22000], 'mute': False}}
        self.stack.enter_context(patch.object(native, 'level_snapshot', return_value=self.levels))
        self.restart = self.stack.enter_context(patch.object(native, 'restart_policy'))
        self.restore = self.stack.enter_context(patch.object(native, 'restore_levels'))
        self.probe = self.stack.enter_context(patch.object(native_mixer, 'reserved_playback_steps', return_value={('Speaker', 0): 99}, create=True))

    def test_old_active_managed_card_without_hw_volume_flag_migrates_once(self):
        self.assertTrue(native.prepare_mixers())
        updated = native.settings()['mixer_cards'][self.name]
        profile = Path(updated['profile'])
        self.assertNotEqual(profile, self.old)
        self.assertEqual(updated['source'], str(self.source))
        self.assertIn('volume = 99', next(iter(native_mixer.prepared_paths(profile).values())).read_text())
        self.assertIn('paths-input = mic', profile.read_text())
        self.assertIn(str(profile), native.RULE.read_text())
        self.assertEqual(self.old_files, {p: p.read_bytes() for p in self.old_files})
        self.probe.assert_called_once_with('7')
        self.restart.assert_called_once_with(self.levels)
        self.restore.assert_called_once_with(self.levels)
        self.assertFalse(native.prepare_mixers())
        self.restart.assert_called_once()
        self.probe.assert_called_once()

    def test_unchanged_control_updates_metadata_without_restarting_audio(self):
        self.probe.return_value = {}
        self.assertFalse(native.prepare_mixers())
        self.assertFalse(native.prepare_mixers())
        self.assertEqual(native.settings()['mixer_cards'][self.name]['profile'], str(self.old))
        self.assertEqual(native.RULE.read_text(), self.rule)
        self.probe.assert_called_once()
        self.restart.assert_not_called()

    def test_non_matching_control_does_not_restart(self):
        self.probe.return_value = {('Other', 0): 19}
        self.assertFalse(native.prepare_mixers())
        self.assertEqual(native.settings()['mixer_cards'][self.name]['profile'], str(self.old))
        self.assertEqual(native.RULE.read_text(), self.rule)
        self.restart.assert_not_called()

    def test_disconnected_old_card_is_deferred_until_it_arrives(self):
        self.sinks = []
        self.cards = []
        self.assertFalse(native.prepare_mixers())
        self.assertEqual(native.settings(), self.config)
        self.probe.assert_not_called()
        self.restart.assert_not_called()
        self.sinks = [self.sink]
        self.cards = [self.card]
        self.assertTrue(native.prepare_mixers())
        self.restart.assert_called_once()

    def test_probe_failure_does_not_destroy_working_profile_and_retries(self):
        self.probe.side_effect = [OSError('temporarily unavailable'), {('Speaker', 0): 99}]
        self.assertFalse(native.prepare_mixers())
        self.assertEqual(native.settings(), self.config)
        self.restart.assert_not_called()
        self.assertTrue(native.prepare_mixers())
        self.restart.assert_called_once()

    def test_failed_policy_restart_restores_old_rule_configuration_and_profile(self):
        self.restart.side_effect = [native.b.BridgeError('cannot restart'), None]
        with self.assertRaisesRegex(native.b.BridgeError, 'cannot restart'):
            native.prepare_mixers()
        self.assertEqual(native.settings(), self.config)
        self.assertEqual(native.RULE.read_text(), self.rule)
        self.assertEqual(self.old_files, {p: p.read_bytes() for p in self.old_files})
        self.assertEqual(self.restart.call_count, 2)

    def test_rejected_profile_restores_old_profile_if_card_still_connected(self):
        def reject_once(levels):
            self.sinks = [] if self.restart.call_count == 1 else [self.sink]
        self.restart.side_effect = reject_once
        with self.assertRaises(native.b.BridgeError):
            native.prepare_mixers()
        self.assertEqual(native.settings(), self.config)
        self.assertEqual(native.RULE.read_text(), self.rule)
        self.assertEqual(self.restart.call_count, 2)

    def test_missing_stock_profile_preserves_usable_existing_profile(self):
        self.source.unlink()
        self.assertFalse(native.prepare_mixers())
        self.assertEqual(native.settings(), self.config)
        self.assertEqual(native.RULE.read_text(), self.rule)
        self.restart.assert_not_called()

    def test_new_hardware_is_probed_without_model_specific_names(self):
        native.b.save(native.b.SETTINGS, dict(self.config, mixer_cards={}))
        self.card['properties']['device.profile-set'] = str(self.source)
        self.sink['flags'] = ['HW_VOLUME_CTRL']
        self.assertTrue(native.prepare_mixers())
        updated = native.settings()['mixer_cards'][self.name]
        self.assertIn('volume = 99', next(iter(native_mixer.prepared_paths(Path(updated['profile'])).values())).read_text())
        self.probe.assert_called_once_with('7')

    def test_pending_signature_detects_old_card_even_without_hw_volume_flag(self):
        self.assertTrue(native.pending_mixers(self.config, self.sinks))
        self.assertFalse(native.pending_mixers(self.config, []))
        native.prepare_mixers()
        self.assertFalse(native.pending_mixers(native.settings(), self.sinks))

    def test_daemon_defers_migration_while_an_update_or_ui_command_owns_lock(self):
        with patch.object(native.b, 'STATE', self.root), patch.object(native, 'prepare_mixers') as prepare:
            with (self.root / 'native.lock').open('a') as held:
                native.b.fcntl.flock(held, native.b.fcntl.LOCK_EX)
                self.assertFalse(native.prepare_mixers_daemon())
                prepare.assert_not_called()
            self.assertTrue(native.prepare_mixers_daemon())
            prepare.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
