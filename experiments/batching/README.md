# Batching: llama-server parallel slots (S7.7, D-04 follow-up)

`np_throughput.py` starts llama-server with N slots (`-np N`) and sends N requests at once, each generating
exactly 64 tokens. `node` is the replica path (the whole model in llama-server). `rpc` puts every layer on a
loopback rpc-server (`-dev RPC0`): the split path's transport, with no network delay.

## Dev PC, 2026-11-27 (Windows, CPU only, 4 threads, Qwen2.5-0.5B Q8)

[np-20261127T233438Z.md](results/np-20261127T233438Z.md)

| N | node: total tokens/s | each request | first token | rpc: total tokens/s | each request |
|---|---|---|---|---|---|
| 1 | 48.2 | 51.0 | 93 ms | 44.4 | 47.0 |
| 2 | 68.5 (1.42x) | 37.4 | 181 ms | 65.8 (1.48x) | 35.9 |
| 4 | 92.1 (1.91x) | 26.0 | 350 ms | 87.8 (1.98x) | 24.1 |
| 8 | 106.8 (2.22x) | 15.5 | 729 ms | 98.8 (2.23x) | 14.1 |

- **Batching nearly doubles a node's throughput by N = 4**, and each reply still streams at 26 tokens/s, far
  above reading speed. Past 4 the gain flattens (2.2x at 8) while each reply slows to 15 tokens/s, and the
  first token waits 0.7 s.
- **RPC on loopback costs 5-8%** at every N, so the slot count scales the same on both paths. Over a real
  link, per-token traffic (S5.3) adds to every slot's step; re-run with `netem_relay.py` or on the fleet.
- **Recommendation:** `slots: 4` for CPU replicas of small models, which the deployment API's `slots`
  field sets (default 1, because each slot also reserves its own KV cache: `-c` is per slot times N). Use
  `slots: 2` where memory is tight. Measure again on GPU nodes and larger models before raising the default.
  Placement already counts N sequences of KV cache per replica (`active_sequences`).

## Still to measure

- GPU nodes (the Linux server's A6000s, the Mac's Metal), where batching usually gains much more.
- A 7B-class model, where KV cache per slot matters more.
- RPC over a real link.
