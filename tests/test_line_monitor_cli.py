"""Exercise the actual GUI-facing CLI with populated external audio metadata."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class LineMonitorCliTests(unittest.TestCase):
    def test_real_status_entrypoint_returns_input_and_nonempty_output_selector(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            binary = home / 'bin'
            binary.mkdir()
            cards = [{'name': 'alsa_card.realtek', 'properties': {'alsa.card': '2', 'device.description': 'Realtek'},
                      'profiles': {'output:analog-stereo+input:analog-stereo': {}}, 'active_profile': 'output:analog-stereo+input:analog-stereo'}]
            sinks = [{'name': 'alsa_output.usb', 'index': 7, 'description': '(null)',
                      'properties': {'node.nick': 'Fone USB'}},
                     {'name': 'alsa_output.realtek', 'index': 8, 'description': 'Caixa', 'properties': {}}]
            script = ('#!' + sys.executable + '\nimport json,sys\n'
                      + 'from pathlib import Path\n'
                      + f'cards={cards!r}\nsinks={sinks!r}\n'
                      + "if Path(sys.argv[0]).name=='pactl':\n"
                      + " if sys.argv[1:]==['--format=json','list','cards']:print(json.dumps(cards))\n"
                      + " elif sys.argv[1:]==['--format=json','list','sinks']:print(json.dumps(sinks))\n"
                      + " else:raise SystemExit(2)\n"
                      + "elif sys.argv[1:]==['-c','2','sget','Line']:print(\"Front Left: Playback 16 [52%] [-10.50dB] [on]\\nFront Right: Playback 16 [52%] [-10.50dB] [on]\")\n"
                      + "elif sys.argv[1:]==['-c','2','sget','Loopback Mixing']:print(\"Item0: 'Disabled'\")\n"
                      + "else:raise SystemExit(2)\n")
            for name in ('pactl', 'amixer'):
                executable = binary / name
                executable.write_text(script)
                executable.chmod(0o755)
            env = dict(os.environ, HOME=str(home), PATH=str(binary) + os.pathsep + os.environ.get('PATH', ''))
            result = subprocess.run([sys.executable, str(ROOT / 'bridge.py'), 'line-monitor-status'],
                                    capture_output=True, text=True, timeout=8, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data['devices'][0]['id'], 'alsa_card.realtek')
            self.assertEqual(data['devices'][0]['volume'], 52)
            self.assertEqual(data['outputs'], [{'name': 'alsa_output.usb', 'description': 'Fone USB'},
                                               {'name': 'alsa_output.realtek', 'description': 'Caixa'}])


if __name__ == '__main__':
    unittest.main()
