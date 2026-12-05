"""Offline dialogue/action/music regression using the production LADSPA DSP.

No live audio graph or speakers are contacted. FFmpeg's optional Flite voice
synthesizer provides a real syllabic source; the seeded formant synthesizer
below keeps the same regression meaningful on builders without FFmpeg/Flite.
Unlike held-tone tests this exercises post-action recovery, syllable pauses,
recurrent effects, a quiet new scene and the user's listening-volume curve.
"""
from array import array
import ctypes as ct
import math
from pathlib import Path
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import unittest

from test_all import DPtr
from test_clean import delay_samples

ROOT = Path(__file__).resolve().parents[1]
RATE = 24000
CEILING = -1.2
PEAK = 10 ** (CEILING / 20)


def sample_count(seconds):
    return round(seconds * RATE)


def rms(samples):
    return math.sqrt(sum(v * v for v in samples) / max(1, len(samples)))


def db_ratio(a, b):
    return 20 * math.log10(max(a, 1e-12) / max(b, 1e-12))


def speech_source(force_fallback=False):
    """Return a ~5 s speech clip. Only optional external process is local TTS."""
    ffmpeg = None if force_fallback else shutil.which('ffmpeg')
    if ffmpeg:
        try:
            speech = subprocess.run([
                ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-f', 'lavfi',
                '-i', "flite=text='Quiet now. Can you hear me? I need to tell you something. Keep listening.':voice=slt",
                '-ac', '1', '-ar', str(RATE), '-f', 'f32le', '-'], capture_output=True, check=True,
                timeout=15)
            result = array('f')
            result.frombytes(speech.stdout)
            if sys.byteorder != 'little':
                result.byteswap()
            if len(result) >= sample_count(3) and rms(result) > .001:
                return result, 'Flite'
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    # Variable voiced and unvoiced syllables with formants, stops, stressed
    # words, breath/noise and natural pauses. Seeded, dependency-free fallback.
    rng = random.Random(619)
    result = array('f')
    for syllable in range(18):
        length = sample_count(rng.uniform(.12, .29))
        pitch = rng.uniform(110, 180)
        formants = [(rng.uniform(430, 710), .18), (rng.uniform(1100, 1900), .12),
                    (rng.uniform(2400, 3300), .035)]
        voiced_phase = 2 * math.pi * pitch / RATE
        stress = rng.uniform(.35, 1.0)
        for i in range(length):
            t = i / RATE
            env = min(1., i / 180., (length - i - 1) / 300.) * stress
            voiced = (.32 * math.sin(voiced_phase * i) + .17 * math.sin(2 * voiced_phase * i))
            # Formant carriers with a voiced glottal-like pulse modulation.
            pulse = .5 + .5 * math.cos(voiced_phase * i)
            source = voiced + pulse * sum(amplitude * math.sin(2 * math.pi * frequency * t)
                                          for frequency, amplitude in formants)
            consonant = rng.uniform(-1., 1.) * (.11 if i < 350 else .012)
            result.append(env * (consonant if syllable % 7 == 5 else source + consonant))
        result.extend([0.] * sample_count(.25 if syllable % 5 == 4 else rng.uniform(.025, .075)))
    return result, 'deterministic formant speech'


def speech_clip(source, seconds, target_rms):
    """Scale a speech excerpt by active-frame RMS, retaining individual syllables."""
    frames = [source[i:i + sample_count(.08)] for i in range(0, len(source), sample_count(.08))]
    powers = [rms(frame) for frame in frames]
    threshold = max(powers) * .10
    first = next(i for i, power in enumerate(powers) if power > threshold)
    source = source[first * sample_count(.08):]
    n = sample_count(seconds)
    clip = array('f', (source[i % len(source)] for i in range(n)))
    active_powers = [rms(clip[i:i + sample_count(.08)]) for i in range(0, n, sample_count(.08))]
    voiced = [power for power in active_powers if power > threshold]
    scale = target_rms / statistics.median(voiced)
    fade = sample_count(.025)
    return array('f', (v * scale * min(1., i / fade, (n - i - 1) / fade) for i, v in enumerate(clip)))


def soundtrack(seconds, intensity, *, action=False):
    """Deterministic stereo music/effects with decaying impacts and harmonics."""
    rng = random.Random(4671)
    left, right = array('f'), array('f')
    n = sample_count(seconds)
    taper = sample_count(.035)
    for i in range(n):
        t = i / RATE
        beat = t % .47
        chord = (math.sin(2 * math.pi * 165 * t) + .52 * math.sin(2 * math.pi * 220 * t)
                 + .31 * math.sin(2 * math.pi * 330 * t)) * (.22 + .14 * math.sin(2 * math.pi * 1.2 * t))
        kick = math.sin(2 * math.pi * 73 * beat) * math.exp(-beat / .065) * .58
        cymbal = rng.uniform(-1., 1.) * math.exp(-beat / .11) * .12
        side = .07 * math.sin(2 * math.pi * 680 * t + .45 * math.sin(2 * math.pi * 3 * t))
        rumble = 0.
        if action:
            period = t % .83
            rumble = (.48 * math.sin(2 * math.pi * (48 * period + 11 * period * period))
                      + .24 * rng.uniform(-1., 1.)) * math.exp(-period / .21)
        common = chord + kick + cymbal + rumble
        if action:
            # A sustained, full-bodied effects/orchestral bed, not only a
            # sparse transient (which is expected to retain its impact).
            common += (.45 * math.sin(2 * math.pi * 66 * t)
                       + .20 * math.sin(2 * math.pi * 130 * t)
                       + .16 * math.sin(2 * math.pi * 260 * t))
        env = min(1., i / taper, (n - i - 1) / taper)
        left.append(intensity * env * (common + side))
        right.append(intensity * env * (common - side))
    # Master the synthetic input once (no hard clipping in the fixture itself).
    scale = min(1., .97 / max(max(map(abs, left)), max(map(abs, right))))
    return array('f', (v * scale for v in left)), array('f', (v * scale for v in right))


def film_fixture(force_fallback=False):
    speech, source_type = speech_source(force_fallback)
    left, right = array('f'), array('f')
    # Keep dialogue indices to measure voice-active windows, not background silence.
    sections = {}

    def append(name, l, r=None):
        sections[name] = (len(left), len(left) + len(l))
        left.extend(l)
        right.extend(l if r is None else r)

    append('music', *soundtrack(4, .63))
    append('dialogue', speech_clip(speech, 4, .026))
    append('action', *soundtrack(3, 1.0, action=True))
    append('after_action', speech_clip(speech, 4, .017))
    # A quiet conversation cut by repeated side effects; the effects do not
    # overwrite the dialog source. The left channel remains an intelligibility
    # proxy while the other channel contains the recurring impacts.
    dialogue = speech_clip(speech, 5, .019)
    mixed_right = array('f', dialogue)
    for i in range(len(dialogue)):
        t = i / RATE
        beat = (t + .17) % 1.1
        if beat < .20:
            effect = .78 * math.sin(2 * math.pi * 68 * beat) * math.exp(-beat / .050)
            mixed_right[i] = max(-.97, min(.97, mixed_right[i] + effect))
    append('recurrent', dialogue, mixed_right)
    append('ordinary_dialogue', speech_clip(speech, 4, .075))
    append('silence', array('f', [0.] * sample_count(2)))
    append('new_scene', speech_clip(speech, 4, .013))
    return left, right, sections, source_type


def overlap_fixture(speech, seconds=6.):
    """Centered dialogue and genuinely simultaneous independent stereo music.

    The soundtrack has a centered kick/bass and pad as well as independent
    left/right melodic instruments, ambience and panned action transients.
    There is no artificial antiphase-only accompaniment that a mid/side
    scheme could conveniently cancel. All three stems remain known.
    """
    voice = speech_clip(speech, seconds, .029)
    n = len(voice)
    left, right = array('f'), array('f')
    rng = random.Random(9322)
    for i in range(n):
        t = i / RATE
        beat = t % .48
        motif = int(t / .48) % 4
        # Distinct pitched instruments in each channel, partly panned across
        # the stereo mix. Centered bass and harmony keep the mix realistic.
        left_hz = (440., 523.25, 392., 659.25)[motif]
        right_hz = (329.63, 587.33, 493.88, 392.)[motif]
        melody_env = min(1., beat/.018) * math.exp(-beat/.30)
        l_inst = melody_env * (.25 * math.sin(2*math.pi*left_hz*t)
                               + .11 * math.sin(2*math.pi*2*left_hz*t+.2)
                               + .045 * math.sin(2*math.pi*3*left_hz*t))
        r_inst = melody_env * (.23 * math.sin(2*math.pi*right_hz*t+.6)
                               + .12 * math.sin(2*math.pi*2*right_hz*t+.2)
                               + .04 * math.sin(2*math.pi*3*right_hz*t))
        common = (.17 * math.sin(2*math.pi*73*t)
                  + .12 * math.sin(2*math.pi*61*beat)*math.exp(-beat/.060)
                  + .048 * math.sin(2*math.pi*696*t))
        noise_l = .055 * rng.uniform(-1., 1.) * math.exp(-beat/.10)
        noise_r = .055 * rng.uniform(-1., 1.) * math.exp(-beat/.10)
        impact_t = (t+.13) % 1.17
        impact = .24 * math.sin(2*math.pi*94*impact_t) * math.exp(-impact_t/.065)
        pan = .2 if int((t+.13)/1.17) % 2 else .8
        edge = min(1., i/sample_count(.025), (n-i-1)/sample_count(.025))
        left.append(edge*(common+l_inst+.13*r_inst+noise_l+pan*impact))
        right.append(edge*(common+r_inst+.13*l_inst+noise_r+(1.-pan)*impact))
    # Avoid any clipping in the original test data, preserving all stems and
    # their level ratio if a rare coincident peak needs mastering headroom.
    maximum = max(max(abs(v+b) for v,b in zip(voice,left)),
                  max(abs(v+b) for v,b in zip(voice,right)))
    scale = min(1.,.96/maximum)
    return tuple(array('f',(v*scale for v in stem)) for stem in (voice,left,right))


def mix_stereo(voice, background):
    return tuple(array('f',(v+b for v,b in zip(voice[i],background[i]))) for i in range(2))


def band_energy(samples, ranges):
    """Independent coarse speech-band measure, not the enhancement filter.

    First-order 250 Hz high pass and 4 kHz low pass are used only for the
    analysis. Band energy emphasizes intelligibility rather than sub-bass.
    The filter is run across the signal before selecting voice-active frames.
    """
    hp_coeff=1.-math.exp(-2.*math.pi*250./RATE)
    lp_coeff=1.-math.exp(-2.*math.pi*4000./RATE)
    low=band=0.
    filtered=array('f')
    for value in samples:
        low+=hp_coeff*(value-low)
        band+=lp_coeff*((value-low)-band)
        filtered.append(band)
    return sum(sum(v*v for v in filtered[a:b]) for a,b in ranges)


def stereo_sbr(stems, ranges, *, speech_band=False):
    """Energy ratio of *known* speech and backing stems on active speech."""
    voice, background=stems
    def total(pair):
        if speech_band:
            return sum(band_energy(samples,ranges) for samples in pair)
        return sum(sum(sum(v*v for v in channel[a:b]) for a,b in ranges) for channel in pair)
    return 10.*math.log10(max(total(voice),1e-18)/max(total(background),1e-18))


class DialogueRenderer:
    """Exercise the real four-port speech-presence LADSPA."""
    def __init__(self, library):
        self.lib=ct.CDLL(str(library))
        self.lib.ladspa_descriptor.argtypes=[ct.c_ulong]
        self.lib.ladspa_descriptor.restype=DPtr

    def latency(self):
        func=self.lib.oab_dialogue_test_latency
        func.argtypes=[ct.c_ulong]
        func.restype=ct.c_ulong
        return int(func(RATE))

    def render_known_stems(self, guide, voice, background):
        # The estimator is adaptive. Attribution is meaningful only when the
        # SAME masks from the real mixed signal are applied to each stem.
        # Test-only entry point uses the production estimator/mask path.
        test_fn=self.lib.oab_dialogue_test_render_stems
        test_fn.argtypes=[ct.c_ulong,ct.c_ulong]+[ct.POINTER(ct.c_float)]*10
        test_fn.restype=ct.c_int
        n=len(guide[0]); assert all(len(buf)==n for buf in (*guide,*voice,*background))
        result=(tuple(array('f',[0.])*n for _ in range(2)),tuple(array('f',[0.])*n for _ in range(2)))
        buffers=[(ct.c_float*n).from_buffer(buf) for buf in (*guide,*voice,*background,*result[0],*result[1])]
        assert test_fn(RATE,n,*buffers)==1
        return result

    def render(self, pair, blocks=(83,511,1024)):
        descriptor=self.lib.ladspa_descriptor(0)
        assert descriptor and descriptor.contents.Label==b'oab_dialogue_presence'
        plugin=descriptor.contents
        assert plugin.PortCount==4
        n=len(pair[0]); assert len(pair[1])==n
        result=(array('f',[0.])*n,array('f',[0.])*n)
        backing=[(ct.c_float*n).from_buffer(buf) for buf in (*pair,*result)]
        handle=plugin.instantiate(descriptor,RATE)
        assert handle
        plugin.activate(handle)
        offset=index=0
        try:
            while offset<n:
                count=min(blocks[index%len(blocks)],n-offset)
                for port,buf in enumerate(backing):
                    plugin.connect_port(handle,port,ct.cast(ct.byref(buf,offset*ct.sizeof(ct.c_float)),ct.POINTER(ct.c_float)))
                plugin.run(handle,count)
                offset+=count; index+=1
        finally:
            plugin.cleanup(handle)
        return result


def project_linked_gain(before, final, stems):
    """Recover the common gain actually applied to a mixed signal per sample.

    The clean leveler is stereo linked and delay-aligned. We do NOT render
    stems separately through its nonlinear dynamics: instead we use the gain
    from the real mixed playback for both known stems. Verify the projection
    reproduces the output; otherwise the decomposition would be invalid.
    """
    lag=delay_samples(RATE,leveling=True)
    n=len(before[0])-lag
    voice, soundtrack=stems
    output_voice=(array('f'),array('f'))
    output_bg=(array('f'),array('f'))
    max_residual=0.
    for i in range(n):
        left,right=before[0][i],before[1][i]
        yl,yr=final[0][i+lag],final[1][i+lag]
        norm=left*left+right*right
        gain=(yl*left+yr*right)/norm if norm>1e-18 else 0.
        if i>=sample_count(.3):
            max_residual=max(max_residual,abs(yl-gain*left),abs(yr-gain*right))
        for c in range(2):
            output_voice[c].append(gain*voice[c][i]); output_bg[c].append(gain*soundtrack[c][i])
    assert max_residual<1e-5, f'linked-gain projection residual {max_residual:.3g}'
    return output_voice,output_bg


class CleanRenderer:
    """Use the LADSPA callback ABI exactly as PipeWire's filter chain does."""
    def __init__(self, library):
        self.lib = ct.CDLL(str(library))
        self.lib.ladspa_descriptor.argtypes = [ct.c_ulong]
        self.lib.ladspa_descriptor.restype = DPtr

    def render(self, l, r, *, volume, leveling, dialogue=False, blocks=(257, 1024, 511), changes=None, drive=18):
        descriptor = self.lib.ladspa_descriptor(2 if dialogue else int(leveling))
        if not descriptor:
            raise AssertionError('Dedicated leveling descriptor does not exist; the film path is not independently testable')
        self_desc = descriptor.contents
        expected = b'oab_leveling_dialogue_gain' if dialogue else b'oab_leveling_gain' if leveling else b'oab_clean_gain'
        assert self_desc.Label == expected and self_desc.PortCount == 9
        handle = self_desc.instantiate(descriptor, RATE)
        assert handle
        n = len(l)
        assert len(r) == n
        out_l, out_r = array('f', [0.]) * n, array('f', [0.]) * n
        backing = [(ct.c_float * n).from_buffer(data) for data in (l, r, out_l, out_r)]
        control = [ct.c_float(value) for value in (volume, volume, 1., drive, CEILING)]
        for port, value in enumerate(control, 4):
            self_desc.connect_port(handle, port, ct.pointer(value))
        self_desc.activate(handle)
        size, offset, iteration = ct.sizeof(ct.c_float), 0, 0
        changes = changes or {}
        boundaries = sorted(changes)
        try:
            while offset < n:
                if offset in changes:
                    control[0].value = control[1].value = changes[offset]
                while boundaries and boundaries[0] <= offset:
                    boundaries.pop(0)
                count = min(blocks[iteration % len(blocks)], n - offset)
                if boundaries:
                    count = min(count, boundaries[0] - offset)
                for port, buf in enumerate(backing):
                    self_desc.connect_port(handle, port, ct.cast(ct.byref(buf, offset * size), ct.POINTER(ct.c_float)))
                self_desc.run(handle, count)
                offset += count
                iteration += 1
        finally:
            self_desc.cleanup(handle)
        return out_l, out_r


def active_indexes(source, section, min_time=0., max_time=None):
    """Voice-active frames with an absolute/relative noise-floor exclusion."""
    start, end = section
    step = sample_count(.10)
    stop = end if max_time is None else min(end, start + sample_count(max_time))
    first = start + sample_count(min_time)
    powers = [(i, i + step, rms(source[i:i + step])) for i in range(first, stop - step + 1, step)]
    if not powers:
        raise AssertionError('empty analysis range')
    peak = max(power for _, _, power in powers)
    return [(i, j) for i, j, power in powers if power > max(.0008, peak * .17)]


def measured_level(samples, ranges, *, leveling=False):
    lag = delay_samples(RATE, leveling=leveling)
    powers = [rms(samples[i + lag:j + lag]) for i, j in ranges if j + lag <= len(samples)]
    if not powers:
        raise AssertionError('no voice-active analysis frames')
    return statistics.median(powers)


@unittest.skipUnless(shutil.which('gcc'), 'gcc required for film DSP test')
class FilmScenarioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='oab-film-test-')
        binary = Path(cls.tmp.name) / 'film.so'
        subprocess.run(['gcc', '-O2', '-std=c11', '-shared', '-fPIC', '-Wall', '-Wextra', '-Werror',
                        str(ROOT / 'src/oab_clean.c'), '-lm', '-o', str(binary)], check=True, capture_output=True, text=True)
        cls.renderer = CleanRenderer(binary)
        dialogue_binary = Path(cls.tmp.name) / 'dialogue.so'
        subprocess.run(['gcc', '-O2', '-std=c11', '-shared', '-fPIC', '-Wall', '-Wextra', '-Werror',
                        '-DOAB_DIALOGUE_TEST', str(ROOT / 'src/oab_dialogue.c'), '-lm', '-o', str(dialogue_binary)], check=True, capture_output=True, text=True)
        cls.dialogue = DialogueRenderer(dialogue_binary)
        cls.left, cls.right, cls.sections, cls.fixture_kind = film_fixture()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_dialogue_after_effects_and_volume_law_at_real_slider_values(self):
        # 30 seconds of mixed content, tested at the exact values used for TV/PC.
        print(f'Film scenarios: {len(self.left)/RATE:.1f}s; speech={self.fixture_kind}')
        recovered_levels = []
        source_ranges = {name: active_indexes(self.left, self.sections[name], min_time=.3, max_time=2.5)
                         for name in ('dialogue', 'after_action', 'recurrent', 'ordinary_dialogue', 'new_scene')}
        # The first second after an explosion is a separate, earlier recovery check.
        early = active_indexes(self.left, self.sections['after_action'], min_time=.12, max_time=1.1)
        music = active_indexes(self.left, self.sections['music'], min_time=1.)
        action = active_indexes(self.left, self.sections['action'], min_time=.5)
        for volume in (.20, .40, .80, 1.):
            with self.subTest(volume=volume):
                normal_l, normal_r = self.renderer.render(self.left, self.right, volume=volume, leveling=False)
                leveled_l, leveled_r = self.renderer.render(self.left, self.right, volume=volume, leveling=True)
                normal = {name: measured_level(normal_l, ranges) for name, ranges in source_ranges.items()}
                leveled = {name: measured_level(leveled_l, ranges, leveling=True) for name, ranges in source_ranges.items()}
                gains = {name: db_ratio(leveled[name], normal[name]) for name in normal}
                early_gain = db_ratio(measured_level(leveled_l, early, leveling=True), measured_level(normal_l, early))
                music_gain = db_ratio(measured_level(leveled_l, music, leveling=True), measured_level(normal_l, music))
                effect_gain = db_ratio(measured_level(leveled_l, action, leveling=True), measured_level(normal_l, action))
                whole_gain = db_ratio(rms(leveled_l), rms(normal_l))
                print(f'Film {volume:.0%}: dialogue changes { {name: round(level, 1) for name, level in gains.items()} }; '
                      f'early={early_gain:+.1f}dB music={music_gain:+.1f}dB effects={effect_gain:+.1f}dB overall={whole_gain:+.1f}dB')
                self.assertGreater(gains['dialogue'], 2., 'unassisted quiet dialogue is not made audible')
                self.assertGreater(gains['after_action'], 3., 'quiet speech remains suppressed after sustained effects')
                self.assertGreater(early_gain, .5, 'speech directly after an action scene remains suppressed')
                self.assertGreater(gains['recurrent'], 1., 'repeated effects still suppress the intervening dialogue')
                self.assertGreater(gains['new_scene'], 2., 'whispered new scene loses volume after silence')
                self.assertGreater(gains['ordinary_dialogue'], -1.5, 'ordinary dialogue is unnecessarily attenuated')
                self.assertGreater(whole_gain, -2.5, 'the leveler lowers the entire soundtrack')
                self.assertGreater(music_gain, -4., 'ordinary music is needlessly attenuated')
                self.assertLess(effect_gain, -.25, 'sustained loud effects are not tempered')
                contrast = db_ratio(leveled['after_action'], measured_level(leveled_l, action, leveling=True))
                self.assertLess(contrast, 6., 'quiet scene is over-amplified relative to loud effects')
                self.assertGreater(gains['after_action'] - effect_gain, 3., 'film dialogue/effect contrast does not improve')
                self.assertLessEqual(max(abs(v) for v in leveled_l), PEAK + 1e-5)
                self.assertLessEqual(max(abs(v) for v in leveled_r), PEAK + 1e-5)
                silent_start, silent_end = self.sections['silence']
                lag = delay_samples(RATE, leveling=True)
                self.assertEqual(max(abs(v) for v in leveled_l[silent_start + lag:silent_end + lag]), 0.)
                self.assertEqual(max(abs(v) for v in leveled_r[silent_start + lag:silent_end + lag]), 0.)
                recovered_levels.append(leveled['after_action'])
        self.assertTrue(all(new > old for old, new in zip(recovered_levels, recovered_levels[1:])),
                        'film leveler overrides the system volume progression')

    def test_dialogue_over_music_in_the_same_scene(self):
        # Use a separate, real speech source and known partially centered
        # instruments; the dialogue is quieter than the music throughout.
        speech, source_type = speech_source(force_fallback=self.fixture_kind != 'Flite')
        v,l,r=overlap_fixture(speech)
        voice=(v,v)
        background=(l,r)
        mixed=mix_stereo(voice,background)
        presence_lag=self.dialogue.latency()
        ranges=active_indexes(v,(0,len(v)-delay_samples(RATE,leveling=True)-presence_lag),min_time=.4)
        shifted_ranges=[(a+presence_lag,b+presence_lag) for a,b in ranges]
        src_stems=(voice,background)
        input_sbr=stereo_sbr(src_stems,ranges,speech_band=True)
        self.assertLess(input_sbr,-7.,'fixture must actually mask the quiet speech')
        out_voice,out_bg=self.dialogue.render_known_stems(mixed,voice,background)
        out_mix=self.dialogue.render(mixed)
        for output,known_voice,known_bg in zip(out_mix,out_voice,out_bg):
            self.assertLess(max(abs(a-b-c) for a,b,c in zip(output,known_voice,known_bg)),2e-6,
                            'mixture-derived stem outputs must reconstruct the real adaptive output')
        enhanced_stems=(out_voice,out_bg)
        print(f'Simultaneous {source_type} + stereo music: input speech-band SBR={input_sbr:.1f}dB; '
              f'presence-only change={stereo_sbr(enhanced_stems,shifted_ranges,speech_band=True)-input_sbr:+.2f}dB')
        self.assertGreater(stereo_sbr(enhanced_stems,shifted_ranges,speech_band=True)-input_sbr,3.,
                           'dialogue remains masked by partly centered stereo instruments')
        # The real complete processing chain runs on a mixed signal, not on
        # isolated dialogue. Measure stem energy under its actual linked gain.
        # Compare against the *same* gain-leveling stage without presence to
        # isolate the simultaneous masking improvement from scene leveling.
        for volume in (.4,.8,1.):
            with self.subTest(volume=volume):
                blocks=(83,511,1024)  # same sizes as standalone spectral estimator
                baseline=self.renderer.render(*mixed,volume=volume,leveling=True,blocks=blocks)
                focused=self.renderer.render(*mixed,volume=volume,leveling=True,dialogue=True,blocks=blocks)
                composed=self.renderer.render(*out_mix,volume=volume,leveling=True,blocks=blocks)
                delta=max(abs(a-b) for actual,reference in zip(focused,composed) for a,b in zip(actual,reference))
                self.assertLessEqual(delta,1e-7,'fused processor diverges from its shared estimator/leveling core')
                baseline_stems=project_linked_gain(mixed,baseline,src_stems)
                focused_stems=project_linked_gain(out_mix,focused,enhanced_stems)
                before=stereo_sbr(baseline_stems,ranges,speech_band=True)
                after=stereo_sbr(focused_stems,shifted_ranges,speech_band=True)
                allband=stereo_sbr(focused_stems,shifted_ranges)-stereo_sbr(baseline_stems,ranges)
                print(f'Simultaneous {volume:.0%}: speech-band SBR {before:.1f}→{after:.1f}dB '
                      f'({after-before:+.2f}dB); full-band SBR {allband:+.2f}dB; fused/composed max delta={delta:.2g}')
                self.assertGreater(after-before,3.,'simultaneous speech remains masked after final gain protection')
                self.assertGreater(allband,1.5,'full-band dialogue/background contrast did not improve')
                self.assertLessEqual(max(abs(v) for channel in focused for v in channel),PEAK+1e-5)
                self.assertTrue(all(math.isfinite(v) for channel in focused for v in channel))

    def test_centered_mono_material_cannot_be_independently_separated(self):
        # A voice and backing in the exact same stereo position, with the
        # same spectral content, provide no source-location cue. A speech
        # focus algorithm must not invent separation in this situation.
        speech, _ = speech_source(force_fallback=True)
        v,l,r=overlap_fixture(speech,seconds=4.)
        # The two real center-mixed stems remain mono and are not subtracted.
        center_music=array('f',(.5*(a+b) for a,b in zip(l,r)))
        centered=(center_music,center_music)
        voice=(v,v)
        mixture=mix_stereo(voice,centered)
        output=self.dialogue.render(mixture)
        isolated_voice,isolated_music=self.dialogue.render_known_stems(mixture,voice,centered)
        self.assertEqual(output[0],output[1],'centered audio was incorrectly spatialized')
        self.assertLess(max(abs(a-b-c) for a,b,c in zip(output[0],isolated_voice[0],isolated_music[0])),2e-6)
        self.assertGreater(rms(isolated_music[0]),.5*rms(center_music),'centered music was spuriously removed')
        # Mathematically indistinguishable coincident sources: spectral EQ
        # affects both identically, and their known ratio cannot improve.
        same_spectrum=array('f',(value*2.5 for value in v))
        coincident=(same_spectrum,same_spectrum)
        same_voice,same_output=self.dialogue.render_known_stems(mix_stereo(voice,coincident),voice,coincident)
        lag=self.dialogue.latency()
        ranges=active_indexes(v,(0,len(v)-lag),min_time=.4)
        shifted=[(a+lag,b+lag) for a,b in ranges]
        before=stereo_sbr((voice,coincident),ranges,speech_band=True)
        after=stereo_sbr((same_voice,same_output),shifted,speech_band=True)
        self.assertAlmostEqual(after,before,places=5)

    def test_transient_on_other_channel_does_not_create_step_or_break_mute(self):
        n = sample_count(5.)
        # Constant quiet witness on one channel isolates gain-envelope jumps:
        # any spike/discontinuity on that channel is created by the DSP, not
        # by the input's own transient. The other channel has sharp impacts.
        left, right = array('f', [.025]) * n, array('f', [.025]) * n
        for when in (1., 1.53, 2.25, 2.86, 3.45):
            start = sample_count(when)
            right[start] = .95
            for k in range(1, sample_count(.08)):
                t = k / RATE
                right[start + k] += .87 * math.cos(2 * math.pi * 80 * t) * math.exp(-t / .015)
        mute_start = sample_count(4.2)
        rendered_l, rendered_r = self.renderer.render(left, right, volume=1., leveling=True, blocks=(79, 307, 512), changes={mute_start: 0.})
        start = sample_count(.7)
        max_step = max(abs(rendered_l[i] - rendered_l[i - 1]) for i in range(start, mute_start))
        self.assertLess(max_step, .004, f'leveling creates a pop on quiet channel: single-sample step {max_step:.5f}')
        self.assertLessEqual(max(abs(v) for v in rendered_l), PEAK + 1.e-6)
        self.assertLessEqual(max(abs(v) for v in rendered_r), PEAK + 1.e-6)
        self.assertEqual(max(abs(v) for v in rendered_l[mute_start:]), 0.)
        self.assertEqual(max(abs(v) for v in rendered_r[mute_start:]), 0.)
        print(f'Film isolated-transient witness: max DSP-induced quiet-channel step={max_step:.6f}')
