# Images for the simulated fleet (deploy/sim/README.md). Build context: the repository root.
#
#   target coordinator   the coordinator (llama.cpp mode) with llama-server
#   target agent         idlemesh-agent with ggml-rpc-server, llama-server and llama-bench beside it
#
# Both carry the same llama.cpp build, so their backend digests match (llama.cpp-v0.9.0).

ARG LLAMA_CPP_TAG=v0.9.0
# Parallel compile jobs. Each llama.cpp job can take ~0.5-1 GB: an unbounded -j on a 24-thread laptop with
# 16 GB RAM exhausted memory and took VS Code down with it. sim.py passes --jobs (default 2).
ARG BUILD_JOBS=2

# ---- llama.cpp (CPU, RPC), the build the runbooks use ----
FROM debian:bookworm-slim AS llama
ARG LLAMA_CPP_TAG
ARG BUILD_JOBS
# ON tunes for this machine's CPU (fastest; the images run where they are built). OFF for portable images.
ARG LLAMA_NATIVE=ON
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential cmake git ca-certificates libgomp1 \
    && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 --branch ${LLAMA_CPP_TAG} https://github.com/ggml-org/llama.cpp.git /src/llama.cpp
WORKDIR /src/llama.cpp
RUN cmake -B build -DGGML_RPC=ON -DLLAMA_CURL=OFF -DGGML_CUDA=OFF -DLLAMA_USE_PREBUILT_UI=OFF \
        -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=${LLAMA_NATIVE} -DCMAKE_BUILD_TYPE=Release \
    && cmake --build build --config Release -j ${BUILD_JOBS} --target ggml-rpc-server llama-server llama-bench \
    && mkdir -p /opt/llama/bin \
    && cp build/bin/ggml-rpc-server build/bin/llama-server build/bin/llama-bench /opt/llama/bin/

# ---- the agent ----
FROM rust:1-slim-bookworm AS agent-build
ARG BUILD_JOBS
WORKDIR /src/agent
COPY agent/ ./
RUN cargo build --release --locked -j ${BUILD_JOBS}

# ---- coordinator ----
FROM python:3.12-slim-bookworm AS coordinator
# sim.py removes images with this label once a rebuild leaves them untagged.
LABEL org.idlemesh.sim="1"
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 iproute2 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml ./
COPY coordinator/ coordinator/
RUN pip install --no-cache-dir .
COPY scripts/ scripts/
COPY contracts/ contracts/
COPY config/ config/
COPY --from=llama /opt/llama/bin/ /opt/llama/bin/
ENV IDLEMESH_RUNTIME=llamacpp \
    IDLEMESH_LLAMACPP_BIN=/opt/llama/bin \
    IDLEMESH_LLAMACPP_LOCAL_DEVICE=none \
    IDLEMESH_MODEL_DIR=/models \
    IDLEMESH_DATA_DIR=/data
EXPOSE 8765
CMD ["python", "scripts/dev_server.py", "--llamacpp", "--model-source", "coordinator", \
     "--host", "0.0.0.0", "--port", "8765", "--site-config", "/sim/site.yaml"]

# ---- agent ----
FROM debian:bookworm-slim AS agent
LABEL org.idlemesh.sim="1"
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 iproute2 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=llama /opt/llama/bin/ /opt/llama/bin/
COPY --from=agent-build /src/agent/target/release/idlemesh-agent /usr/local/bin/idlemesh-agent
COPY deploy/sim/agent-entrypoint.sh /usr/local/bin/agent-entrypoint.sh
COPY deploy/sim/sim-link.sh /usr/local/bin/sim-link
RUN chmod +x /usr/local/bin/agent-entrypoint.sh /usr/local/bin/sim-link
EXPOSE 50100
ENTRYPOINT ["/usr/local/bin/agent-entrypoint.sh"]
