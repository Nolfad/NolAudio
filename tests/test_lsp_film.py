"""Exercise the real upstream LSP modules through NolAudio's LADSPA adapter.

Set NOLAUDIO_LSP_LIBRARY to a distribution package's extracted .so to test
different ABI versions without installing any system packages.
"""
from array import array
import ctypes as ct
import math
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
import time
import unittest

from test_all import DPtr
from test_film_scenarios import (RATE, rms, speech_source, film_fixture, active_indexes,
                                 CleanRenderer, db_ratio)
from test_clean import delay_samples

ROOT = Path(__file__).resolve().parents[1]
LSP = Path(os.environ.get("NOLAUDIO_LSP_LIBRARY", "/usr/lib/ladspa/lsp-plugins-ladspa.so"))


@unittest.skipUnless(shutil.which('gcc') and LSP.is_file(), 'upstream LSP LADSPA and gcc required')
class LspFilmTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='nolaudio-lsp-film-')
        path = Path(cls.temp.name) / 'lsp_film.so'
        subprocess.run(['gcc', '-O2', '-std=c11', '-Wall', '-Wextra', '-Werror', '-shared', '-fPIC',
                        f'-DNOLAUDIO_LSP_LIBRARY="{LSP.resolve()}"', str(ROOT/'src/oab_lsp_film.c'),
                        '-lm', '-ldl', '-o', str(path)], check=True, capture_output=True, text=True)
        cls.library = ct.CDLL(str(path))
        cls.library.ladspa_descriptor.argtypes = [ct.c_ulong]
        cls.library.ladspa_descriptor.restype = DPtr
        cls.library.oab_lsp_film_probe.restype = ct.c_int
        cls.library.oab_lsp_film_probe.argtypes = []

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def render(self, left, right=None, *, rate=RATE, volume=.8, right_volume=None,
               dialogue=False, blocks=(256,), changes=None, drive=18., curve=1., ceiling=-1.2,
               paced=False, expected_engine=None):
        n = len(left)
        left = array('f', left)
        right = array('f', left if right is None else right)
        d = self.library.ladspa_descriptor(int(dialogue))
        self.assertTrue(d)
        self.assertEqual(d.contents.PortCount, 10)
        self.assertEqual(d.contents.Label, b'oab_lsp_film_dialogue_gain' if dialogue else b'oab_lsp_film_gain')
        self.assertEqual(d.contents.PortNames[9], b'latency')
        h = d.contents.instantiate(d, rate)
        self.assertTrue(h)
        if expected_engine is not None:
            self.assertEqual(self.library.oab_lsp_film_dialogue_engine(h), expected_engine)
        buffers = [left, right, array('f', [0.])*n, array('f', [0.])*n]
        cbuffs = [(ct.c_float*n).from_buffer(x) for x in buffers]
        controls = [ct.c_float(x) for x in (volume, right_volume if right_volume is not None else volume,
                                          curve, drive, ceiling, 0.)]
        for i, val in enumerate(controls, 4):
            d.contents.connect_port(h, i, ct.pointer(val))
        out_latency = controls[-1]
        changes = changes or {}
        try:
            if d.contents.activate:
                d.contents.activate(h)
            start = k = 0
            wall = time.monotonic()
            while start < n:
                if start in changes:
                    controls[0].value, controls[1].value = changes[start]
                count = min(blocks[k % len(blocks)], n-start)
                for i, buf in enumerate(cbuffs):
                    ptr = ct.cast(ct.byref(buf, start*ct.sizeof(ct.c_float)), ct.POINTER(ct.c_float))
                    d.contents.connect_port(h, i, ptr)
                d.contents.run(h, count)
                start += count
                k += 1
                if paced:
                    time.sleep(max(0.,wall+start/rate-time.monotonic()))
            return (buffers[2], buffers[3]), round(out_latency.value)
        finally:
            d.contents.cleanup(h)

    def test_probe_and_true_latency_for_both_descriptors(self):
        self.assertEqual(self.library.oab_lsp_film_probe(), 1)
        for rate in (24000, 44100, 48000, 96000):
            for dialogue in (False, True):
                with self.subTest(rate=rate, dialogue=dialogue):
                    marker = rate//10
                    x = [0.]*(rate//3)
                    x[marker] = .02
                    out, delay = self.render(x, rate=rate, volume=.4, dialogue=dialogue)
                    measured = max(range(len(x)), key=lambda i: abs(out[0][i])) - marker
                    self.assertLessEqual(abs(measured-delay), 1)
                    self.assertGreater(delay, .020*rate)
                    self.assertLess(delay, .060*rate)
                    self.assertTrue(all(math.isfinite(v) for ch in out for v in ch))

    def test_actual_lsp_first_syllables_and_effects_with_volume_law(self):
        from test_response_scenarios import make_transition_cases, segment_db
        for fallback in (False, True):
            source, kind = speech_source(force_fallback=fallback)
            at, speech, effects = make_transition_cases(source)
            for volume in (.4,.8,1.):
                for name, actual, reference in (speech,effects):
                    with self.subTest(source=kind, volume=volume, transition=name):
                        out, latency = self.render(*actual, volume=volume)
                        ref, other = self.render(*reference, volume=volume)
                        self.assertEqual(latency, other)
                        gains = segment_db(out, ref, at, latency)
                        if name.startswith('speech'):
                            self.assertGreaterEqual(gains[0], -3.)
                        else:
                            self.assertLessEqual(gains[0], 2.)
                        self.assertTrue(all(abs(g)<2. for g in gains[1:]))
                        self.assertLessEqual(max(abs(v) for ch in out for v in ch),10**(-1.2/20)+1e-6)

    def test_thirty_second_film_preserves_volume_and_tempers_effects(self):
        path = Path(self.temp.name)/'ordinary.so'
        subprocess.run(['gcc','-O2','-std=c11','-shared','-fPIC','-Wall','-Wextra','-Werror',
                        str(ROOT/'src/oab_clean.c'),'-lm','-o',str(path)], check=True,
                       capture_output=True,text=True)
        normal = CleanRenderer(path)
        left,right,sections,source_type = film_fixture()
        print('LSP full-film fixture',source_type)
        speech = {name:active_indexes(left,sections[name],min_time=.3,max_time=2.5)
                  for name in ('dialogue','after_action','ordinary_dialogue','new_scene','recurrent')}
        action = active_indexes(left,sections['action'],min_time=.5)
        music = active_indexes(left,sections['music'],min_time=1.)
        def measured(ch,ranges,delay):
            return math.sqrt(sum(sum(v*v for v in ch[a+delay:b+delay]) for a,b in ranges)/
                             sum(b-a for a,b in ranges))
        last=0.
        for volume in (.2,.4,.8,1.):
            with self.subTest(volume=volume):
                on, delay = self.render(left,right,volume=volume)
                off=normal.render(left,right,volume=volume,leveling=False)[0]
                d0=delay_samples(RATE)
                def change(ranges):
                    return db_ratio(measured(on[0],ranges,delay),measured(off,ranges,d0))
                changes = {name: change(windows) for name,windows in speech.items()}
                effects=change(action); ordinary_music=change(music)
                self.assertGreater(changes['dialogue'],2.)
                self.assertGreater(changes['after_action'],3.)
                self.assertGreater(changes['recurrent'],1.)
                self.assertGreater(changes['new_scene'],2.)
                self.assertGreater(changes['ordinary_dialogue'],-1.5)
                self.assertLess(effects,-.25)
                self.assertGreater(ordinary_music,-4.)
                self.assertGreater(db_ratio(rms(on[0]),rms(off)),-2.5)
                self.assertLessEqual(max(abs(v) for c in on for v in c),10**(-1.2/20)+1e-6)
                level=measured(on[0],speech['after_action'],delay)
                self.assertGreater(level,last);last=level
                silent_start,silent_end=sections['silence']
                self.assertLess(max(abs(v) for v in on[0][silent_start+delay+64:silent_end+delay-64]),1e-8)
                print(f'LSP film {volume:.0%} changes { {name:round(db,1) for name,db in changes.items()} }; action {effects:+.1f}, music {ordinary_music:+.1f} dB')

    def test_linked_gain_has_no_discontinuous_click_on_other_channel(self):
        rate=24000;n=3*rate
        x=[.025]*n;y=x.copy();y[rate]=.99
        out,latency=self.render(x,y,rate=rate,volume=1.)
        at=rate+latency
        jumps=[abs(a-b) for a,b in zip(out[0][at-1000:at+rate//2],out[0][at-999:at+rate//2+1])]
        self.assertLess(max(jumps),.004)
        self.assertGreater(out[0][at+rate//2],.92*out[0][at-1000])

    def test_user_volume_control_is_dezippered(self):
        rate=48000;n=rate*2
        x=[.025]*n
        out,lat=self.render(x,rate=rate,volume=.4,blocks=(480,),changes={rate:(.8,.8)})
        lo=rate-100;hi=rate+rate//3
        self.assertLess(max(abs(a-b) for a,b in zip(out[0][lo:hi],out[0][lo+1:hi+1])),.004)
        self.assertGreater(out[0][hi],out[0][lo]*2.)

    def test_linked_balance_finite_audio_and_zero_mute(self):
        n = RATE
        x = [.025*math.sin(2*math.pi*440*i/RATE) for i in range(n)]
        out, latency = self.render(x, volume=.8, right_volume=.4)
        self.assertAlmostEqual(rms(out[0][n//2:])/rms(out[1][n//2:]),8.,places=3)
        out, _ = self.render(x, volume=.8, blocks=(n//4,), changes={n//2:(0.,0.)})
        self.assertEqual(max(abs(v) for ch in out for v in ch[n//2:]),0.)
        out,_ = self.render([float('nan'),1e30,float('inf'),-.03]*1000,volume=.8)
        self.assertTrue(all(math.isfinite(v) for ch in out for v in ch))
        self.assertLessEqual(max(abs(v) for ch in out for v in ch),10**(-1.2/20)+1e-6)

    def test_stereo_linked_oversampled_limiter_prevents_true_peak_overload(self):
        rate=48000
        x=[.94*math.sin(2*math.pi*12000*i/rate+math.pi/4) for i in range(rate)]
        l,r=self.render(x,rate=rate,volume=1.5)[0]
        # Recover the phase-offset intersample amplitude from the sine.
        span=l[rate//2:]
        a=sum(x*math.cos(2*math.pi*12000*i/rate) for i,x in enumerate(span))
        b=sum(x*math.sin(2*math.pi*12000*i/rate) for i,x in enumerate(span))
        self.assertLess(2*math.hypot(a,b)/len(span),10**(-1.2/20)+1e-3)
        self.assertEqual(l,r)

    def test_deep_voice_is_not_distorted(self):
        # Um ciclo de voz grave dura 8 a 13 ms. O ganho não pode acompanhar o ciclo, só a fala.
        for pitch in (75, 90, 110, 140):
            with self.subTest(pitch=pitch):
                pulse = [0.]*RATE
                for start in range(0, RATE, RATE//pitch):
                    for i in range(min(RATE//400, RATE-start)):
                        pulse[start+i] = math.sin(math.pi*i*400/RATE)
                voice, state = [], [0.]*4
                for x in pulse:
                    for k, hz in enumerate((600, 1040)):
                        r = math.exp(-math.pi*65/RATE)
                        x += 2*r*math.cos(2*math.pi*hz/RATE)*state[2*k]-r*r*state[2*k+1]
                        state[2*k+1], state[2*k] = state[2*k], x
                    voice.append(x)
                mean = sum(voice)/len(voice)
                scale = .05/rms([x-mean for x in voice])
                voice = [(x-mean)*scale for x in voice]
                out, lag = self.render(voice)
                clean, played = voice[RATE//2:RATE*3//4], out[0][RATE//2+lag:RATE*3//4+lag]
                gain = sum(a*b for a, b in zip(clean, played))/sum(a*a for a in clean)
                residue = rms([b-gain*a for a, b in zip(clean, played)])/rms(played)
                self.assertLess(residue, .02, 'o ganho oscila dentro do ciclo da voz')

    @unittest.skipUnless(platform.machine()=='x86_64', 'upstream neural runtime requires x86-64')
    def test_actual_neural_and_lsp_chain_with_clocked_callbacks(self):
        # Compile the complete distribution chain against the exact vendor
        # sources. Sufficient pacing models PipeWire callbacks rather than
        # dropping neural estimates by racing an asynchronous worker.
        from test_film_scenarios import overlap_fixture
        archive=Path(self.temp.name)/'libdpdfnet.a'
        vendor=ROOT/'vendor/dpdfnet'
        subprocess.run(['bash',str(vendor/'build.sh'),str(archive)], check=True, capture_output=True)
        path=Path(self.temp.name)/'neural_film.so'
        subprocess.run(['gcc','-O2','-std=c11','-Wall','-Wextra','-Werror','-shared','-fPIC',
                        f'-DNOLAUDIO_LSP_LIBRARY="{LSP.resolve()}"','-DOAB_HAVE_DPDFNET','-DHOP_BUDGET_MS=1e9',
                        '-I'+str(vendor/'include'),'-I'+str(vendor/'kissfft'),
                        str(ROOT/'src/oab_lsp_film.c'),str(ROOT/'src/oab_dpdfnet.c'),
                        str(archive),'-pthread','-lm','-ldl','-o',str(path)], check=True,
                       capture_output=True,text=True)
        self.library=ct.CDLL(str(path))
        self.library.ladspa_descriptor.argtypes=[ct.c_ulong]
        self.library.ladspa_descriptor.restype=DPtr
        self.library.oab_lsp_film_dialogue_engine.argtypes=[ct.c_void_p]
        self.library.oab_lsp_film_dialogue_engine.restype=ct.c_int
        self.assertEqual(self.library.oab_lsp_film_probe(),1)
        # A nonnative model rate must retain the spectral fallback, even
        # on a machine whose CPU supports the embedded neural model.
        x=[0.]*44100;x[4410]=.02
        _,lat=self.render(x,rate=44100,dialogue=True,expected_engine=0)
        self.assertLess(lat,44100*.060)
        cpu=Path('/proc/cpuinfo').read_text().split()
        if not {'avx2','fma'}.issubset(cpu):
            return
        rate=48000;x=[0.]*rate;x[rate//4]=.02
        pure_latency=None
        for dialogue in (False,True):
            out,lat=self.render(x,rate=rate,dialogue=dialogue,expected_engine=int(dialogue))
            measured=max(range(len(x)),key=lambda i:abs(out[0][i]))-rate//4
            self.assertLessEqual(abs(measured-lat),1)
            if pure_latency is None:
                pure_latency=lat
            else:
                self.assertEqual(lat-pure_latency,5280)
        source,kind=speech_source()
        if kind!='Flite':
            return
        voice,bl,br=overlap_fixture(source,seconds=4.)
        # Fixture only: native callback runs directly at 48 kHz.
        def up2(x):
            result=array('f')
            for a,b in zip(x,x[1:]):
                result.extend((a,(a+b)*.5))
            result.extend((x[-1],x[-1]))
            return result
        voice,bl,br=map(up2,(voice,bl,br))
        left=[a+b for a,b in zip(voice,bl)]
        right=[a+b for a,b in zip(voice,br)]
        scores=[]
        for dialogue in (False,True):
            out,lat=self.render(left,right,rate=rate,dialogue=dialogue,
                                expected_engine=int(dialogue),blocks=(1024,),paced=dialogue)
            lo=rate;hi=len(left)-lat
            clean=voice[lo:hi]
            mid=[(a+b)*.5 for a,b in zip(out[0][lo+lat:hi+lat],out[1][lo+lat:hi+lat])]
            side=[(a-b)*.5 for a,b in zip(out[0][lo+lat:hi+lat],out[1][lo+lat:hi+lat])]
            projection=sum(a*b for a,b in zip(mid,clean))/sum(b*b for b in clean)
            scores.append(projection*rms(clean)/rms(side))
            self.assertLessEqual(max(abs(v) for ch in out for v in ch),10**(-1.2/20)+1.e-6)
        contrast=db_ratio(scores[1],scores[0])
        print(f'Integrated upstream neural dialogue contrast improvement: {contrast:+.2f} dB')
        self.assertGreater(contrast,2.)
