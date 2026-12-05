# Third-party DPDFNet inference runtime and KISS FFT

The optimized C/ASM runtime files in `src/` and `include/`, and the model 2
packed weights and manifest in `models/`, are unmodified copies of [Ceva
DPDFNet](https://github.com/ceva-ip/DPDFNet), commit
`afa8292f3b8083c3daadd06dbcfe4ff877dd3172`, from its
`optimized_inference/` directory. Apache-2.0; see `LICENSE`. The runtime is
the same code used by [HushMic v1.0.0](https://github.com/Fovty/HushMic/tree/v1.0.0/crates/hushmic-denoiser/native).
HushMic framing provenance and its MIT license notice are included in
`HUSHMIC-LICENSE-MIT`. The upstream runtime supports model 2 and model 8; NolAudio bundles only the
lighter, 48 kHz HR model 2 weights. Their upstream manifest records both the
weights' own SHA-256 and the source ONNX model SHA-256.

The KISS FFT 131.1.0 complex FFT files in `kissfft/` are unmodified from
[upstream](https://github.com/mborgerding/kissfft/tree/8f47a67f595a6641c566087bf5277034be64f24d)
commit `8f47a67f595a6641c566087bf5277034be64f24d`. BSD-3-Clause;
see `kissfft/LICENSE` and `COPYING`.

NolAudio's adapter uses the HushMic streaming frame convention (960-sample
Vorbis analysis/synthesis, 480-sample hop, model delay of 4 hops plus 1
framing hop), KISS FFT for spectral transforms, and invokes the actual
DPDFNet inference engine. The original dry stereo is kept sample-aligned
with the mono estimate. Only the estimated dialogue is added; no component
of the original stereo is discarded. The existing volume/limiting stage
must remain downstream. The adapter does not represent perfect source
separation and may identify a sung voice as speech.

`bash build.sh /absolute/path/libdpdfnet.a` verifies the model hash,
compiles the pinned code with GCC's standard x86-64 target and its upstream
AVX2/FMA kernel flags, and embeds the model into read-only ELF data. No files
are fetched. AVX-VNNI specialization is intentionally omitted for broad
toolchain compatibility. Callers must check the runtime's CPU feature probe
before creating the model. Unsupported CPUs/architectures/rates should keep
the regular film dialogue processor.
