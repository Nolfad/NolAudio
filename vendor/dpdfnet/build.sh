#!/usr/bin/env bash
# Reproducible local build of the pinned upstream AVX2 engine. No downloads.
set -euo pipefail
if [[ $# != 1 || $(uname -m) != x86_64 ]]; then
    echo "Usage (x86_64 Linux): bash build.sh /path/to/libdpdfnet.a" >&2
    exit 1
fi
out="$(realpath -m "$1")"
mkdir -p "$(dirname "$out")"
cd "$(dirname "$0")"
# Preserve the exact Apache-licensed weights from the upstream manifest.
(cd models/dpdfnet2_48khz_hr && printf '%s  %s\n' \
    cb7248b8fccbff7b32f254ec2ed0061e604514b2ccd98d997cd081a876424e7b weights.f32 | sha256sum -c -)
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
common=(-std=gnu11 -O3 -fPIC -fvisibility=hidden -Wall -Wextra -Werror -ffp-contract=off -Iinclude -Isrc -Isrc/private)
for size in 2 8; do
    options=("${common[@]}" -include "$PWD/src/private/namespace${size}.h" -DDPDF_MODEL_SIZE="$size"
             -DDPDF_X86_DISPATCH -DDPDF_QASM64 -DDPDF_QFUSED64 -DDPDF_QPAIR_FIXED)
    if [[ "$size" = 2 ]]; then
        options+=(-DDPDF_QFUSED256 -DDPDF_QPAIR_FUSED64)
    fi
    md="src/models/dpdfnet${size}_48khz_hr"
    sources=(src/model_backend.c "$md/generated_model.c" src/common/full_ops.c
             src/common/dpdf_dprnn.c src/common/avx2.c src/common/int8.c
             src/common/extended_ops.c src/common/fp16.c
             src/common/qdot64_fixed_avx2.S src/common/qdot4pair_fixed_avx2.S
             "$md/qaffine64_fused_avx2.S")
    if [[ "$size" = 2 ]]; then
        sources+=("$md/qaffine256_fused_avx2.S" "$md/qaffine4pair64_fused_avx2.S")
    fi
    for f in "${sources[@]}"; do
        opt=()
        case "$f" in
            */avx2.c|*/int8.c) opt+=(-mavx2 -mfma) ;;
            */fp16.c) opt+=(-mavx2 -mfma -mf16c) ;;
        esac
        gcc "${options[@]}" "${opt[@]}" -c "$f" -o "$tmp/${size}-$(basename "$f").o"
    done
done
gcc "${common[@]}" -c src/runtime.c -o "$tmp/runtime.o"
gcc "${common[@]}" -c kissfft/kiss_fft.c -o "$tmp/kissfft.o"
# Assemble in this directory so the relative model path is independent of
# whitespace/quotes in users' installation paths and embedded debug strings.
cat > "$tmp/weights.S" <<'ASM'
.section .rodata
.balign 64
.global oab_dpdfnet_weights_start
.hidden oab_dpdfnet_weights_start
.type oab_dpdfnet_weights_start,@object
oab_dpdfnet_weights_start:
.incbin "models/dpdfnet2_48khz_hr/weights.f32"
.size oab_dpdfnet_weights_start, .-oab_dpdfnet_weights_start
.global oab_dpdfnet_weights_end
.hidden oab_dpdfnet_weights_end
oab_dpdfnet_weights_end:
.section .note.GNU-stack,"",@progbits
ASM
gcc -fPIC -c "$tmp/weights.S" -o "$tmp/weights.o"
ar crsD "$tmp/libdpdfnet.a" "$tmp"/*.o
mv "$tmp/libdpdfnet.a" "$out"
