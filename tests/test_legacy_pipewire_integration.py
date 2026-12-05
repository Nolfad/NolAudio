"""Opt-in integration test for real, old PipeWire binaries without host audio.

Point OAB_LEGACY_PIPEWIRE_ROOT at a directory containing extracted distribution
packages (usr/bin/pipewire and usr/lib/x86_64-linux-gnu). Test processes use
private socket/config/state directories and an isolated WirePlumber policy
with hardware discovery disabled; they never use the desktop audio service. No packages are installed or downloaded.
Extract the distribution's original pulseaudio-utils and libpulse0 packages into
the same root to also test localized JSON output from old pactl.
"""
import json
import math
import os
from pathlib import Path
import shutil
import shlex
import struct
import subprocess
import tempfile
import time
import unittest
from unittest import mock
import wave

import bridge


ROOT_ENV = os.environ.get('OAB_LEGACY_PIPEWIRE_ROOT')


@unittest.skipUnless(ROOT_ENV, 'set OAB_LEGACY_PIPEWIRE_ROOT to test actual legacy PipeWire')
class LegacyPipeWireIntegration(unittest.TestCase):
    def setUp(self):
        self.root = Path(ROOT_ENV).resolve()
        self.bin = self.root / 'usr/bin'
        self.libs = self.root / 'usr/lib/x86_64-linux-gnu'
        self.assertTrue((self.bin / 'pipewire').is_file())
        self.assertTrue((self.libs / 'pipewire-0.3/libpipewire-module-filter-chain.so').is_file())
        temp = tempfile.TemporaryDirectory(prefix='oab-legacy-pipewire-')
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.rt = self.work / 'runtime'
        self.rt.mkdir(mode=0o700)
        self.conf = self.work / 'config'
        self.conf.mkdir()
        self.env = dict(os.environ)
        self.env.update({
            'HOME': str(self.work),
            'XDG_CONFIG_HOME': str(self.work / 'xdg-config'),
            'XDG_STATE_HOME': str(self.work / 'xdg-state'),
            'XDG_RUNTIME_DIR': str(self.rt),
            'PIPEWIRE_RUNTIME_DIR': str(self.rt),
            'PIPEWIRE_REMOTE': 'oab-private-test',
            'PIPEWIRE_CONFIG_DIR': str(self.conf),
            'PIPEWIRE_CONFIG_PREFIX': '',
            'LD_LIBRARY_PATH': str(self.libs),
            'SPA_PLUGIN_DIR': str(self.libs / 'spa-0.2'),
            'PIPEWIRE_MODULE_DIR': str(self.libs / 'pipewire-0.3'),
            'LADSPA_PATH': str(self.work / 'lib'),
            'PULSE_SERVER': 'unix:' + str(self.rt / 'unused-pulse'),
            'DBUS_SESSION_BUS_ADDRESS': 'unix:path=' + str(self.rt / 'unused-dbus'),
            'DBUS_SYSTEM_BUS_ADDRESS': 'unix:path=' + str(self.rt / 'unused-dbus'),
        })
        # No host configuration, session manager or device factories.
        shared = {
            'context.properties': {'support.dbus': False, 'log.level': 2},
            'context.spa-libs': {'audio.convert.*': 'audioconvert/libspa-audioconvert',
                                 'support.*': 'support/libspa-support'},
        }
        client = dict(shared, **{'context.modules': self.modules('protocol-native', 'client-node', 'adapter', 'metadata', 'session-manager')})
        for filename in ('client.conf', 'client-rt.conf'):
            self.write_conf(filename, client)
        server = dict(shared, **{
            'context.properties': dict(shared['context.properties'], **{'core.daemon': True, 'core.name': 'oab-private-test'}),
            'context.modules': self.modules('protocol-native', 'metadata', 'access', 'spa-node-factory', 'client-node', 'adapter', 'link-factory'),
            'context.objects': [{'factory': 'spa-node-factory', 'args': {'factory.name': 'support.node.driver', 'node.name': 'Dummy-Driver', 'node.group': 'pipewire.dummy', 'priority.driver': 20000}}],
        })
        self.write_conf('server.conf', server)
        self.start('pipewire', '-c', 'server.conf')
        self.wait(lambda: (self.rt / 'oab-private-test').exists(), 'private server socket did not appear')
        # Build the same DSP as the installer without touching installed files.
        source = Path(bridge.__file__).resolve().parent
        for stem in ('clean', 'music'):
            (self.work / 'lib').mkdir(exist_ok=True)
            subprocess.run(['gcc', '-O2', '-fPIC', '-shared', '-Wall', '-Wextra', '-Werror', '-std=c11', str(source / f'src/oab_{stem}.c'), '-lm', '-o', str(self.work / f'lib/liboab_{stem}.so')], check=True, capture_output=True)
        bridge.compile_film_plugin(source,self.work/'lib')

    @staticmethod
    def modules(*names):
        return [{'name': 'libpipewire-module-' + name} for name in names]

    def write_conf(self, filename, value):
        (self.conf / filename).write_text(json.dumps(value))

    def start(self, tool, *args):
        logfile = (self.work / f'{tool}-{time.monotonic_ns()}.log').open('w+b')
        self.addCleanup(logfile.close)
        child = subprocess.Popen([str(self.bin / tool), *args], env=self.env, stdout=logfile, stderr=logfile)
        self.addCleanup(self.stop, child)
        return child, logfile

    @staticmethod
    def stop(pair):
        child = pair[0] if isinstance(pair, tuple) else pair
        if child.poll() is None:
            child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)

    def command(self, tool, *args):
        result = subprocess.run([str(self.bin / tool), *args], env=self.env, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, f'{tool}: {result.stderr}\n{result.stdout}')
        return result.stdout

    def wait(self, predicate, message, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(.05)
        self.fail(message)

    def nodes(self):
        return {item.get('info', {}).get('props', {}).get('node.name'): item['id']
                for item in json.loads(self.command('pw-dump')) if item.get('type') == 'PipeWire:Interface:Node'}

    def setup_ports(self, node, direction):
        self.command('pw-cli', 'set-param', str(node), 'PortConfig',
                     f'{{ direction={direction} mode=dsp monitor=false control=false format={{ mediaType=audio mediaSubtype=raw format=F32P rate=48000 channels=2 position=[FL FR] }} }}')

    def capture_pcm(self, capture, playback, fraction, mute, sequence, source_pcm, seconds):
        capture_id = self.nodes()[capture]
        value = fraction ** 3
        self.command('pw-cli', 'set-param', str(capture_id), 'Props',
                     f'{{ channelVolumes=[{value:.9f} {value:.9f}] mute={str(mute).lower()} }}')
        # The module owns the stream's soft volumes; no duplicate attenuation.
        time.sleep(.1)
        wav = self.work / f'tone{sequence}.wav'
        with wave.open(str(wav), 'wb') as stream:
            stream.setnchannels(2)
            stream.setsampwidth(2)
            stream.setframerate(48000)
            stream.writeframes(source_pcm)
        rec = self.work / f'record{sequence}.wav'
        player = f'oab-test-player-{sequence}'
        recorder = f'oab-test-recorder-{sequence}'
        playback_process = self.start('pw-cat', '--remote', 'oab-private-test', '--playback', '--target', '0', '-P', '{ node.name = ' + player + ' }', str(wav))
        record_process = self.start('pw-cat', '--remote', 'oab-private-test', '--record', '--target', '0', '-P', '{ node.name = ' + recorder + ' }', str(rec))
        try:
            nodes = self.wait(lambda: (names if {player, recorder} <= names.keys() else None) if (names := self.nodes()) else None, 'test audio streams did not appear')
            self.setup_ports(nodes[player], 'Output')
            self.setup_ports(nodes[recorder], 'Input')
            self.wait(lambda: f'{recorder}:input_FR' in self.command('pw-link', '-i'), 'test stream ports did not appear')
            # Record behind the DSP, not the sink monitor (which may be pre-DSP).
            for channel in ('FL', 'FR'):
                self.command('pw-link', f'{playback}:capture_{channel}', f'{recorder}:input_{channel}')
            for channel in ('FL', 'FR'):
                self.command('pw-link', f'{player}:output_{channel}', f'{capture}:playback_{channel}')
            playback_process[0].wait(timeout=seconds + 5)
            self.assertEqual(playback_process[0].returncode, 0)
            time.sleep(.2)
        finally:
            self.stop(record_process)
            self.stop(playback_process)
        with wave.open(str(rec), 'rb') as stream:
            frames = stream.readframes(stream.getnframes())
            self.assertGreater(stream.getnframes(), 24000, 'did not record real audio frames')
        return frames

    def measure(self, capture, playback, fraction, mute, sequence):
        source_pcm = b''.join(struct.pack('<hh', amplitude, amplitude)
                              for i in range(48000)
                              for amplitude in [int(300 * math.sin(2 * math.pi * 1000 * i / 48000))])
        frames = self.capture_pcm(capture, playback, fraction, mute, sequence, source_pcm, 1)
        return max((abs(v[0]) for v in struct.iter_unpack('<h', frames)), default=0)

    def test_legacy_filter_chain_real_audio(self):
        import legacy

        version = self.command('pipewire', '--version')
        self.assertIn('Linked with libpipewire 1.', version)
        config = legacy.graph_config(self.work / 'lib', 'alsa_output.oab-test-physical', 'boost', {
            'drive_db': 6, 'eq_enabled': True, 'preset': 'rock', 'music_mode': 'warm', 'width': 10, 'leveling': True,
        })
        module = next(item for item in config['context.modules'] if item['name'] == 'libpipewire-module-filter-chain')
        graph = module['args']['filter.graph']
        leveler = next((node for node in graph['nodes'] if node['name'] == 'volume'), None)
        self.assertIsNotNone(leveler, 'leveling + peak protection stage missing from legacy graph')
        self.assertEqual(leveler['label'], 'oab_lsp_film_dialogue_gain')
        self.assertFalse(any(node['name'] in ('leveler','dialogue') for node in graph['nodes']), 'separate level/detection stages must not return')
        self.assertTrue(any(node['name'] == 'music' for node in graph['nodes']), 'leveler replaced music profile')
        self.assertTrue(any(node['label'] == 'bq_peaking' for node in graph['nodes']), 'leveler replaced equalizer')
        capture = module['args']['capture.props']['node.name']
        playback = module['args']['playback.props']['node.name']
        # Expose graph output as a source in this isolated test only. No real
        # speaker or target is needed to verify its post-DSP PCM and volume law.
        module['args']['playback.props'].update({'media.class': 'Audio/Source', 'node.autoconnect': False})
        module['args']['playback.props'].pop('target.object', None)
        module['args']['playback.props'].pop('node.passive', None)
        self.write_conf('filter.conf', config)
        self.start('pipewire', '-c', 'filter.conf')
        nodes = self.wait(lambda: (names if {capture, playback} <= names.keys() else None) if (names := self.nodes()) else None, 'legacy filter graph did not start')
        self.setup_ports(nodes[capture], 'Input')
        self.setup_ports(nodes[playback], 'Output')
        quiet = self.measure(capture, playback, .4, False, 1)
        loud = self.measure(capture, playback, .8, False, 2)
        muted = self.measure(capture, playback, .8, True, 3)
        self.assertGreater(quiet, 300, 'quiet-level gain did not reach the actual PCM at 40%')
        self.assertGreater(loud, 1600, 'leveler did not amplify the low-level input')
        self.assertGreater(loud / quiet, 3.5, 'volume law did not change the actual PCM')
        self.assertLess(loud / quiet, 6.0, 'unexpected extra attenuation or gain')
        self.assertLessEqual(muted, 1, 'mute did not silence processed audio')
        print(f'Legacy PipeWire PCM peak: 40%={quiet}, 80%={loud}, muted={muted}')

    def test_legacy_leveling_recovers_dialogue_between_real_pcm_impacts(self):
        """Pass a movie-like sequence through the actual old PipeWire graph.

        Quiet syllabic speech is present in both channels; bass impacts enter
        only in the right channel once a second. This exposes shared-gain
        pumping: 1.1.1 loses ~27 dB of left-channel dialogue on each impact
        and does not restore its level even 3 seconds after the last one.
        """
        import legacy

        config = legacy.graph_config(self.work / 'lib', 'alsa_output.oab-test-physical', 'boost', {
            'drive_db': 18, 'eq_enabled': False, 'leveling': True, 'dialogue_focus': True,
        })
        module = config['context.modules'][-1]['args']
        capture = module['capture.props']['node.name']
        playback = module['playback.props']['node.name']
        module['playback.props'].update({'media.class': 'Audio/Source', 'node.autoconnect': False})
        module['playback.props'].pop('target.object', None)
        module['playback.props'].pop('node.passive', None)
        self.write_conf('filter.conf', config)
        self.start('pipewire', '-c', 'filter.conf')
        nodes = self.wait(lambda: (names if {capture, playback} <= names.keys() else None)
                          if (names := self.nodes()) else None, 'legacy filter graph did not start')
        self.setup_ports(nodes[capture], 'Input')
        self.setup_ports(nodes[playback], 'Output')

        def scene(t):
            if t < 1 or t > 11:
                return (0, 0)
            base = .026 * (.6 + .4 * math.sin(2 * math.pi * 2.7 * t) ** 2)
            voice = base * (.5 * math.sin(2 * math.pi * 180 * t) +
                            .3 * math.sin(2 * math.pi * 730 * t) +
                            .2 * math.sin(2 * math.pi * 1850 * t))
            right = voice
            if 4 < t < 8:
                phase = (t - 4) % 1
                envelope = math.exp(-phase / .08) * min(1, phase / .004)
                right += .86 * envelope * (.6 * math.sin(2 * math.pi * 58 * t) +
                                             .4 * math.sin(2 * math.pi * 1231 * t))
            return voice, right

        source = b''.join(struct.pack('<hh', *(int(max(-1, min(1, x)) * 32767)
                                             for x in scene(i / 48000)))
                          for i in range(12 * 48000))
        pcm = self.capture_pcm(capture, playback, .8, False, 'movie-scene', source, 12)
        left = [l for l, _ in struct.iter_unpack('<hh', pcm)]
        start = next((i for i, x in enumerate(left) if abs(x) > 10), None)
        self.assertIsNotNone(start, 'did not capture the dialogue')
        self.assertGreaterEqual(len(left) - start, 10 * 48000, 'truncated movie scene')

        def window_db(index):
            window = left[start + index * 24000:start + (index + 1) * 24000]
            mean_square = sum((x / 32768) ** 2 for x in window) / len(window)
            return 10 * math.log10(max(1e-20, mean_square))

        levels = [window_db(i) for i in range(20)]
        typical = sum(levels[1:6]) / 5
        # Audible, repeatable, and promptly recovered dialogue. In 1.1.1
        # the left channel drops ~27 dB and remains 9–14 dB quieter after.
        self.assertGreater(typical, -20, 'dialogue collapsed at the listening volume')
        self.assertGreater(min(levels[6:14]), typical - 18, 'excessive shared-gain pumping during effects')
        self.assertGreater(min(levels[15:20]), typical - 3, 'dialogue still suppressed after the final effect')
        self.assertLess(max(levels[15:20]), typical + 3, 'recovery overshot the dialogue level')
        peak = max(abs(x) for x, in struct.iter_unpack('<h', pcm)) / 32768
        self.assertLessEqual(peak, .65, 'unexpected gain beyond the 80% peak budget')
        print('Legacy movie PCM left dialogue windows (dBFS):', [round(x, 1) for x in levels])

    def start_old_policy(self):
        """Run the extracted WP 0.4 policy, without any hardware discovery."""
        if not (self.bin / 'wireplumber').is_file() or not shutil.which('dbus-daemon'):
            self.skipTest('extract WirePlumber 0.4 and provide dbus-daemon for the policy test')
        wp_config = self.work / 'wpconf'
        shutil.copytree(self.root / 'usr/share/wireplumber', wp_config)
        config_file = wp_config / 'wireplumber.conf'
        config_file.write_text(config_file.read_text().replace('{ name = bluetooth.lua, type = config/lua }', ''))
        enable = wp_config / 'main.lua.d' / '90-enable-all.lua'
        text = enable.read_text()
        for statement in ('alsa_monitor.enable()', 'v4l2_monitor.enable()', 'libcamera_monitor.enable()'):
            self.assertIn(statement, text, 'unknown WirePlumber configuration; refusing to start')
            text = text.replace(statement, '-- hardware monitor disabled for isolated test')
        enable.write_text(text)
        self.assertNotIn('{ name = bluetooth.lua,', config_file.read_text(), 'Bluetooth monitor still enabled')
        dbus_path = self.rt / 'private-dbus'
        dbus = subprocess.Popen(['dbus-daemon', '--session', '--nofork', '--nopidfile', '--address=unix:path=' + str(dbus_path)],
                                env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop, dbus)
        self.wait(dbus_path.exists, 'private D-Bus server did not start')
        self.env.update({'DBUS_SESSION_BUS_ADDRESS': 'unix:path=' + str(dbus_path),
                         'WIREPLUMBER_CONFIG_DIR': str(wp_config),
                         'WIREPLUMBER_DATA_DIR': str(wp_config),
                         'WIREPLUMBER_MODULE_DIR': str(self.libs / 'wireplumber-0.4')})
        # WP 0.4 passes an absolute config name to PipeWire. Its old loader
        # incorrectly prefixes absolute names when these overrides exist.
        config_dir = self.env.pop('PIPEWIRE_CONFIG_DIR')
        config_prefix = self.env.pop('PIPEWIRE_CONFIG_PREFIX')
        try:
            policy = self.start('wireplumber', '-c', str(config_file))
        finally:
            self.env['PIPEWIRE_CONFIG_DIR'] = config_dir
            self.env['PIPEWIRE_CONFIG_PREFIX'] = config_prefix
        self.wait(lambda: any(item.get('type') == 'PipeWire:Interface:Client'
                              and 'WirePlumber' in str(item.get('info', {}).get('props', {}).get('application.name', ''))
                              for item in json.loads(self.command('pw-dump'))), 'isolated WirePlumber policy did not start')
        self.assertIsNone(policy[0].poll())
        self.assertEqual(self.nodes().keys(), {'Dummy-Driver'}, 'unexpected hardware nodes in isolated graph')

    def start_private_pulse(self, physical='alsa_output.oab-test-physical'):
        """Expose a synthetic physical stereo sink on a private old Pulse server."""
        self.start_old_policy()
        self.command('pw-cli', 'create-node', 'adapter', '{ factory.name=support.null-audio-sink node.name=' + physical + ' node.description="Fake speakers" media.class=Audio/Sink audio.position=[FL FR] object.linger=true }')
        self.wait(lambda: physical in self.nodes(), 'fake sink did not appear')
        self.wait(lambda: any(item.get('type') == 'PipeWire:Interface:Metadata'
                              and item.get('props', {}).get('metadata.name') == 'default'
                              for item in json.loads(self.command('pw-dump'))), 'old WirePlumber did not expose default metadata')
        pulse_socket = self.rt / 'pulse-native'
        self.env['PULSE_SERVER'] = 'unix:' + str(pulse_socket)
        pulse_conf = {'context.properties': {'support.dbus': False, 'log.level': 2},
                      'context.spa-libs': {'audio.convert.*': 'audioconvert/libspa-audioconvert', 'support.*': 'support/libspa-support'},
                      'context.modules': self.modules('protocol-native', 'client-node', 'adapter', 'metadata') +
                          [{'name': 'libpipewire-module-protocol-pulse', 'args': {'server.address': ['unix:' + str(pulse_socket)]}}]}
        self.write_conf('pulse.conf', pulse_conf)
        self.start('pipewire-pulse', '-c', 'pulse.conf')
        self.wait(pulse_socket.exists, 'private Pulse server did not start')
        return pulse_socket

    def old_pactl_env(self):
        """Select the extracted old pactl for actual b.run calls, with a private socket."""
        if not (self.bin / 'pactl').is_file():
            self.skipTest('extract pulseaudio-utils and libpulse0 from the legacy distribution')
        env = dict(self.env)
        wrappers = self.work / 'client-bin'
        wrappers.mkdir(exist_ok=True)
        libs = str(self.libs / 'pulseaudio') + ':' + str(self.libs)
        # Select old client libraries only inside pactl. Other tools keep their
        # normal environment; installed binaries and host state are untouched.
        executable = wrappers / 'pactl'
        executable.write_text('#!/bin/sh\nexport LD_LIBRARY_PATH=' + shlex.quote(libs) + '\nexec ' +
                              shlex.quote(str(self.bin / 'pactl')) + ' "$@"\n')
        executable.chmod(0o700)
        env['PATH'] = str(wrappers) + os.pathsep + env.get('PATH', os.defpath)
        env['LC_ALL'] = 'C'
        return env

    def test_legacy_pactl_json_in_portuguese_locale(self):
        import legacy

        physical = 'alsa_output.oab-test-physical'
        if not (self.bin / 'pactl').is_file():
            self.skipTest('extract pulseaudio-utils and libpulse0 from the legacy distribution')
        locale_result = subprocess.run(['locale', '-a'], capture_output=True, text=True, check=True)
        if 'pt_BR.utf8' not in locale_result.stdout.splitlines() and 'pt_BR.UTF-8' not in locale_result.stdout.splitlines():
            self.skipTest('Portuguese locale pt_BR.UTF-8 must be installed')
        socket = self.start_private_pulse(physical)
        env = self.old_pactl_env()
        env['LC_ALL'] = 'pt_BR.UTF-8'
        client = str(self.work / 'client-bin' / 'pactl')
        version = subprocess.check_output([client, '--version'], env=dict(env, LC_ALL='C'), text=True)
        # The regression applies specifically to pre-16 pactl. Since newer
        # clients already fixed LC_NUMERIC, they cannot reproduce this failure.
        if 'pactl 15.' not in version:
            self.skipTest('old pactl 15.x is needed for the localized JSON regression')
        raw = subprocess.check_output([client, '--server', 'unix:' + str(socket), '-f', 'json', 'list', 'sinks'], env=env, text=True)
        with self.assertRaises(json.JSONDecodeError):
            json.loads(raw)
        self.assertIn('"balance":0,00', raw)
        # Exercise the real production calls with the same old client and locale;
        # merely parsing a fixture cannot prove the process locale is corrected.
        with mock.patch.dict(os.environ, env, clear=True):
            sinks = bridge.sinks()
            self.assertIn(physical, [s['name'] for s in sinks])
            self.assertEqual(os.environ['LC_ALL'], 'pt_BR.UTF-8', 'command must not change the application locale')
        self.write_conf('filter.conf', legacy.graph_config(self.work / 'lib', physical, 'boost', {}))
        self.start('pipewire', '-c', 'filter.conf')
        with mock.patch.dict(os.environ, env, clear=True):
            stream = self.wait(lambda: legacy.playback_stream(physical), 'could not read old pactl stream in Portuguese locale')
            self.assertEqual(stream['properties']['target.object'], physical)
        print('Old pactl 15.x malformed Portuguese JSON reproduced; real bridge sink/stream queries succeed without changing the UI locale.')

    def test_legacy_wireplumber_target_and_pulse_idle(self):
        import legacy

        if not (self.bin / 'pactl').is_file() and not shutil.which('pactl'):
            self.skipTest('pactl is needed for the actual Pulse protocol test')
        physical = 'alsa_output.oab-test-physical'
        pulse_socket = self.start_private_pulse(physical)
        self.write_conf('filter.conf', legacy.graph_config(self.work / 'lib', physical, 'boost', {}))
        self.start('pipewire', '-c', 'filter.conf')
        self.wait(lambda: 'oab_playback:output_FR' in self.command('pw-link', '-l'), 'old WirePlumber did not autolink filter to physical sink')

        if (self.bin / 'pactl').is_file():
            pulse_env = self.old_pactl_env()
        else:
            # Host client and its libraries must match; do not inherit the
            # old PipeWire test's library path into this host executable.
            pulse_env = dict(self.env, LC_ALL='C')
            pulse_env.pop('LD_LIBRARY_PATH', None)

        def pulse(*args):
            # Explicit private server argument in addition to the environment.
            output = subprocess.run(['pactl', '--server', 'unix:' + str(pulse_socket), *args], env=pulse_env,
                                    text=True, capture_output=True, timeout=6)
            self.assertEqual(output.returncode, 0, output.stderr)
            return output.stdout

        def sinks():
            return {s['name']: s for s in json.loads(pulse('-f', 'json', 'list', 'sinks'))}

        def own_stream():
            return next((s for s in json.loads(pulse('-f', 'json', 'list', 'sink-inputs'))
                         if s.get('properties', {}).get('node.name') == 'oab_playback'), None)

        self.wait(lambda: bridge.SINK in sinks(), 'virtual sink not exposed in Pulse protocol')
        stream = self.wait(lambda: (item if item and item['sink'] == sinks()[physical]['index'] else None) if (item := own_stream()) else None,
                           'OAB playback not linked to the actual selected sink')
        self.assertEqual(stream['properties']['target.object'], physical)
        self.assertEqual(stream['properties']['media.class'], 'Stream/Output/Audio')
        self.assertTrue(stream['corked'], 'internal output is expected to be idle without input')
        pulse('set-default-sink', bridge.SINK)
        self.assertEqual(pulse('get-default-sink').strip(), bridge.SINK)
        time.sleep(.2)
        self.assertEqual(own_stream()['sink'], sinks()[physical]['index'], 'changing default produced a filter feedback loop')
        pulse('set-sink-volume', bridge.SINK, '40%')
        self.assertAlmostEqual(sinks()[bridge.SINK]['volume']['front-left']['value'] / 65536, .4, places=3)
        pulse('set-sink-mute', bridge.SINK, '1')
        self.assertTrue(sinks()[bridge.SINK]['mute'])
        pulse('set-sink-mute', bridge.SINK, '0')
        wav = self.work / 'active-test.wav'
        with wave.open(str(wav), 'wb') as tone:
            tone.setnchannels(2)
            tone.setsampwidth(2)
            tone.setframerate(48000)
            tone.writeframes(b''.join(struct.pack('<hh', amplitude, amplitude)
                                      for i in range(3 * 48000)
                                      for amplitude in [int(300 * math.sin(2 * math.pi * 1000 * i / 48000))]))
        player = self.start('pw-cat', '--remote', 'oab-private-test', '--playback', '--target',
                            bridge.SINK, '-P', '{ node.name = oab-active-player }', str(wav))
        self.wait(lambda: (stream if stream and not stream['corked'] else None) if
                  (stream := own_stream()) else None, 'active sound did not uncork the filter output')
        self.assertEqual(own_stream()['sink'], sinks()[physical]['index'])
        player[0].wait(timeout=8)
        self.assertEqual(player[0].returncode, 0)
        self.wait(lambda: (stream if stream and stream['corked'] else None) if
                  (stream := own_stream()) else None, 'idle filter output stayed uncorked', timeout=10)
        print('Legacy WirePlumber auto-link, real Pulse volume/mute/default sink, and active/idle cork state verified.')
