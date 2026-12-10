#!/bin/sh
# Build the programs for any Linux with glibc 2.31 or later (Ubuntu 20.04 on). scripts/make_installer.py runs this in
# a rust:1-bullseye container: /agent and /llama are the sources, /build keeps the work, /out takes the programs.
set -eu
# cmake, from the Debian release itself: its security updates are no longer all there to download.
command -v cmake >/dev/null || {
    sed -i "/security/d" /etc/apt/sources.list
    apt-get -qq update && apt-get -qq install -y --no-install-recommends cmake
}
cmake -S /llama -B /build/llama -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=OFF -DGGML_AVX=ON \
    -DGGML_AVX2=ON -DGGML_FMA=ON -DGGML_F16C=ON -DGGML_BMI2=ON -DGGML_SSE42=ON -DGGML_OPENMP=OFF -DGGML_RPC=ON \
    -DLLAMA_OPENSSL=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_BUILD_UI=OFF \
    -DLLAMA_USE_PREBUILT_UI=OFF -DCMAKE_EXE_LINKER_FLAGS="-static-libstdc++ -static-libgcc"
cmake --build /build/llama -j 8 --target ggml-rpc-server llama-bench llama-server
CARGO_TARGET_DIR=/build/agent cargo build --release --locked --manifest-path /agent/Cargo.toml
for f in /build/llama/bin/ggml-rpc-server /build/llama/bin/llama-bench /build/llama/bin/llama-server \
         /build/agent/release/idlemesh-agent; do
    cp "$f" /out/
    strip "/out/$(basename "$f")"
    # Only what every Ubuntu has: glibc itself.
    extra=$(ldd "$f" | grep -Ev 'linux-vdso|ld-linux|lib(c|m|pthread|dl|rt|gcc_s)\.so' || true)
    [ -z "$extra" ] || { echo "$f needs: $extra"; exit 1; }
done
