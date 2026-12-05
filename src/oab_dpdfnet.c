/* SPDX-License-Identifier: MIT
 *
 * Streaming adapter to the unmodified Ceva DPDFNet inference runtime.
 * Analysis/synthesis framing follows HushMic (dual MIT/Apache-2.0;
 * provenance and exact third-party versions in vendor/dpdfnet/README.md).
 * Neither inference nor FFTs are executed on the audio callback thread.
 */
#define _POSIX_C_SOURCE 200809L
#include "oab_dpdfnet.h"
#include "dpdfnet.h"
#include "kiss_fft.h"
#include <errno.h>
#include <math.h>
#include <pthread.h>
#include <semaphore.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

enum {
    RATE = 48000, HOP = 480, FFT_SIZE = 960, SPEC_LEN = 962,
    MODEL_HOPS = 5, LEAD_HOPS = 3, DELAY = (MODEL_HOPS + LEAD_HOPS)*HOP,
    QUEUE = 32, FADE = HOP/4
};
#define PI 3.14159265358979323846

/* Build script verifies weights.f32 exactly against upstream SHA-256 before
 * embedding it into read-only, aligned ELF data. The plugin can therefore
 * be moved into any LADSPA directory without model-path or network I/O. */
extern const float oab_dpdfnet_weights_start[];
extern const unsigned char oab_dpdfnet_weights_end[];

typedef struct {
    uint64_t seq;
    float samples[HOP];
} Hop;

/* Single producer, single consumer. A slot belongs exclusively to its
 * producer until published with a release-store and to its consumer
 * until the consumer releases it. Nothing waits for room or data. */
typedef struct {
    atomic_uint_fast64_t write, read;
    Hop slot[QUEUE];
} HopQueue;

struct oab_dpdfnet {
    dpdfnet_model *model;
    float *state, *next_state;
    size_t state_len;
    kiss_fft_cfg fft, ifft;
    float window[FFT_SIZE], analysis[FFT_SIZE], ola[FFT_SIZE];
    kiss_fft_cpx time[FFT_SIZE], frequency[FFT_SIZE];
    float spec[SPEC_LEN], enhanced[SPEC_LEN];

    HopQueue input, output;
    sem_t wake;
    int sem_ready, running;
    pthread_t thread;
    atomic_int stop;
    atomic_uint_fast64_t latest;

    uint64_t hop_seq;
    unsigned hop_pos, dry_pos;
    float capture[HOP], estimate[HOP];
    float dry[2][DELAY];
    int valid, next_valid;
    float previous_gain, start_gain;
};

static int push(HopQueue *q, uint64_t seq, const float *samples) {
    uint_fast64_t w = atomic_load_explicit(&q->write, memory_order_relaxed);
    uint_fast64_t r = atomic_load_explicit(&q->read, memory_order_acquire);
    if (w-r >= QUEUE) return 0;
    Hop *s = &q->slot[w%QUEUE];
    s->seq = seq;
    memcpy(s->samples, samples, sizeof(s->samples));
    atomic_store_explicit(&q->write, w+1, memory_order_release);
    return 1;
}

static int pop(HopQueue *q, Hop *out) {
    uint_fast64_t r = atomic_load_explicit(&q->read, memory_order_relaxed);
    uint_fast64_t w = atomic_load_explicit(&q->write, memory_order_acquire);
    if (r==w) return 0;
    *out=q->slot[r%QUEUE];
    atomic_store_explicit(&q->read,r+1,memory_order_release);
    return 1;
}

/* Only called by the output consumer. Drop obsolete estimates, never replay
 * them on a later hop. The next result can be checked without consuming it
 * to taper the current contribution before a known gap. */
static int take_estimate(oab_dpdfnet *p, uint64_t wanted) {
    HopQueue *q=&p->output;
    uint_fast64_t r=atomic_load_explicit(&q->read,memory_order_relaxed);
    uint_fast64_t w=atomic_load_explicit(&q->write,memory_order_acquire);
    /* Snapshot write bounds this loop even if the worker publishes more. */
    while (r!=w && q->slot[r%QUEUE].seq < wanted) ++r;
    int found = r!=w && q->slot[r%QUEUE].seq==wanted;
    if (found) {
        memcpy(p->estimate,q->slot[r%QUEUE].samples,sizeof(p->estimate));
        ++r;
    }
    p->next_valid=found && r!=w && q->slot[r%QUEUE].seq==wanted+1;
    atomic_store_explicit(&q->read,r,memory_order_release);
    return found;
}

static int reset_model(oab_dpdfnet *p) {
    memset(p->analysis,0,sizeof(p->analysis));
    memset(p->ola,0,sizeof(p->ola));
    return dpdfnet_init_state(DPDFNET_MODEL_2,p->state)==0;
}

/* Exactly the 50%-overlapped Vorbis STFT convention used in HushMic's native
 * engine. KISS FFT inverse is unnormalized; divide by FFT_SIZE in OLA. This
 * yields one hop of framing delay plus four hops of model group delay. */
static int infer(oab_dpdfnet *p,const float *input,float *output) {
    memmove(p->analysis,p->analysis+HOP,HOP*sizeof(float));
    memcpy(p->analysis+HOP,input,HOP*sizeof(float));
    for (unsigned i=0;i<FFT_SIZE;++i) {
        p->time[i].r=p->analysis[i]*p->window[i];
        p->time[i].i=0.f;
    }
    kiss_fft(p->fft,p->time,p->frequency);
    for(unsigned i=0;i<=HOP;++i) {
        p->spec[2*i]=p->frequency[i].r;
        p->spec[2*i+1]=p->frequency[i].i;
    }
    if(dpdfnet_process(p->model,p->spec,p->state,p->enhanced,p->next_state)!=0) return 0;
    /* Never feed non-finite results back into the model's recurrent input
     * buffers or allow them to reach the speakers. This runs off the audio
     * thread, so scanning the state is safe and has bounded cost. */
    for(size_t i=0;i<p->state_len;++i) if(!isfinite(p->next_state[i])) return 0;
    for(unsigned i=0;i<SPEC_LEN;++i) if(!isfinite(p->enhanced[i])) return 0;
    float *old=p->state;p->state=p->next_state;p->next_state=old;
    for(unsigned i=0;i<=HOP;++i) {
        p->frequency[i].r=p->enhanced[2*i];
        p->frequency[i].i=p->enhanced[2*i+1];
    }
    for(unsigned i=HOP+1;i<FFT_SIZE;++i) {
        p->frequency[i].r=p->frequency[FFT_SIZE-i].r;
        p->frequency[i].i=-p->frequency[FFT_SIZE-i].i;
    }
    kiss_fft(p->ifft,p->frequency,p->time);
    memmove(p->ola,p->ola+HOP,HOP*sizeof(float));
    memset(p->ola+HOP,0,HOP*sizeof(float));
    for(unsigned i=0;i<FFT_SIZE;++i)
        p->ola[i]+=p->time[i].r*(p->window[i]/FFT_SIZE);
    /* Out-of-range inference is a failure, not an excuse to clip the audio.
     * The dry path already owns this exact sample interval. */
    for(unsigned i=0;i<FFT_SIZE;++i)
        if(!isfinite(p->ola[i]) || fabsf(p->ola[i])>4.f) return 0;
    memcpy(output,p->ola,HOP*sizeof(float));
    return 1;
}

static void *worker(void *arg) {
    oab_dpdfnet *p=arg;
    Hop h;
    float out[HOP];
    uint64_t expected=0;
    int have_state=0;
    while(!atomic_load_explicit(&p->stop,memory_order_acquire)) {
        int rc;
        do { rc=sem_wait(&p->wake); } while (rc<0 && errno==EINTR);
        if(rc!=0 || atomic_load_explicit(&p->stop,memory_order_acquire)) break;
        if(!pop(&p->input,&h)) continue;
        /* A late queue buildup must not cause perpetual lag. Skip already
         * expired hops; reset recurrent state for the next accepted hop. */
        uint64_t latest=atomic_load_explicit(&p->latest,memory_order_acquire);
        if(latest > h.seq+LEAD_HOPS) {have_state=0;continue;}
        if(!have_state || expected!=h.seq) {
            have_state=reset_model(p);
            if(!have_state) continue;
        }
        expected=h.seq+1;
        if(infer(p,h.samples,out)) {
            (void)push(&p->output,h.seq,out);
        } else {
            have_state=0; /* drop estimate, preserve dry, re-seed next hop */
        }
    }
    return NULL;
}

static void stop_worker(oab_dpdfnet *p) {
    if(!p->running) return;
    atomic_store_explicit(&p->stop,1,memory_order_release);
    (void)sem_post(&p->wake);
    pthread_join(p->thread,NULL);
    p->running=0;
}

static int start_worker(oab_dpdfnet *p) {
    atomic_store_explicit(&p->stop,0,memory_order_release);
    if(pthread_create(&p->thread,NULL,worker,p)!=0) return 0;
    p->running=1;
    return 1;
}

void oab_dpdfnet_free(oab_dpdfnet *p) {
    if(!p) return;
    stop_worker(p);
    if(p->sem_ready) sem_destroy(&p->wake);
    kiss_fft_free(p->fft);
    kiss_fft_free(p->ifft);
    dpdfnet_destroy(p->model);
    free(p->state);
    free(p->next_state);
    free(p);
}

oab_dpdfnet *oab_dpdfnet_create(unsigned long rate) {
    if(rate!=RATE || !dpdfnet_cpu_supported()) return NULL;
    const dpdfnet_model_info *info=dpdfnet_get_model_info(DPDFNET_MODEL_2);
    uintptr_t bytes=(uintptr_t)oab_dpdfnet_weights_end-(uintptr_t)oab_dpdfnet_weights_start;
    if(!info || info->abi_version!=DPDFNET_ABI_VERSION ||
       info->sample_rate!=RATE || info->hop_samples!=HOP ||
       info->spectrum_floats!=SPEC_LEN || bytes!=info->weight_floats*sizeof(float)) return NULL;
    oab_dpdfnet *p=calloc(1,sizeof(*p));
    if(!p) return NULL;
    atomic_init(&p->input.read,0);atomic_init(&p->input.write,0);
    atomic_init(&p->output.read,0);atomic_init(&p->output.write,0);
    atomic_init(&p->stop,0);atomic_init(&p->latest,0);
    if(!atomic_is_lock_free(&p->input.read) ||
       !atomic_is_lock_free(&p->input.write) ||
       !atomic_is_lock_free(&p->latest) ||
       !atomic_is_lock_free(&p->stop)) goto fail;
    p->model=dpdfnet_create(DPDFNET_MODEL_2,oab_dpdfnet_weights_start,info->weight_floats);
    p->state_len=info->state_floats;
    p->state=calloc(p->state_len,sizeof(float));
    p->next_state=calloc(p->state_len,sizeof(float));
    p->fft=kiss_fft_alloc(FFT_SIZE,0,NULL,NULL);
    p->ifft=kiss_fft_alloc(FFT_SIZE,1,NULL,NULL);
    if(!p->model || !p->state || !p->next_state || !p->fft || !p->ifft) goto fail;
    for(unsigned i=0;i<FFT_SIZE;++i) {
        double s=sin(PI*(i+.5)/FFT_SIZE);
        p->window[i]=(float)sin(.5*PI*s*s);
    }
    if(sem_init(&p->wake,0,0)!=0) goto fail;
    p->sem_ready=1;
    if(!start_worker(p)) goto fail;
    return p;
fail:
    oab_dpdfnet_free(p);
    return NULL;
}

void oab_dpdfnet_activate(oab_dpdfnet *p) {
    if(!p) return;
    stop_worker(p);
    // At most QUEUE stale wake tokens; none can be produced at this point.
    int rc;
    do { rc=sem_trywait(&p->wake); } while (rc==0 || errno==EINTR);
    atomic_store_explicit(&p->input.read,0,memory_order_relaxed);
    atomic_store_explicit(&p->input.write,0,memory_order_relaxed);
    atomic_store_explicit(&p->output.read,0,memory_order_relaxed);
    atomic_store_explicit(&p->output.write,0,memory_order_relaxed);
    atomic_store_explicit(&p->latest,0,memory_order_relaxed);
    memset(p->dry,0,sizeof(p->dry));
    memset(p->capture,0,sizeof(p->capture));
    memset(p->estimate,0,sizeof(p->estimate));
    p->hop_seq=0;
    p->hop_pos=p->dry_pos=0;
    p->previous_gain=p->start_gain=0.f;
    p->valid=p->next_valid=0;
    /* Failure after a successful create also fails open. Keep the declared
     * delay and the original stereo; a later activate can retry. */
    (void)start_worker(p);
}

unsigned long oab_dpdfnet_latency(const oab_dpdfnet *p) { return p ? DELAY : 0; }

static float smooth(float x) {return x*x*(3.f-2.f*x);}

void oab_dpdfnet_process(oab_dpdfnet *p,float left,float right,float *out_l,float *out_r) {
    if(!isfinite(left)) left=0.f;
    if(!isfinite(right)) right=0.f;
    if(!p) {*out_l=left;*out_r=right;return;}
    unsigned i=p->hop_pos,d=p->dry_pos;
    if(i==0) {
        p->valid=p->hop_seq>=MODEL_HOPS+LEAD_HOPS &&
                 take_estimate(p,p->hop_seq-LEAD_HOPS);
        p->start_gain=p->previous_gain;
    }
    float l=p->dry[0][d],r=p->dry[1][d];
    p->dry[0][d]=left;p->dry[1][d]=right;
    /* Model input works in a normalized amplitude range. This bound affects
     * the estimate's analysis ONLY, not either dry channel. */
    p->capture[i]=fminf(1.f,fmaxf(-1.f,.5f*left+.5f*right));
    float voice=0.f;
    if(p->valid) {
        float gain=1.f;
        if(i<FADE) gain=p->start_gain+(1.f-p->start_gain)*smooth((float)i/(FADE-1));
        if(!p->next_valid && i>=HOP-FADE)
            gain*=smooth((float)(HOP-1-i)/(FADE-1));
        voice=2.f*gain*p->estimate[i];
        p->previous_gain=gain;
    } else {
        p->previous_gain=0.f;
    }
    float a=l+voice,b=r+voice;
    *out_l=isfinite(a)?a:l;
    *out_r=isfinite(b)?b:r;
    p->dry_pos=(d+1)%DELAY;
    if(++p->hop_pos==HOP) {
        if(p->running && push(&p->input,p->hop_seq,p->capture))
            (void)sem_post(&p->wake); /* bounded, nonblocking worker notification */
        ++p->hop_seq;p->hop_pos=0;
        atomic_store_explicit(&p->latest,p->hop_seq,memory_order_release);
    }
}
