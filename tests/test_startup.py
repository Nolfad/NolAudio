import tempfile,unittest,json,contextlib
from pathlib import Path
from unittest import mock
import native

class StartupTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
  self.stack=contextlib.ExitStack();self.addCleanup(self.stack.close)
  for obj,name,value in [(native.b,'SETTINGS',self.root/'settings.json'),(native.b,'AUTOSTART',self.root/'autostart.desktop'),(native,'BASE',self.root/'baseline.json')]:self.stack.enter_context(mock.patch.object(obj,name,value))
  native.BASE.write_text('{}');self.enabled=True;self.running=True;self.calls=[]
  self.stack.enter_context(mock.patch.object(native.b,'run',side_effect=self.run_command))
  self.save(autostart=True,enabled=True)
 def save(self,**config):native.b.save(native.b.SETTINGS,dict(routing='native',sound={'drive_db':12},**config))
 def run_command(self,args,**kwargs):
  self.calls.append(args)
  if args[2]=='enable':self.enabled=True
  if args[2]=='disable':self.enabled=False
  if '--now' in args or args[2] in ['start','stop','restart']:raise AssertionError('Startup preference must not interrupt audio')
  return mock.Mock(returncode=0 if self.running else 3,stdout='')
 def test_preference_controls_tray_and_service_without_stopping_audio(self):
  native.set_startup(False)
  self.assertFalse(self.enabled);self.assertTrue(self.running)
  self.assertIn('Hidden=true',native.b.AUTOSTART.read_text())
  self.assertFalse(native.settings()['autostart']);self.assertEqual(native.settings()['sound']['drive_db'],12)
  native.set_startup(True)
  self.assertTrue(self.enabled);self.assertNotIn('Hidden=true',native.b.AUTOSTART.read_text())
 def test_disabled_effect_does_not_start_at_login_even_when_tray_does(self):
  self.save(autostart=True,enabled=False);native.sync_startup()
  self.assertFalse(self.enabled);self.assertNotIn('Hidden=true',native.b.AUTOSTART.read_text())
 def test_upgrade_does_not_start_dormant_app_or_reset_preference(self):
  self.save(autostart=False,enabled=False)
  before={'enabled':True,'autostart':False}
  with mock.patch.object(native,'enable',side_effect=AssertionError('Dormant update must not start DSP')):
   native.finish_install(before,running=False,preserve_enabled=True)
  self.assertTrue(native.settings()['enabled']);self.assertFalse(native.settings()['autostart']);self.assertFalse(self.enabled)
 def test_upgrade_resumes_running_app_even_with_startup_off(self):
  self.save(autostart=False,enabled=False)
  with mock.patch.object(native,'enable') as enable:native.finish_install({'enabled':True,'autostart':False},running=True,preserve_enabled=True)
  enable.assert_called_once();self.assertFalse(native.settings()['autostart'])
 def test_manual_launch_resumes_only_previously_enabled_processing(self):
  self.save(autostart=False,enabled=True);self.running=False
  with mock.patch.object(native.b,'start_service') as start:
   native.resume();start.assert_called_once();start.reset_mock()
   self.save(autostart=False,enabled=False);native.resume();start.assert_not_called()
 def test_resume_starts_a_service_that_is_stopped_or_waiting_to_retry(self):
  calls=[]
  def run(args,**kwargs):calls.append(args[2]);return mock.Mock(returncode=0 if active else 3)
  for active,waiting,expected in ((True,False,['is-active']),(False,False,['is-active','restart']),(True,True,['is-active','restart'])):
   calls.clear()
   if waiting:(self.root/'retry.json').write_text('{}')
   with mock.patch.object(native.b,'run',side_effect=run),mock.patch.object(native.b,'STATE',self.root):native.b.start_service()
   self.assertEqual(calls,expected)
 def test_failures_are_retried_forever_with_growing_pauses_up_to_two_minutes(self):
  pauses=[];recovered=[]
  def process():
   if len(pauses)<18:raise native.b.BridgeError('som indisponível')
   return 'ligado'
  with mock.patch.object(native.b,'STATE',self.root),mock.patch.object(native.b.signal,'signal'),mock.patch.object(native.support_log,'audio',return_value=''),mock.patch.object(native.b.time,'sleep',side_effect=pauses.append):
   self.assertEqual(native.b.keep_trying(process,lambda:recovered.append(1)),'ligado')
  self.assertEqual(pauses,[2]*10+[4,8,16,32,64]+[120]*3)
  self.assertEqual(len(recovered),18);self.assertFalse((self.root/'retry.json').exists())
 def test_choice_survives_disconnection_but_a_placeholder_is_never_chosen(self):
  calls=[]
  with mock.patch.object(native.b,'run',side_effect=lambda args,**kw:calls.append(args)),mock.patch.object(native.b,'sink_by_name',return_value=None):
   native.b.choose_sink('@DEFAULT_SINK@');self.assertEqual(calls,[])
   native.b.choose_sink('alsa_output.hdmi')
  self.assertEqual(calls[0][:3],['pw-metadata','0','default.configured.audio.sink']);self.assertIn('alsa_output.hdmi',calls[0][3])
 def test_audio_failure_still_reports_saved_startup_preference(self):
  self.save(autostart=False,enabled=True)
  with mock.patch.object(native.b,'sinks',side_effect=native.b.BridgeError('offline')):
   self.assertIs(native.status().get('autostart'),False)
 def test_failed_preference_write_restores_previous_settings(self):
  previous=native.settings();native.b.AUTOSTART.write_text('old desktop')
  with mock.patch.object(native,'sync_startup',side_effect=[RuntimeError('failed'),None]):
   with self.assertRaises(RuntimeError):native.set_startup(False)
  self.assertEqual(native.settings(),previous);self.assertEqual(native.b.AUTOSTART.read_text(),'old desktop')
