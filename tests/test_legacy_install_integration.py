"""Opt-in clean installation with the Pop!_OS 22.04 audio stack and locale.

The audio server, client, WirePlumber and NolAudio service are real binaries.
A private, minimal systemctl adapter manages only the child process in a test
HOME (no actual user service manager or host audio is ever contacted).
"""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
import unittest

import bridge
import test_legacy_pipewire_integration as fixture


# Only process lifecycle is simulated. The adapter starts the installed unit's
# exact command and runs its real ExecStopPost. Timers do not contact GitHub.
SYSTEMCTL = r'''
import os, pathlib, shlex, signal, subprocess, sys, time
home = pathlib.Path.home()
assert os.environ['OAB_ISOLATED_HOME'] == str(home)
assert sys.argv[1] == '--user'
command, *args = sys.argv[2:]
unit = 'open-audio-bridge'
pidfile = home / 'isolated-daemon.pid'
unitfile = home / '.config/systemd/user/open-audio-bridge.service'
def commands(key):
    return shlex.split(next(line.split('=', 1)[1] for line in unitfile.read_text().splitlines() if line.startswith(key+'=')))
def alive():
    try:
        pid = int(pidfile.read_text())
        stat = pathlib.Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        if stat[0] == 'Z': return None
        cmd = pathlib.Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        expected = str(home / '.local/share/open-audio-bridge/app/legacy.py').encode()
        return pid if expected in cmd and b'daemon' in cmd else None
    except (FileNotFoundError, ProcessLookupError, ValueError): return None
if command == 'is-active':
    sys.exit(0 if args == ['pipewire'] or args == [unit] and alive() else 3)
if command == 'start' and args == [unit]:
    if not alive():
        with (home / 'installed-daemon.log').open('ab') as log:
            process = subprocess.Popen(commands('ExecStart'), stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        pidfile.write_text(str(process.pid))
elif command == 'stop' and args == [unit]:
    pid = alive()
    if pid:
        os.kill(pid, signal.SIGTERM)
        for _ in range(200):
            if not alive(): break
            time.sleep(.05)
        if alive():
            os.killpg(pid, signal.SIGKILL)
            sys.exit(1)
    pidfile.unlink(missing_ok=True)
    if unitfile.exists(): subprocess.run(commands('ExecStopPost'), check=True)
elif command not in ('daemon-reload', 'enable', 'disable', 'reset-failed'):
    raise RuntimeError('Unexpected isolated systemctl request: '+repr(sys.argv))
'''


@unittest.skipUnless(fixture.ROOT_ENV, 'set OAB_LEGACY_PIPEWIRE_ROOT to test full legacy installation')
class LegacyInstallIntegration(unittest.TestCase):
    # Reuse the proven private PipeWire server/policy without inheriting its tests.
    setUp = fixture.LegacyPipeWireIntegration.setUp
    modules = staticmethod(fixture.LegacyPipeWireIntegration.modules)
    write_conf = fixture.LegacyPipeWireIntegration.write_conf
    start = fixture.LegacyPipeWireIntegration.start
    stop = staticmethod(fixture.LegacyPipeWireIntegration.stop)
    command = fixture.LegacyPipeWireIntegration.command
    wait = fixture.LegacyPipeWireIntegration.wait
    nodes = fixture.LegacyPipeWireIntegration.nodes
    start_old_policy = fixture.LegacyPipeWireIntegration.start_old_policy

    def test_clean_install_in_portuguese_with_original_jammy_pactl(self):
        old_pactl = self.bin / 'pactl'
        if not old_pactl.is_file():
            self.skipTest('extract Jammy pulseaudio-utils and libpulse0 alongside the old PipeWire packages')
        locales = subprocess.check_output(['locale', '-a'], text=True).splitlines()
        portuguese = next((item for item in locales if item.lower().replace('-', '') == 'pt_br.utf8'), None)
        if not portuguese:
            self.skipTest('the pt_BR.UTF-8 locale is required for reproduction')
        self.start_old_policy()
        physical = 'alsa_output.oab-test-physical'
        # An isolated stereo ALSA-shaped sink, no real hardware.
        self.command('pw-cli', 'create-node', 'adapter', '{ factory.name=support.null-audio-sink node.name=' + physical + ' node.description="Alto-falantes de teste" media.class=Audio/Sink audio.position=[FL FR] object.linger=true }')
        self.wait(lambda: physical in self.nodes(), 'fake sink did not appear')
        self.wait(lambda: any(item.get('type') == 'PipeWire:Interface:Metadata' and item.get('props', {}).get('metadata.name') == 'default' for item in json.loads(self.command('pw-dump'))), 'policy default metadata unavailable')
        sock = self.rt / 'pulse-native'
        self.env['PULSE_SERVER'] = 'unix:' + str(sock)
        self.write_conf('pulse.conf', {'context.properties': {'support.dbus': False, 'log.level': 2}, 'context.spa-libs': {'audio.convert.*': 'audioconvert/libspa-audioconvert', 'support.*': 'support/libspa-support'}, 'context.modules': self.modules('protocol-native', 'client-node', 'adapter', 'metadata') + [{'name': 'libpipewire-module-protocol-pulse', 'args': {'server.address': ['unix:' + str(sock)]}}]})
        self.start('pipewire-pulse', '-c', 'pulse.conf')
        self.wait(sock.exists, 'private Pulse server did not start')
        # Default to the actual old clients and a comma-decimal locale for all
        # production installer/daemon calls. PipeWire 1.0's absolute config
        # path loader requires no PIPEWIRE_CONFIG_DIR override (see WP fixture).
        wrappers = self.work / 'bin'
        wrappers.mkdir()
        (wrappers / 'pipewire').write_text('#!/bin/sh\ncase "$2" in /*) unset PIPEWIRE_CONFIG_DIR PIPEWIRE_CONFIG_PREFIX;; esac\nexec '+shlex.quote(str(self.bin/'pipewire'))+' "$@"\n')
        (wrappers / 'systemctl').write_text('#!'+sys.executable+'\n'+SYSTEMCTL)
        (wrappers / 'wireplumber').symlink_to(self.bin / 'wireplumber')
        (wrappers / 'pactl').write_text('#!/bin/sh\nexport LD_LIBRARY_PATH='+shlex.quote(str(self.libs / 'pulseaudio'))+':"$LD_LIBRARY_PATH"\nexec '+shlex.quote(str(old_pactl))+' "$@"\n')
        for path in (wrappers / 'pipewire', wrappers / 'systemctl', wrappers / 'pactl'):
            path.chmod(0o755)
        self.env.update({'PATH': str(wrappers) + ':' + self.env['PATH'], 'LC_ALL': portuguese, 'LANG': portuguese, 'OAB_ISOLATED_HOME': str(self.work)})
        self.env['LD_LIBRARY_PATH'] = str(self.libs) + ':' + str(self.libs / 'pulseaudio')
        def run(*args, check=True, env=None):
            result = subprocess.run(args, env=env or self.env, text=True, capture_output=True, timeout=40)
            if check:
                log = self.work / 'installed-daemon.log'
                self.assertEqual(result.returncode, 0, f'{args}: {result.stdout}\n{result.stderr}\nDaemon log: {log.read_text()[-3000:] if log.exists() else "not started"}')
            return result
        self.addCleanup(run, str(wrappers/'systemctl'), '--user', 'stop', 'open-audio-bridge', check=False)
        version = run('pactl', '--version').stdout
        self.assertIn('15.99', version)
        c_env = dict(self.env, LC_ALL='C.UTF-8')
        def pulse(*args):
            return run('pactl', *args, env=c_env).stdout
        def sinks():
            return {s['name']: s for s in json.loads(pulse('-f', 'json', 'list', 'sinks'))}
        self.wait(lambda: physical in sinks(), 'Pulse did not expose the physical sink')
        pulse('set-default-sink', physical)
        pulse('set-sink-volume', physical, '37%', '31%')
        pulse('set-sink-mute', physical, '0')
        original = sinks()[physical]
        raw_pt = run('pactl', '-f', 'json', 'list', 'sinks').stdout
        with self.assertRaises(json.JSONDecodeError):
            json.loads(raw_pt)
        source = Path(os.environ.get('OAB_LIFECYCLE_SOURCE', str(bridge.ROOT))).resolve()
        candidate = [sys.executable, str(source/'bridge.py')]
        self.assertEqual(json.loads(run(*candidate, 'diagnose').stdout)['routing'], 'legacy')
        run(*candidate, 'install')
        installed = self.work / '.local/share/open-audio-bridge/app'
        cli = [sys.executable, str(installed/'bridge.py')]
        status = json.loads(run(*cli, 'status').stdout)
        self.assertTrue(status['installed'] and status['active'], status)
        self.assertEqual(status['routing'], 'legacy')
        self.assertEqual(status['default'], bridge.SINK)
        self.assertEqual(sinks()[physical]['volume'], original['volume'])
        self.assertEqual(sinks()[physical]['mute'], original['mute'])
        # Old pactl treats a fractional percentage such as 42.00000% as dB.
        # Check real raw volumes (not clamped display values), including startup.
        self.assertLessEqual(max(v['value'] for v in sinks()[bridge.SINK]['volume'].values()), round(.4*65536))
        run(*cli, 'volume', '42')
        status = json.loads(run(*cli, 'status').stdout)
        self.assertAlmostEqual(status['volume'], 42., places=1)
        levels = [v['value'] for v in sinks()[bridge.SINK]['volume'].values()]
        self.assertLessEqual(abs(max(levels)-round(.42*65536)), 1)
        self.assertAlmostEqual(min(levels)/max(levels), 31/37, places=3)
        run(*cli, 'set-sound', json.dumps({'preset': 'movie', 'eq_enabled': True, 'leveling': True}))
        status = json.loads(run(*cli, 'status').stdout)
        self.assertTrue(status['active'] and status['sound']['leveling'], status)
        self.assertAlmostEqual(status['volume'], 42., places=1)
        run(*cli, 'volume', '0')
        self.assertEqual(max(v['value'] for v in sinks()[bridge.SINK]['volume'].values()), 0)
        run(*cli, 'volume', '42')
        self.assertAlmostEqual(json.loads(run(*cli, 'status').stdout)['volume'], 42., places=1)
        run(*cli, 'disable')
        self.assertEqual(pulse('get-default-sink').strip(), physical)
        self.assertNotIn(bridge.SINK, sinks())
        run(*cli, 'enable')
        self.assertTrue(json.loads(run(*cli, 'status').stdout)['active'])
        run(*cli, 'uninstall')
        self.assertFalse(installed.exists())
        self.assertEqual(pulse('get-default-sink').strip(), physical)
        self.assertNotIn(bridge.SINK, sinks())
        self.assertEqual(sinks()[physical]['volume'], original['volume'])
        self.assertEqual(sinks()[physical]['mute'], original['mute'])
        print('Pop!_OS 22.04: real old pactl + pt_BR, clean install, level control, Film leveler, disable/enable and uninstall verified.')
