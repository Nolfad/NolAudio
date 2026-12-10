"""The Pulse subscription invalidator must never hide a failed connection."""
import unittest
from unittest import mock

from pulse_events import PulseEvents


class PulseEventsTests(unittest.TestCase):
    def setUp(self):
        self.child = mock.Mock()
        self.child.stdout.fileno.return_value = 17
        self.child.poll.return_value = None
        self.spawn = mock.patch('pulse_events.subprocess.Popen', return_value=self.child).start()
        self.addCleanup(mock.patch.stopall)
        self.set_blocking = mock.patch('pulse_events.os.set_blocking').start()
        self.read = mock.patch('pulse_events.os.read').start()
        self.events = PulseEvents()
        self.addCleanup(self.events.close)

    def test_idle_connection_returns_empty_events_and_partial_lines_are_preserved(self):
        self.assertIsNone(self.events.poll(0.0))
        self.set_blocking.assert_called_once_with(17, False)
        self.read.side_effect = [b"Event 'change' on si", BlockingIOError()]
        self.assertEqual(self.events.poll(.2), set())
        self.read.side_effect = [b"nk #8\nEvent 'new' on sink-input #9\n"
                                 b"Event 'change' on server #0\n", BlockingIOError()]
        self.assertEqual(self.events.poll(.4),
                         {('change','sink'), ('new','sink-input'), ('change','server')})
        self.read.side_effect = BlockingIOError()
        self.assertEqual(self.events.poll(.6), set())
        self.assertEqual(self.spawn.call_count, 1)

    def test_eof_discards_cache_and_retries_child_with_backoff(self):
        self.assertIsNone(self.events.poll(0.0))
        self.read.side_effect = [b'']
        self.assertIsNone(self.events.poll(.2))
        self.child.stdout.close.assert_called_once()
        self.assertIsNone(self.events.poll(.4))
        self.assertEqual(self.spawn.call_count, 1)
        self.assertIsNone(self.events.poll(1.3))
        self.assertEqual(self.spawn.call_count, 2)

    def test_spawn_failure_falls_back_until_reconnect(self):
        self.spawn.side_effect = [OSError('server unavailable'), self.child]
        self.assertIsNone(self.events.poll(0.0))
        self.assertIsNone(self.events.poll(.8))
        self.assertEqual(self.spawn.call_count, 1)
        self.assertIsNone(self.events.poll(1.1))
        self.read.side_effect = BlockingIOError()
        self.assertEqual(self.events.poll(1.3), set())

    def test_malformed_stream_forces_fresh_snapshot(self):
        self.assertIsNone(self.events.poll(0.0))
        self.read.side_effect = [b'Unexpected pactl output\n', BlockingIOError()]
        self.assertIsNone(self.events.poll(.2))
        self.read.side_effect = BlockingIOError()
        self.assertEqual(self.events.poll(.4), set())

    def test_unterminated_stream_cannot_accumulate_unbounded_memory(self):
        self.assertIsNone(self.events.poll(0.0))
        for i in range(3):
            self.read.side_effect = [b'x' * 4096] * 6 + [BlockingIOError()]
            if i < 2:
                self.assertEqual(self.events.poll(.2 + i*.2), set())
            else:
                self.assertIsNone(self.events.poll(.2 + i*.2))
                self.assertEqual(self.events.buffer,b'')

    def test_close_reaps_child(self):
        self.assertIsNone(self.events.poll(0.0))
        self.events.close()
        self.child.terminate.assert_called_once()
        self.child.wait.assert_called_once()
        self.child.stdout.close.assert_called_once()
