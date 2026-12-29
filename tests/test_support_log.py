"""O log salvo ajuda na investigação sem expor a pessoa nem atrapalhar o áudio."""
import getpass
from pathlib import Path
import platform
import tempfile
import unittest
from unittest import mock

import bridge as b
import support_log


class SupportLogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        for target, name, value in ((b, 'STATE', self.state), (support_log, '_last', None)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_events_are_kept_without_repetition_or_unlimited_growth(self):
        support_log.event('processando: hdmi')
        support_log.event('processando: hdmi')
        log = self.state / 'events.log'
        self.assertEqual(log.read_text().count('hdmi'), 1)
        log.write_text('x' * (support_log.LIMIT + 1))
        support_log.event('novo')
        self.assertLess(log.stat().st_size, support_log.LIMIT)
        self.assertTrue(log.read_text().endswith('novo\n'))

    def test_report_works_without_audio_and_hides_personal_data(self):
        support_log.event(f'{Path.home()}/som {getpass.getuser()} {platform.node()} bluez_output.AA_BB_CC_DD_EE_FF.1')
        with mock.patch.object(b, 'run', side_effect=b.BridgeError('sem áudio')):
            support_log.save(self.state / 'log.txt')
        text = (self.state / 'log.txt').read_text()
        self.assertIn('sem áudio', text)
        self.assertIn('~/som [usuário] [computador] bluez_output.[bluetooth].1', text)


if __name__ == '__main__':
    unittest.main()
