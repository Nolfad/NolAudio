/* SPDX-License-Identifier: MIT
 *
 * Streaming adapter to the unmodified Ceva DPDFNet inference runtime.
 * Analysis/synthesis framing follows HushMic (dual MIT/Apache-2.0;
 * provenance and exact third-party versions in vendor/dpdfnet/README.md).
 * Neither inference nor FFTs are executed on the audio callback thread.
 */
#define _GNU_SOURCE
#include "oab_dpdfnet.h"
#include "dpdfnet.h"
#include "kiss_fft.h"
#include <errno.h>
#include <math.h>
#include <pthread.h>
#include <sched.h>
#include <semaphore.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <time.h>

enum {
    RATE = 48000, HOP = 480, FFT_SIZE = 960, SPEC_LEN = 962,
    MODEL_HOPS = 5, MAX_BLOCK = 2048, MAX_LEAD = (MAX_BLOCK+HOP-1)/HOP+1,
    MAX_DELAY = (MODEL_HOPS+MAX_LEAD)*HOP, QUEUE = 32,
    RISE_HOPS = 20, FIRST_WAIT = 25, LONGEST_WAIT = 3200, BENCHMARK_HOPS = 40
};
/* A cada 10 ms de som. Acima disto a rede deixa lento um computador que também
 * decodifica vídeo; o foco espectral gasta cerca de um quarto. */
#ifndef HOP_BUDGET_MS
#define HOP_BUDGET_MS 1.0
#endif
#define PI 3.14159265358979323846

/* Build script verifies weights.f32 exactly against upstream SHA-256 before
 * embedding it into read-only, aligned ELF data. The plugin can therefore
 * be moved into any LADSPA directory without model-path or network I/O. */
extern const float oab_dpdfnet_weights_start[];
extern const unsigned char oab_dpdfnet_weights_end[];

typedef struct {
    uint64_t seq;
    float samples[FFT_SIZE]; /* a entrada usa só a primeira metade */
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
    unsigned hop_pos, dry_pos, lead, delay;
    float capture[HOP], estimate[FFT_SIZE];
    float dry[2][MAX_DELAY];
    const float *voice;     /* trecho em uso da estimativa; NULL = só o som original */
    unsigned hold, wait;    /* quadros até o realce voltar depois de uma falha */
    float start_gain, end_gain;
};

static int push(HopQueue *q, uint64_t seq, const float *samples, size_t count) {
    uint_fast64_t w = atomic_load_explicit(&q->write, memory_order_relaxed);
    uint_fast64_t r = atomic_load_explicit(&q->read, memory_order_acquire);
    if (w-r >= QUEUE) return 0;
    Hop *s = &q->slot[w%QUEUE];
    s->seq = seq;
    memcpy(s->samples, samples, count*sizeof(float));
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
 * them on a later hop. */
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
    /* A segunda metade já sai da janela caindo a zero: se o próximo quadro
     * faltar, ela encerra a voz sem degrau. */
    memcpy(output,p->ola,sizeof(p->ola));
    return 1;
}

static double thread_ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_THREAD_CPUTIME_ID,&t);
    return t.tv_sec*1e3+t.tv_nsec/1e6;
}

/* O menor tempo ignora disputa por processador e a subida do relógio da CPU. */
static int fast_enough(oab_dpdfnet *p) {
    float input[HOP]={0.f},output[FFT_SIZE];
    double best=INFINITY;
    if(!reset_model(p)) return 0;
    for(unsigned i=0;i<BENCHMARK_HOPS && best>HOP_BUDGET_MS;++i) {
        double start=thread_ms();
        if(!infer(p,input,output)) return 0;
        best=fmin(best,thread_ms()-start);
    }
    return best<=HOP_BUDGET_MS;
}

static void *worker(void *arg) {
    oab_dpdfnet *p=arg;
    Hop h;
    float out[FFT_SIZE];
    /* O PipeWire roda com prioridade alta e a thread a herdaria, passando na
     * frente do vídeo. Sem a rede o som original continua inteiro. */
    (void)pthread_setschedparam(pthread_self(),SCHED_OTHER,&(struct sched_param){0});
    (void)setpriority(PRIO_PROCESS,0,0);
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
        if(latest > h.seq+p->lead) {have_state=0;continue;}
        if(!have_state || expected!=h.seq) {
            have_state=reset_model(p);
            if(!have_state) continue;
        }
        expected=h.seq+1;
        if(infer(p,h.samples,out)) {
            (void)push(&p->output,h.seq,out,FFT_SIZE);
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
    /* A estimativa de um quadro só pode ser usada num bloco posterior ao que o
     * trouxe: com folga menor que o bloco, o realce some e volta a cada bloco. */
    const char *limit=getenv("NOLAUDIO_MAX_BLOCK");
    int block=limit?atoi(limit):MAX_BLOCK;
    if(block<=0 || block>MAX_BLOCK) block=MAX_BLOCK;
    p->lead=((unsigned)block+HOP-1)/HOP+1;
    p->delay=(MODEL_HOPS+p->lead)*HOP;
    if(!fast_enough(p) || sem_init(&p->wake,0,0)!=0) goto fail;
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
    p->voice=NULL;
    p->hold=0;p->wait=FIRST_WAIT;
    p->start_gain=p->end_gain=0.f;
    /* Failure after a successful create also fails open. Keep the declared
     * delay and the original stereo; a later activate can retry. */
    (void)start_worker(p);
}

unsigned long oab_dpdfnet_latency(const oab_dpdfnet *p) { return p ? p->delay : 0; }

/* Escolhe a contribuição da rede para o próximo quadro. Se o computador não
 * acompanhar, o realce sai de vez e só volta depois de um tempo sem falhas,
 * em vez de ligar e desligar no meio das palavras. */
static void next_hop(oab_dpdfnet *p) {
    p->start_gain=p->end_gain;
    if(p->hop_seq<MODEL_HOPS+p->lead) return;
    if(take_estimate(p,p->hop_seq-p->lead)) {
        p->voice=p->estimate;
        if(p->hold) --p->hold;
        else p->end_gain=fminf(1.f,p->start_gain+1.f/RISE_HOPS);
        return;
    }
    p->voice=p->voice==p->estimate?p->estimate+HOP:NULL;
    p->end_gain=0.f;
    if(!p->hold && p->wait<LONGEST_WAIT) p->wait*=2;
    p->hold=p->wait;
}

void oab_dpdfnet_process(oab_dpdfnet *p,float left,float right,float *out_l,float *out_r) {
    if(!isfinite(left)) left=0.f;
    if(!isfinite(right)) right=0.f;
    if(!p) {*out_l=left;*out_r=right;return;}
    unsigned i=p->hop_pos,d=p->dry_pos;
    if(i==0) next_hop(p);
    float l=p->dry[0][d],r=p->dry[1][d];
    p->dry[0][d]=left;p->dry[1][d]=right;
    /* Model input works in a normalized amplitude range. This bound affects
     * the estimate's analysis ONLY, not either dry channel. */
    p->capture[i]=fminf(1.f,fmaxf(-1.f,.5f*left+.5f*right));
    float gain=p->start_gain+(p->end_gain-p->start_gain)*(float)i/HOP;
    float voice=p->voice?2.f*gain*p->voice[i]:0.f;
    float a=l+voice,b=r+voice;
    *out_l=isfinite(a)?a:l;
    *out_r=isfinite(b)?b:r;
    p->dry_pos=(d+1)%p->delay;
    if(++p->hop_pos==HOP) {
        if(p->running && push(&p->input,p->hop_seq,p->capture,HOP))
            (void)sem_post(&p->wake); /* bounded, nonblocking worker notification */
        ++p->hop_seq;p->hop_pos=0;
        atomic_store_explicit(&p->latest,p->hop_seq,memory_order_release);
    }
}
