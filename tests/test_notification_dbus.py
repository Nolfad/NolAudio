"""Regression: unrelated desktop notification clicks must not open OAB.

The child processes use a fresh D-Bus session, never the user's notification
server. The fake daemon uses exactly the standard Notify/action/close wire
signatures, making this a transport-level test as well as an ID-filter test.
"""
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import time
import unittest

from PyQt5 import QtCore, QtDBus

TEST_FILE = Path(__file__).resolve()
ROOT = TEST_FILE.parents[1]
SERVICE = 'org.freedesktop.Notifications'
PATH = '/org/freedesktop/Notifications'
INTERFACE = SERVICE
FIRST_ID = 701


class NotificationDaemon(QtCore.QObject):
    """Minimal notification server exported over the isolated session bus."""

    QtCore.Q_CLASSINFO('D-Bus Interface', INTERFACE)
    ActionInvoked = QtCore.pyqtSignal('uint', str)
    NotificationClosed = QtCore.pyqtSignal('uint', 'uint')

    def __init__(self, first_id):
        super().__init__()
        self.next_id = first_id
        self.last_title = ''
        self.last_actions = []

    @QtCore.pyqtSlot(result='QStringList')
    def GetCapabilities(self):
        return ['actions', 'body']

    @QtCore.pyqtSlot(str, 'uint', str, str, str, 'QStringList', 'QVariantMap', int, result='uint')
    def Notify(self, app_name, replaces_id, icon, title, body, actions, hints, timeout):
        self.last_title = title
        self.last_actions = actions
        notification_id = self.next_id
        self.next_id += 1
        return notification_id

    @QtCore.pyqtSlot(result=str)
    def LastTitle(self):
        return self.last_title

    @QtCore.pyqtSlot(result='QStringList')
    def LastActions(self):
        return self.last_actions

    @QtCore.pyqtSlot('uint', str)
    def EmitAction(self, notification_id, action):
        self.ActionInvoked.emit(notification_id, action)

    @QtCore.pyqtSlot('uint', 'uint')
    def EmitClosed(self, notification_id, reason):
        self.NotificationClosed.emit(notification_id, reason)


def run_daemon(first_id):
    app = QtCore.QCoreApplication([])
    bus = QtDBus.QDBusConnection.sessionBus()
    daemon = NotificationDaemon(first_id)
    flags = QtDBus.QDBusConnection.ExportAllSlots | QtDBus.QDBusConnection.ExportAllSignals
    if not bus.registerObject(PATH, INTERFACE, daemon, flags):
        raise RuntimeError(bus.lastError().message())
    if not bus.registerService(SERVICE):
        raise RuntimeError(bus.lastError().message())
    print('READY', flush=True)
    return app.exec_()


def launch_daemon(first_id):
    process = subprocess.Popen([sys.executable, str(TEST_FILE), '--daemon', str(first_id)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    ready, _, _ = select.select([process.stdout], [], [], 5)
    if not ready or process.stdout.readline().strip() != 'READY':
        process.terminate()
        output, errors = process.communicate(timeout=5)
        raise AssertionError(f'Mock notification server did not start: {output}\n{errors}')
    return process


def stop_daemon(process):
    if process.poll() is None:
        process.terminate()
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate(timeout=5)


def drain(app, seconds=.2):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.005)


def uint(value):
    return QtDBus.QDBusArgument(value, QtCore.QMetaType.UInt)


def daemon_call(bus, method, *args):
    interface = QtDBus.QDBusInterface(SERVICE, PATH, INTERFACE, bus)
    interface.setTimeout(2000)
    reply = interface.call(method, *args)
    if reply.type() == QtDBus.QDBusMessage.ErrorMessage:
        raise AssertionError(f'{method}: {reply.errorName()}: {reply.errorMessage()}')
    return reply.arguments()


def run_client():
    # Import only once inside the private D-Bus session (not in the test runner).
    sys.path.insert(0, str(ROOT))
    import gui

    app = QtCore.QCoreApplication([])
    bus = QtDBus.QDBusConnection.sessionBus()
    process = launch_daemon(FIRST_ID)
    try:
        notifications = gui.UpdateNotifications()
        opened = []
        notifications.opened.connect(lambda: opened.append(True))

        def click(notification_id, action='default'):
            daemon_call(bus, 'EmitAction', uint(notification_id), action)
            drain(app)

        def close(notification_id):
            daemon_call(bus, 'EmitClosed', uint(notification_id), uint(2))
            drain(app)

        # Even the default action of an unrelated application (before OAB has
        # ever notified) must not raise our window. This reproduces the report.
        click(FIRST_ID)
        assert opened == [], 'An unrelated notification opened OAB before it had sent a notification'

        assert notifications.show('OAB test notice', 'An update is available')
        assert daemon_call(bus, 'LastTitle') == ['OAB test notice']
        actions = daemon_call(bus, 'LastActions')[0]
        assert 'default' in actions, 'Notify did not offer a clickable notification action'

        click(FIRST_ID + 100)
        assert opened == [], 'The default action of another notification opened OAB'
        click(FIRST_ID, 'not-an-update-action')
        assert opened == [], 'An arbitrary action key opened OAB'

        # Even a correctly shaped signal from an unrelated sender must not
        # impersonate the notification server.
        other_bus = QtDBus.QDBusConnection.connectToBus(QtDBus.QDBusConnection.SessionBus, 'unrelated-sender')
        try:
            signal = QtDBus.QDBusMessage.createSignal(PATH, INTERFACE, 'ActionInvoked')
            signal.setArguments([uint(FIRST_ID), 'default'])
            assert other_bus.send(signal)
            drain(app)
            assert opened == [], 'A different D-Bus sender opened OAB'
        finally:
            QtDBus.QDBusConnection.disconnectFromBus('unrelated-sender')

        click(FIRST_ID)
        assert opened == [True], 'Clicking the actual OAB notification failed to open Updates'
        close(FIRST_ID)

        assert notifications.show('OAB closed notice', 'An update is available')
        close(FIRST_ID + 1)
        click(FIRST_ID + 1)
        assert opened == [True], 'A previously closed notification still opened OAB'

        assert notifications.show('OAB open-updates action', 'An update is available')
        click(FIRST_ID + 2, 'open-updates')
        assert opened == [True, True], 'The explicit update action failed'
        close(FIRST_ID + 2)

        assert notifications.show('OAB old owner', 'An update is available')
        stale_id = FIRST_ID + 3
        old_owner = notifications.owner
        stop_daemon(process)
        drain(app)
        # ID namespaces belong to a daemon. A replacement daemon can reuse an
        # ID immediately, and its unrelated notification must not open OAB.
        process = launch_daemon(stale_id)
        drain(app)
        click(stale_id)
        assert opened == [True, True], 'The notification daemon restarted and reused an old ID'
        assert notifications.show('OAB new owner', 'An update is available')
        # Synchronous Notify can discover the replacement before the event
        # loop dispatches a queued owner-change event from the old daemon.
        notifications.owner_changed(SERVICE, old_owner, '')
        click(stale_id)
        assert opened == [True, True, True], 'Notifications stopped working after a daemon restart'
    finally:
        stop_daemon(process)
    print('D-Bus notification isolation, activation, closure, and daemon restart verified.')
    return 0


class NotificationDBusTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('dbus-run-session'), 'dbus-run-session is not available')
    def test_real_signals_are_scoped_to_our_notifications(self):
        env = dict(os.environ, QT_QPA_PLATFORM='offscreen', PYTHONDONTWRITEBYTECODE='1')
        command = ['dbus-run-session', '--', sys.executable, str(TEST_FILE), '--client']
        result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True,
                                timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('daemon restart verified', result.stdout)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--daemon']:
        raise SystemExit(run_daemon(int(sys.argv[2])))
    if sys.argv[1:2] == ['--client']:
        raise SystemExit(run_client())
    unittest.main()
