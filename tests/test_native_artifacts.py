"""Check that every versioned native plugin really exists in the install build.

Unit tests with a mocked PLUGINS mapping cannot detect a filename mismatch
between the real compiler and the native upgrade path.
"""
import ctypes as ct
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

import native
from test_all import DPtr

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which('gcc'), 'gcc required for native artifact build')
class NativeArtifactTests(unittest.TestCase):
    def test_all_native_plugin_sources_match_real_staged_build(self):
        # Production compile_plugins uses OAB_LSP_LIBRARY; allow the same
        # extracted distro fixture used by the upstream-LSP DSP tests.
        fixture = os.environ.get('OAB_LSP_LIBRARY') or os.environ.get('NOLAUDIO_LSP_LIBRARY')
        override = {'OAB_LSP_LIBRARY': fixture} if fixture else {}
        with mock.patch.dict(os.environ, override):
            try:
                native.b.lsp_library()
            except native.b.BridgeError:
                if fixture:
                    raise
                self.skipTest('official LSP LADSPA build dependency unavailable')
            with tempfile.TemporaryDirectory(prefix='oab-native-artifacts-') as folder:
                root = Path(folder)
                stage = root / 'app.native-staging'
                shutil.copytree(ROOT / 'src', stage / 'src')
                shutil.copytree(ROOT / 'vendor', stage / 'vendor')
                # Use the actual installer compiler and the complete production
                # PLUGINS mapping, including compatibility-era artifacts.
                native.b.compile_plugins(stage)
                built = set((stage / 'lib').glob('liboab_*.so'))
                self.assertEqual(set(native.plugin_sources(stage)), set(native.PLUGINS.values()))
                self.assertEqual(set(native.plugin_sources(stage).values()), built,
                                 'installer expects paths different from the real compiler output')
                self.assertEqual(len(built), len(native.PLUGINS))
                app = root / 'app'
                stage.rename(app)
                expected_labels = {
                    'dynamics': {b'oab_stereo_dynamics'},
                    'volume': {b'oab_volume_curve'},
                    'clean': {b'oab_clean_gain', b'oab_leveling_gain', b'oab_leveling_dialogue_gain'},
                    'music': {b'oab_music_enhance'},
                    'film': {b'oab_lsp_film_gain', b'oab_lsp_film_dialogue_gain'},
                }
                # Exercise the same post-rename sources and atomic copy helper
                # as native.install, but keep every destination in the temp
                # directory. Verify the resulting descriptors, not just names.
                self.assertEqual(set(native.PLUGINS), set(expected_labels))
                sources = native.plugin_sources(app)
                self.assertEqual(sources[native.PLUGINS['film']], app / 'lib/liboab_lsp_film.so')
                for stem, destination in native.PLUGINS.items():
                    with self.subTest(stem=stem):
                        source = sources[destination]
                        self.assertTrue(source.is_file(), str(source))
                        installed = root / '.ladspa' / destination.name
                        native.install_plugin(source, installed)
                        self.assertEqual(installed.read_bytes(), source.read_bytes())
                        library = ct.CDLL(str(installed))
                        descriptor = library.ladspa_descriptor
                        descriptor.argtypes = [ct.c_ulong]
                        descriptor.restype = DPtr
                        labels = {descriptor(index).contents.Label for index in range(len(expected_labels[stem]))}
                        self.assertEqual(labels, expected_labels[stem])
                        self.assertFalse(descriptor(len(labels)))
                # The spectrum helper is a distinct executable, not a LADSPA
                # plugin, and remains in the compiled application library dir.
                spectrum = app / 'lib/oab_spectrum'
                self.assertTrue(spectrum.is_file())
                self.assertTrue(os.access(spectrum, os.X_OK))


class NativePreflightTests(unittest.TestCase):
    def test_missing_artifact_aborts_before_suspending_running_install(self):
        """A partial build must fail safely before touching the active graph."""
        import contextlib
        import oab

        with tempfile.TemporaryDirectory(prefix='oab-native-preflight-') as folder, contextlib.ExitStack() as stack:
            root = Path(folder)
            app, source, state = (root / name for name in ('app', 'source', 'state'))
            for path in (app, source, state):
                path.mkdir()
            installed = app / 'bridge.py'
            installed.write_text('previous valid application\n')
            (source / 'bridge.py').write_text('new application\n')
            settings = state / 'settings.json'
            native.b.save(settings, {'routing': 'native', 'enabled': True})
            baseline = state / 'native-baseline.json'
            native.b.save(baseline, {'files': {}})
            original = {path: path.read_bytes() for path in (settings, baseline, installed)}
            destinations = {stem: root / '.ladspa' / path.name for stem, path in native.PLUGINS.items()}
            for name, value in {'APP': app, 'STATE': state, 'SETTINGS': settings,
                                'BASELINE': state / 'legacy.json'}.items():
                stack.enter_context(mock.patch.object(native.b, name, value))
            for name, value in {'BASE': baseline, 'RULE': root / 'rule.conf', 'PLUGINS': destinations}.items():
                stack.enter_context(mock.patch.object(native, name, value))
            stack.enter_context(mock.patch.object(native.b, 'prerequisites'))
            stack.enter_context(mock.patch.object(oab, 'version', return_value=(9, 9, 9)))
            stack.enter_context(mock.patch.object(native.shutil, 'which', return_value='/usr/bin/stub'))
            stack.enter_context(mock.patch.object(native.b, 'sinks', return_value=[{
                'name': 'alsa_output.test', 'volume': {'L': {}, 'R': {}}, 'mute': False,
            }]))
            stack.enter_context(mock.patch.object(native, 'validate_mixers'))

            def incomplete_build(stage):
                # Simulate loss of a single real compiler output, not a graph
                # error, with the full native mapping still being checked.
                for stem in ('dynamics', 'volume', 'clean', 'music'):
                    native.b.atomic(stage / 'lib' / f'liboab_{stem}.so', b'completed earlier artifact')

            stack.enter_context(mock.patch.object(native.b, 'compile_plugins', side_effect=incomplete_build))
            run = stack.enter_context(mock.patch.object(native.b, 'run', side_effect=AssertionError('audio command ran')))
            suspend = stack.enter_context(mock.patch.object(native, 'suspend', side_effect=AssertionError('audio interrupted')))
            install = stack.enter_context(mock.patch.object(native, 'install_plugin', side_effect=AssertionError('plugin replaced')))
            with self.assertRaisesRegex(native.b.BridgeError, 'Build incompleto.*liboab_lsp_film.so'):
                native.install(source, preserve_enabled=True)
            run.assert_not_called()
            suspend.assert_not_called()
            install.assert_not_called()
            self.assertEqual({path: path.read_bytes() for path in original}, original)
            self.assertFalse(app.with_name('app.native-staging').exists())
            self.assertFalse((root / 'open-audio-bridge-upgrades').exists())
