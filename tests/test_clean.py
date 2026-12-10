"""Exercise the actual adaptive gain LADSPA, including high-volume fidelity."""
import ctypes as ct
import math
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from test_all import DPtr

ROOT = Path(__file__).resolve().parents[1]
CEILING = -1.5
PEAK = 10 ** (CEILING / 20)


def delay_samples(rate, leveling=False, dialogue=False):
    # 4 ms original/12 ms leveling ramp, 2 ms extra safety and FIR delay.
    return math.ceil((.012 if leveling or dialogue else .004) * rate) + math.ceil(.002 * rate) + 31 + 2 + ((1 << (max(128,math.ceil(.018*rate))-1).bit_length()) if dialogue else 0)


def amplitude(samples, frequency, rate, offset=0):
    a = b = 0.
    for i, x in enumerate(samples):
        angle = 2 * math.pi * frequency * (i + offset) / rate
        a += x * math.cos(angle)
        b += x * math.sin(angle)
    return 2 * math.hypot(a, b) / len(samples)


@unittest.skipUnless(shutil.which('gcc'), 'gcc requerido para testes DSP')
class CleanGainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        binary = Path(cls.tmp.name) / 'clean.so'
        subprocess.run(['gcc', '-O2', '-std=c11', '-shared', '-fPIC', '-Wall', '-Wextra', '-Werror',
                        str(ROOT / 'src/oab_clean.c'), '-lm', '-o', str(binary)],
                       check=True, capture_output=True, text=True)
        cls.lib = ct.CDLL(str(binary))
        cls.lib.ladspa_descriptor.argtypes = [ct.c_ulong]
        cls.lib.ladspa_descriptor.restype = DPtr

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def render(self, left, right=None, *, rate=48000, volumes=(1,1), curve=1, drive=18,
               ceiling=CEILING, blocks=None, changes=None, leveling=False, dialogue=False):
        if right is None:
            right = left
        n = len(left)
        self.assertEqual(n, len(right))
        d = self.lib.ladspa_descriptor(2 if dialogue else int(leveling))
        self.assertTrue(d, 'requested clean/leveling descriptor missing')
        self.assertEqual(d.contents.Label, b'oab_leveling_dialogue_gain' if dialogue else b'oab_leveling_gain' if leveling else b'oab_clean_gain')
        self.assertEqual(d.contents.PortCount, 9)
        self.assertEqual([d.contents.PortNames[i] for i in range(9)], [
            b'Input L', b'Input R', b'Output L', b'Output R', b'Volume L', b'Volume R',
            b'Curve', b'Drive (dB)', b'Ceiling (dB)'])
        h = d.contents.instantiate(d, rate)
        self.assertTrue(h)
        bufs = [(ct.c_float * n)(*left), (ct.c_float * n)(*right),
                (ct.c_float * n)(), (ct.c_float * n)()]
        controls = [ct.c_float(v) for v in (*volumes, curve, drive, ceiling)]
        for i, ctrl in enumerate(controls, 4):
            d.contents.connect_port(h, i, ct.pointer(ctrl))
        d.contents.activate(h)
        try:
            start = 0
            k = 0
            block_sizes = blocks or [n]
            while start < n:
                if changes and start in changes:
                    for port, value in changes[start].items():
                        controls[port].value = value
                count = min(block_sizes[k % len(block_sizes)], n-start)
                for i, buf in enumerate(bufs):
                    ptr = ct.cast(ct.byref(buf, start * ct.sizeof(ct.c_float)), ct.POINTER(ct.c_float))
                    d.contents.connect_port(h, i, ptr)
                d.contents.run(h, count)
                start += count
                k += 1
            return list(bufs[2]), list(bufs[3])
        finally:
            d.contents.cleanup(h)

    def test_quiet_signals_keep_exact_cubic_curve_and_maximum_drive(self):
        x = [.005] * 12000
        for value, equivalent in ((0,0),(.1,.2),(.4,.6),(.8,1.),(1.,1.2),(1.5,1.7)):
            with self.subTest(value=value):
                l,r = self.render(x, volumes=(value,value))
                expected = x[-1] * 10**(18/20) * equivalent**3
                self.assertAlmostEqual(l[-1], expected, places=6)
                self.assertAlmostEqual(r[-1], expected, places=6)
        l,_ = self.render(x, volumes=(.4,.4), curve=0, drive=6)
        self.assertAlmostEqual(l[-1], .005*.4**3*10**(6/20), places=6)

    def test_loud_signal_remains_proportionate_to_slider_below_unity(self):
        x = [.9] * 96000
        l,_ = self.render(x, volumes=(.4,.4))
        high,_ = self.render(x, volumes=(.8,.8))
        self.assertAlmostEqual(l[-1]/high[-1], .6**1.5, places=5)
        full,_ = self.render(x, volumes=(1.,1.))
        self.assertLessEqual(full[-1], PEAK + 1e-6)
        self.assertGreater(full[-1], PEAK * .94)
        self.assertAlmostEqual(high[-1]/full[-1], (1/1.2)**1.5, places=5)

    def test_linked_stereo_preserves_channel_balance_and_mutes_zero_immediately(self):
        x = [.02] * 10000
        l,r = self.render(x, volumes=(.8,.4))
        self.assertAlmostEqual(l[-1]/r[-1], 8, places=4)
        l,r = self.render(x, volumes=(.8,.8), blocks=[2000], changes={6000:{0:0.,1:0.}})
        self.assertGreater(l[5999], 0)
        self.assertEqual(max(map(abs,l[6000:])), 0)
        self.assertEqual(max(map(abs,r[6000:])), 0)
        l,r = self.render(x, volumes=(.8,0.))
        self.assertGreater(l[-1], 0)
        self.assertEqual(max(map(abs,r)), 0)

    def test_equal_stereo_and_return_to_same_volume_after_large_slider_changes(self):
        # Identical content and exactly the reported 30→80→30→150→30
        # sequence. Measure settled input/output, not the physical receiver.
        rate=24000
        block=[.52*math.sin(2*math.pi*80*i/rate)+.17*math.sin(2*math.pi*1000*i/rate)
               +.07*math.sin(2*math.pi*6000*i/rate) for i in range(rate)]
        x=block*5
        changes={i*rate:{0:v,1:v} for i,v in enumerate((.3,.8,.3,1.5,.3)) if i}
        l,r=self.render(x,rate=rate,volumes=(.3,.3),drive=0,ceiling=-1.2,blocks=[rate],changes=changes)
        self.assertEqual(l,r)
        def level(interval):
            a=l[interval*rate+rate//2:(interval+1)*rate]
            return 10*math.log10(sum(v*v for v in a)/len(a))
        measured=[level(i) for i in range(5)]
        for i in (2,4):self.assertLess(abs(measured[i]-measured[0]),.01,measured)
        self.assertGreater(measured[1],measured[0])
        self.assertGreater(measured[3],measured[1])

    def test_multitone_does_not_wash_out_bass_or_treble_at_high_volume(self):
        rate=48000
        bands=(80,1000,8000)
        amps=(.55,.18,.10)
        x=[sum(a*math.sin(2*math.pi*f*i/rate) for f,a in zip(bands,amps)) for i in range(rate*2)]
        l,r=self.render(x, rate=rate, volumes=(1.0,1.0), blocks=[257,511,1024,64])
        self.assertEqual(l,r)
        self.assertLessEqual(max(map(abs,l)),PEAK+1e-6)
        clean=l[rate:]
        ratios=[amplitude(clean,f,rate)/a for f,a in zip(bands,amps)]
        self.assertLess(20*math.log10(max(ratios)/min(ratios)),.05,ratios)
        latency=delay_samples(rate)
        ref=x[rate-latency:len(x)-latency]
        gain=sum(a*b for a,b in zip(ref,clean))/sum(a*a for a in ref)
        err=math.sqrt(sum((b-a*gain)**2 for a,b in zip(ref,clean))/sum(b*b for b in clean))
        self.assertLess(err,.002,err)
        self.assertGreater(max(map(abs,clean)), PEAK*.85)

    def test_recurring_kicks_preserve_voice_dynamics_and_crest_factor(self):
        rate=48000
        n=rate*4
        beat=rate//2  # 120 BPM electronic track
        # Big bass kicks recur every .5 s; the voice has quiet and loud phrases.
        left=[];right=[]
        for i in range(n):
            t=(i%beat)/rate
            kick=.95*math.sin(2*math.pi*60*t)*math.exp(-t/.048) if t<.25 else 0.
            voice=(.025 if t<.25 else .10)*math.sin(2*math.pi*1000*i/rate)
            left.append(kick+voice*.25);right.append(voice)
        l,r=self.render(left,right, rate=rate, volumes=(1.,1.), blocks=[127,512,193])
        self.assertLessEqual(max(map(abs,l+r)),PEAK+1e-6)
        delay=delay_samples(rate)
        def rms(x):return math.sqrt(sum(a*a for a in x)/len(x))
        # Measure both phrases away from the kick attack and lookahead boundary.
        gains=[];contrasts=[]
        for b in range(2,7):
            ref=[];out=[]
            for start,end in ((.075,.20),(.38,.46)):
                a=b*beat+round(start*rate);z=b*beat+round(end*rate)
                ref.append(rms(right[a:z]));out.append(rms(r[a+delay:z+delay]))
                gains.append(out[-1]/ref[-1])
            contrasts.append(20*math.log10((out[1]/out[0])/(ref[1]/ref[0])))
        self.assertLess(20*math.log10(max(gains)/min(gains)),.5,gains)
        self.assertLess(max(map(abs,contrasts)),.5,contrasts)
        ref=left[beat*2:beat*7];out=l[beat*2+delay:beat*7+delay]
        crest_change=20*math.log10((max(map(abs,out))/rms(out))/(max(map(abs,ref))/rms(ref)))
        self.assertLess(abs(crest_change),.5,crest_change)

    def test_only_sustained_digital_silence_resets_peak_memory(self):
        rate=48000
        loud=[.9*math.sin(2*math.pi*1000*i/rate) for i in range(rate//2)]
        quiet=[.003*math.sin(2*math.pi*1000*i/rate) for i in range(rate//2)]
        def quiet_gain(gap):
            x=loud+gap+quiet
            out,_=self.render(x,rate=rate,volumes=(1.,1.))
            d=delay_samples(rate)
            start=len(loud)+len(gap)+rate//4
            stop=len(x)-d
            return max(map(abs,out[start+d:stop+d]))/.003
        brief=quiet_gain([0.]*rate)
        long_quiet=quiet_gain([1e-5]*int(2.1*rate))
        reset=quiet_gain([0.]*int(2.1*rate))
        requested=1.2**3*10**(18/20)
        self.assertLess(brief,requested*.35)
        self.assertLess(long_quiet,requested*.4)
        self.assertAlmostEqual(reset,requested,places=3)

    def test_true_peak_on_phase_offset_high_frequency_sine(self):
        rate=48000
        x=[math.sin(2*math.pi*12000*i/rate+math.pi/4) for i in range(rate)]
        l,_=self.render(x, rate=rate, volumes=(1.5,1.5))
        # At 4 samples/cycle and 45-degree phase, sample peaks underestimate the
        # actual reconstructed sine by 3.01 dB. Verify its reconstructed amplitude.
        true_amplitude=amplitude(l[rate//2:],12000,rate)
        self.assertLessEqual(true_amplitude, PEAK*1.002)
        self.assertGreater(true_amplitude, PEAK*.94)

    def test_lookahead_controls_loud_transients_before_they_are_emitted(self):
        rate=48000
        n=rate
        left=[.01*math.sin(2*math.pi*997*i/rate) if i<rate//2 else
              .9*math.sin(2*math.pi*12000*i/rate+math.pi/4) for i in range(n)]
        right=[.025*math.sin(2*math.pi*997*i/rate) for i in range(n)]
        l,r=self.render(left,right, rate=rate, volumes=(1.2,1.2), blocks=[33,512,17,1023])
        self.assertLessEqual(max(map(abs,l+r)),PEAK+1e-6)
        # Once the loud sine starts, even the very first 4-sample cycle is
        # protected, not hard-clipped at the first peak.
        at=rate//2+delay_samples(rate)
        self.assertLessEqual(max(map(abs,l[at:at+4]))*math.sqrt(2),PEAK*1.005)
        self.assertGreater(max(map(abs,r[rate//4:rate//2-1000])),.05)

    def test_blocks_sample_rates_and_invalid_inputs(self):
        for rate in (8000,44100,96000):
            with self.subTest(rate=rate):
                x=[.24*math.sin(2*math.pi*127*i/rate) for i in range(8000)]
                x[300]=float('nan');x[301]=float('inf');x[2400]=float('-inf');x[3200]=1e30
                one=self.render(x, rate=rate)
                many=self.render(x, rate=rate, blocks=[1,19,128,337])
                self.assertEqual(one,many)
                self.assertTrue(all(math.isfinite(y) for y in one[0]+one[1]))
                self.assertLessEqual(max(map(abs,one[0])),PEAK+1e-6)

    @staticmethod
    def db_level(samples):
        return 10 * math.log10(max(1e-30,sum(x*x for x in samples)/len(samples)))

    def test_leveling_quiet_dialogue_recovers_after_effect_without_reducing_ordinary_dialogue(self):
        rate=24000
        # Speech-like moving harmonics with syllabic envelope, not steady tones.
        quiet=[];ordinary=[];effect=[]
        for i in range(2*rate):
            t=i/rate
            syllable=.25+.75*math.sin(2*math.pi*2.7*t)**2
            formant=(.48*math.sin(2*math.pi*160*t)+.30*math.sin(2*math.pi*480*t)
                    +.15*math.sin(2*math.pi*1120*t)+.07*math.sin(2*math.pi*2720*t))
            quiet.append(.044*syllable*formant)
            ordinary.append(.36*syllable*formant)
            effect.append(.55*math.sin(2*math.pi*57*t)+.25*math.sin(2*math.pi*293*t)
                          +.13*math.sin(2*math.pi*2131*t))
        x=quiet+effect+quiet+ordinary+[0.]*rate
        def level(y,start,end,leveling=False):
            delay=delay_samples(rate,leveling=leveling)
            return self.db_level(y[round(start*rate)+delay:round(end*rate)+delay])
        for volume in (.2,.4,.8,1.):
            with self.subTest(volume=volume):
                off,_=self.render(x, rate=rate, volumes=(volume,volume), blocks=[511])
                on,_=self.render(x, rate=rate, volumes=(volume,volume), blocks=[31,511,1024], leveling=True)
                before=[level(off,*bounds) for bounds in ((1,2),(3,4),(4.4,5),(5,6),(7,8))]
                after=[level(on,*bounds,leveling=True) for bounds in ((1,2),(3,4),(4.4,5),(5,6),(7,8))]
                self.assertGreaterEqual(after[0]-before[0],2.5,(volume,before,after))
                self.assertLess(after[1]-after[0],before[1]-before[0]-4.,(volume,before,after))
                self.assertLess(after[1],before[1]-1.5,(volume,before,after))
                self.assertLess(after[0]-after[1],6.,(volume,before,after))
                self.assertGreater(after[2],before[2]+4.,(volume,before,after))
                self.assertGreater(after[2],after[0]-5.,(volume,before,after))
                self.assertLess(abs(after[3]-after[0]),2.,(volume,before,after))
                self.assertGreaterEqual(after[4],before[4]-.8,(volume,before,after))
                self.assertLessEqual(max(map(abs,on)),PEAK+1e-6)

    def test_leveling_transient_is_smoothed_in_unaffected_channel_and_releases(self):
        rate=24000
        x=[.025]*(3*rate)
        y=x.copy();y[rate]=.99
        l,r=self.render(x,y,rate=rate,volumes=(1.,1.),leveling=True,blocks=[211,1024])
        delay=delay_samples(rate,leveling=True);at=rate+delay
        self.assertLessEqual(max(map(abs,l+r)),PEAK+1e-6)
        # A right-channel event must not hard-step the otherwise steady left
        # signal in one sample (the old cascade dropped it by -7.74 dB).
        jump=max(abs(a-b) for a,b in zip(l[at-1000:at+rate//2],l[at-999:at+rate//2+1]))
        self.assertLess(jump,.004,jump)
        self.assertGreater(l[at+int(.55*rate)],.92*l[at-1000])
        # At full volume a low-crest source is already loud enough. The
        # leveler should not push a quiet steady input toward full scale.
        off,_=self.render(x,rate=rate,volumes=(1.,1.))
        self.assertLessEqual(l[at-1000],off[rate//2]*10**(.5/20))

    def test_leveling_keeps_zero_mute_noise_floor_and_is_block_consistent(self):
        for rate in (24000,48000):
            with self.subTest(rate=rate):
                x=[.035*math.sin(2*math.pi*331*i/rate) for i in range(rate)]
                a=self.render(x,rate=rate,volumes=(.4,.4),leveling=True)
                b=self.render(x,rate=rate,volumes=(.4,.4),leveling=True,blocks=[1,31,1019,67])
                self.assertEqual(a,b)
                low=[1e-6*math.sin(2*math.pi*220*i/rate) for i in range(rate)]
                off,_=self.render(low,rate=rate,volumes=(.4,.4))
                on,_=self.render(low,rate=rate,volumes=(.4,.4),leveling=True)
                self.assertLess(abs(self.db_level(off[rate//2:])-self.db_level(on[rate//2:])),.15)
                mute,_=self.render(x,rate=rate,volumes=(.4,.4),leveling=True,blocks=[rate//2],changes={rate//2:{0:0.,1:0.}})
                self.assertEqual(max(map(abs,mute[rate//2:])),0.)

    def test_fused_dialogue_leveling_uses_one_protected_stereo_callback(self):
        rate=24000
        n=rate*2
        voice=[.025*math.sin(2*math.pi*331*i/rate)*(0.6+0.4*math.sin(2*math.pi*3.3*i/rate)) for i in range(n)]
        left=[voice[i]+.4*math.sin(2*math.pi*811*i/rate) for i in range(n)]
        right=[voice[i]+.5*math.sin(2*math.pi*919*i/rate) for i in range(n)]
        a=self.render(left,right,rate=rate,volumes=(1.,1.),dialogue=True)
        b=self.render(left,right,rate=rate,volumes=(1.,1.),dialogue=True,blocks=[17,1024,5,251])
        self.assertEqual(a,b)
        self.assertTrue(all(math.isfinite(x) for channel in a for x in channel))
        self.assertLessEqual(max(abs(x) for channel in a for x in channel),PEAK+1e-6)
        mute=self.render(left,right,rate=rate,volumes=(1.,1.),dialogue=True,blocks=[rate],changes={rate:{0:0.,1:0.}})
        self.assertEqual(max(abs(x) for channel in mute for x in channel[rate:]),0.)

    def test_leveling_true_peak_and_sample_rate_invariance(self):
        levels=[]
        for rate in (24000,48000):
            x=[.94*math.sin(2*math.pi*(rate/4)*i/rate+math.pi/4) for i in range(rate*2)]
            l,_=self.render(x, rate=rate, volumes=(1.5,1.5), leveling=True,blocks=[41,1024,71])
            true_amplitude=amplitude(l[rate:],rate/4,rate)
            self.assertLessEqual(true_amplitude,PEAK*1.002)
            quiet=[.027*math.sin(2*math.pi*223*i/rate) for i in range(rate*2)]
            q,_=self.render(quiet,rate=rate,volumes=(.4,.4),leveling=True)
            levels.append(self.db_level(q[rate:]))
        self.assertLess(abs(levels[0]-levels[1]),.2)


if __name__=='__main__':
    unittest.main()
