"""Offline native DPDFNet adapter tests. No live audio device is contacted.

Clocked tests use the real worker and actual upstream weights; burst tests
simulate a callback producer exceeding the worker's deadline.
"""
from array import array
import ctypes as ct
import math
import os
from pathlib import Path
import platform
import subprocess
import tempfile
import time
import unittest
from unittest import mock

import bridge

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / 'vendor/dpdfnet'
RATE = 48000
HOP = 480


def rms(xs):
    return math.sqrt(sum(x*x for x in xs) / max(1, len(xs)))


@unittest.skipUnless(platform.machine() == 'x86_64', 'native model requires x86-64')
class DpdfnetAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='oab-dpdfnet-test-')
        build = Path(cls.tmp.name)
        archive = build / 'libdpdfnet.a'
        subprocess.run(['bash', str(VENDOR/'build.sh'), str(archive)],
                       check=True, capture_output=True)
        def adapter(name, budget):
            lib = build/name
            subprocess.run(['gcc', '-std=c11', '-O2', '-fPIC', '-shared',
                            '-Wall', '-Wextra', '-Werror', f'-DHOP_BUDGET_MS={budget}',
                            '-I'+str(VENDOR/'include'), '-I'+str(VENDOR/'kissfft'),
                            str(ROOT/'src/oab_dpdfnet.c'), str(archive), '-pthread',
                            '-lm', '-o', str(lib)], check=True, capture_output=True)
            return ct.CDLL(str(lib))
        cls.slow = adapter('slow.so', '0.')
        cls.slow.oab_dpdfnet_create.argtypes = [ct.c_ulong]
        cls.slow.oab_dpdfnet_create.restype = ct.c_void_p
        cls.lib = adapter('adapter.so', '1e9')
        cls.lib.dpdfnet_cpu_supported.restype = ct.c_int
        cls.lib.oab_dpdfnet_create.argtypes = [ct.c_ulong]
        cls.lib.oab_dpdfnet_create.restype = ct.c_void_p
        cls.lib.oab_dpdfnet_activate.argtypes = [ct.c_void_p]
        cls.lib.oab_dpdfnet_process.argtypes = [ct.c_void_p, ct.c_float, ct.c_float,
                                               ct.POINTER(ct.c_float), ct.POINTER(ct.c_float)]
        cls.lib.oab_dpdfnet_latency.argtypes = [ct.c_void_p]
        cls.lib.oab_dpdfnet_latency.restype = ct.c_ulong
        cls.lib.oab_dpdfnet_free.argtypes = [ct.c_void_p]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def new(self):
        ctx = self.lib.oab_dpdfnet_create(RATE)
        if not self.lib.dpdfnet_cpu_supported():
            self.assertFalse(ctx)
            self.skipTest('CPU lacks AVX2/FMA')
        self.assertTrue(ctx, 'supported CPU must initialize the verified model')
        self.addCleanup(self.lib.oab_dpdfnet_free, ctx)
        return ctx

    def render(self, ctx, left, right, paced=False, block=HOP):
        out_l, out_r = array('f'), array('f')
        l, r = ct.c_float(), ct.c_float()
        lp, rp = ct.byref(l), ct.byref(r)
        start = time.monotonic()
        for i, (a,b) in enumerate(zip(left,right), 1):
            self.lib.oab_dpdfnet_process(ctx, a, b, lp, rp)
            out_l.append(l.value)
            out_r.append(r.value)
            if paced and not i%block:
                time.sleep(max(0., start+i/RATE-time.monotonic()))
        return out_l, out_r

    def test_unsupported_rate_and_null_context_are_fail_open(self):
        self.assertFalse(self.lib.oab_dpdfnet_create(44100))
        self.assertEqual(self.lib.oab_dpdfnet_latency(None), 0)
        self.assertEqual(self.render(None, [.125], [-.25]),
                         (array('f',[.125]), array('f',[-.25])))

    def test_slow_computer_does_not_run_the_model(self):
        self.assertFalse(self.slow.oab_dpdfnet_create(RATE))

    def test_compatibility_block_limit_reduces_the_delay(self):
        with mock.patch.dict(os.environ, NOLAUDIO_MAX_BLOCK=str(bridge.MAX_BLOCK)):
            self.assertEqual(self.lib.oab_dpdfnet_latency(self.new()), 4320)

    def test_voice_does_not_flicker_with_the_largest_audio_block(self):
        # O PipeWire entrega até 2048 amostras de uma vez. Um quadro sem realce
        # derruba a voz em 9 dB por 10 ms: é a fala picotada.
        from test_film_scenarios import speech_source
        speech, kind = speech_source()
        if kind != 'Flite':
            self.skipTest('Flite provides actual speech for model test')
        voice = array('f', (x for sample in speech[:len(speech)*4//5] for x in (sample, sample)))
        ctx = self.new()
        delay = self.lib.oab_dpdfnet_latency(ctx)
        out, _ = self.render(ctx, voice, voice, paced=True, block=2048)
        dry = []
        for at in range(RATE, len(voice)-delay-HOP, HOP):
            frame = voice[at:at+HOP]
            if rms(frame) > .02:
                played = out[at+delay:at+delay+HOP]
                dry.append(max(abs(a-b) for a, b in zip(frame, played)) < 1e-6)
        self.assertGreater(len(dry), 50)
        self.assertEqual(sum(dry), 0, 'o realce sumiu no meio da fala')

    def test_dry_stereo_remains_aligned_under_bursts_and_reactivation(self):
        ctx = self.new()
        delay = self.lib.oab_dpdfnet_latency(ctx)
        self.assertEqual(delay, 5280)
        # Differential stereo has no center. Any output discontinuity or
        # drift is a defect, even if the model's worker misses a deadline.
        src = array('f',(.17*math.sin(i*.27)+.08*math.cos(i*.0107)
                         for i in range(100*HOP)))
        for n in range(3):
            self.lib.oab_dpdfnet_activate(ctx)
            l,r = self.render(ctx, src, (-v for v in src), paced=n==2)
            self.assertTrue(all(v==0. for v in l[:delay]))
            self.assertLess(max(abs((a-b)*.5-x) for a,b,x in
                                zip(l[delay:],r[delay:],src)), 2e-7)
            self.assertLess(max(abs((a+b)*.5) for a,b in zip(l,r)), .0001)

    def test_voice_estimate_preserves_side_channel_and_recovers_after_overload(self):
        from test_film_scenarios import speech_source, overlap_fixture
        speech, kind = speech_source()
        if kind != 'Flite':
            self.skipTest('Flite provides actual phoneme timing for model test')
        voice, bl, br = overlap_fixture(speech, seconds=4.)
        # Input source is 24 kHz. Linear interpolation is only for this fixture;
        # the production model processes native 48 kHz.
        def up2(x):
            out = array('f')
            for a,b in zip(x,x[1:]):
                out.extend((a, (a+b)*.5))
            out.extend((x[-1],x[-1]))
            return out
        voice,bl,br=map(up2,(voice,bl,br))
        l=array('f',(a+b for a,b in zip(voice,bl)))
        r=array('f',(a+b for a,b in zip(voice,br)))
        ctx=self.new()
        delay=self.lib.oab_dpdfnet_latency(ctx)
        # Flooding the producer first must not contaminate later frames or
        # cause insertion/deletion. The model should resume after a gap.
        self.render(ctx,[0.]*RATE*2,[0.]*RATE*2)
        outl,outr=self.render(ctx,l,r,paced=True)
        lo=RATE; hi=min(len(l),len(outl)-delay)
        dry=voice[lo:hi]
        def projection(output,target):
            k=sum(a*b for a,b in zip(output,target))/sum(b*b for b in target)
            return k
        mid_dry=[(a+b)*.5 for a,b in zip(l[lo:hi],r[lo:hi])]
        mid_out=[(a+b)*.5 for a,b in zip(outl[lo+delay:hi+delay],outr[lo+delay:hi+delay])]
        side_error=max(abs((a-b)-(x-y)) for a,b,x,y in zip(
            outl[lo+delay:hi+delay],outr[lo+delay:hi+delay],l[lo:hi],r[lo:hi]))
        self.assertLess(side_error, 2e-6)
        self.assertTrue(all(math.isfinite(v) for v in outl+outr))
        self.assertGreater(projection(mid_out,dry), projection(mid_dry,dry)+.25,
                           'the actual model estimate should recover after overload')


if __name__ == '__main__':
    unittest.main()
