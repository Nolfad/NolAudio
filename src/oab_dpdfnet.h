/* SPDX-License-Identifier: MIT
 * Optional 48 kHz dialogue estimate using Ceva's native DPDFNet runtime.
 */
#ifndef OAB_DPDFNET_H
#define OAB_DPDFNET_H

typedef struct oab_dpdfnet oab_dpdfnet;

/* Called on initialization/control thread. NULL => unsupported rate/CPU, a CPU
 * too slow to run the model beside video, or allocation/worker failure; caller should preserve its regular processor. */
oab_dpdfnet *oab_dpdfnet_create(unsigned long rate);

/* Lifecycle calls are not concurrent with process(). A subsequent activate
 * discards all stale audio/estimates and resets the model's recurrent state. */
void oab_dpdfnet_activate(oab_dpdfnet *ctx);
void oab_dpdfnet_free(oab_dpdfnet *ctx);

/* Latency in samples, fixed for the lifespan of a successful context. */
unsigned long oab_dpdfnet_latency(const oab_dpdfnet *ctx);

/* Lock-free bounded audio callback: fixed-delay dry stereo plus a
 * latency-aligned centered speech estimate when available. No peak limiter
 * is applied here; keep the project's stereo limiter downstream. Under
 * inference overload, late estimates are discarded and the original
 * aligned stereo remains audible. NULL ctx passes through without delay. */
void oab_dpdfnet_process(oab_dpdfnet *ctx, float left, float right,
                         float *out_l, float *out_r);
#endif
