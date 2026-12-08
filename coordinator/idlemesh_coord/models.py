"""Models a group adds itself (S7.5, D-10): where a file may come from, and its placement spec from its own header.

D-10: customers supply their own models (Hugging Face, a URL, or a GGUF file already on the coordinator). There
are no bundled defaults. The licence is shown and must be accepted when a model is added, and the acceptance is
audited. This module is the pure part: parsing a source, and turning a GGUF header into the `ModelSpec` the
placement planner uses, with the same rules the catalog's measured entries follow.
"""
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from .domain.placement import ModelSpec

MIB = 1 << 20
NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}\.gguf$")
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class SourceError(ValueError):
    pass


@dataclass(frozen=True)
class Source:
    kind: str          # "https" (also Hugging Face) or "local" (a file already in the coordinator's model directory)
    url: str | None    # where to download from; None for "local"
    file: str          # the file name it is stored under


def parse_source(source: str) -> Source:
    """Accepted forms:
    - `hf.co/<org>/<repo>:<file>.gguf` or `huggingface.co/<org>/<repo>:<file>.gguf` (a file in a Hugging Face repo);
    - an `https://` URL ending in a .gguf file (http only for a loopback host, for tests);
    - `local:<file>.gguf`, a file an operator already put in the coordinator's model directory.
    """
    source = source.strip()
    m = re.fullmatch(r"(?:hf\.co|huggingface\.co)/([\w.-]+)/([\w.-]+):([\w.-]+\.gguf)", source)
    if m:
        org, repo, file = m.groups()
        return Source("https", f"https://huggingface.co/{org}/{repo}/resolve/main/{file}", _file(file))
    if source.startswith("local:"):
        return Source("local", None, _file(source[6:]))
    u = urlparse(source)
    if u.scheme == "https" or (u.scheme == "http" and u.hostname in LOOPBACK_HOSTS):
        if not u.hostname:
            raise SourceError("the URL has no host")
        return Source("https", source, _file(Path(u.path).name))
    raise SourceError("use hf.co/<org>/<repo>:<file>.gguf, an https:// URL to a .gguf file, or local:<file>.gguf")


def _file(name: str) -> str:
    if not FILE.fullmatch(name):
        raise SourceError(f"{name!r} is not a plain .gguf file name")
    return name


def check_name(name: str) -> str:
    if not NAME.fullmatch(name):
        raise SourceError("model names are 1-64 lower-case letters, digits, '.', '_' or '-'")
    return name


def spec_from_gguf(name: str, meta: dict, tensors: list, max_context_tokens: int, revision: str) -> ModelSpec:
    """A placement spec from the file's own header (no tensor data read):
    - layers: `<arch>.block_count`; bytes per layer: the mean size of the `blk.N.` tensors;
    - output head: `output.weight`, or the token embedding when the model ties them (llama.cpp then keeps a
      copy on the last device);
    - KV cache per token per layer: K and V, f16, `head_count_kv x (embedding_length / head_count)` each;
    - runtime overhead: 64 MiB or 5% of the weights, whichever is larger (the catalog's measured rule of thumb);
    - per-token traffic sizes (D-41): `<arch>.embedding_length`, and the vocabulary from the output layer's (or the
      tied token embedding's) second dimension.
    """
    arch = meta.get("general.architecture")
    if not arch:
        raise SourceError("the GGUF header names no architecture")
    layers = int(meta.get(f"{arch}.block_count") or 0)
    if layers < 1:
        raise SourceError("the GGUF header has no layer count")
    per_block = [0] * layers
    head = embd = 0
    vocab = 0
    params = 0
    for t in tensors:
        n = 1
        for d in t.shape:
            n *= d
        params += n
        m = re.match(r"blk\.(\d+)\.", t.name)
        if m and int(m.group(1)) < layers:
            per_block[int(m.group(1))] += t.nbytes
        elif t.name == "output.weight":
            head = t.nbytes
            vocab = t.shape[1] if len(t.shape) > 1 else vocab
        elif t.name == "token_embd.weight":
            embd = t.nbytes
            vocab = vocab or (t.shape[1] if len(t.shape) > 1 else 0)
    if not all(per_block):
        raise SourceError("some layers have no tensors in the GGUF table")
    heads = int(meta.get(f"{arch}.attention.head_count") or 0)
    heads_kv = int(meta.get(f"{arch}.attention.head_count_kv") or heads)
    width = int(meta.get(f"{arch}.embedding_length") or 0)
    head_dim = int(meta.get(f"{arch}.attention.key_length") or (width // heads if heads else 0))
    if not head_dim:
        raise SourceError("the GGUF header gives no attention width")
    kv = 2 * heads_kv * head_dim * 2
    weights = sum(per_block) + (head or embd)
    experts = int(meta.get(f"{arch}.expert_count") or 0)
    used = int(meta.get(f"{arch}.expert_used_count") or 0)
    total_b = round(params / 1e9, 3)
    return ModelSpec(
        name=name, revision=revision, fmt="gguf", model_class="moe" if experts else "dense",
        total_params_b=total_b, active_params_b=round(total_b * used / experts, 3) if experts and used else total_b,
        layers=layers, bytes_per_layer=round(sum(per_block) / layers), kv_bytes_per_token_per_layer=kv,
        runtime_overhead_bytes=max(64 * MIB, round(0.05 * weights)),
        max_context_tokens=min(max_context_tokens, int(meta.get(f"{arch}.context_length") or max_context_tokens)),
        synthetic=False, head_bytes=head or embd, embed_bytes=embd, embedding_length=width, vocab_size=int(vocab))


def declared_license(meta: dict) -> str | None:
    """The licence the file's own header declares, if any (GGUF `general.license`)."""
    v = meta.get("general.license")
    return str(v)[:100] if v else None
