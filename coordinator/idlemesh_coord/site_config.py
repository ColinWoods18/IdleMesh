"""Site configuration: one YAML file per coordinator (S1.12).

``config/example.site.yaml`` documents every key. Validation is strict (unknown keys are errors) so a typo
in an admin's file fails at startup instead of being silently ignored. Sections for later sprints are
validated and kept now so the file format is stable; ``Settings.from_site`` applies what exists today
(queue limits and deadlines), and ``obs.setup_logging`` takes the logging section.
"""
import os
import re
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

ENV = "IDLEMESH_SITE_CONFIG"
_ID = r"^[a-z0-9][a-z0-9-]{0,62}$"
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_DAYS = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Site(_Strict):
    org_id: str = Field(pattern=_ID)
    site_id: str = Field(pattern=_ID)
    name: str = Field(min_length=1, max_length=200)


class Logging(_Strict):
    level: Literal["error", "warn", "warning", "info", "debug"] = "info"
    file: str | None = None
    max_mb: float = Field(10, gt=0, le=1024)
    keep: int = Field(5, ge=0, le=100)


class Telemetry(_Strict):
    tier: Literal["minimal", "operational", "research"] = "operational"
    interval_s: int = Field(60, ge=10, le=3600)
    retention_days: int = Field(90, ge=1, le=3650)
    pseudonymize_nodes: bool = True


class Idle(_Strict):
    idle_after_s: int = Field(600, ge=30)
    ramp_s: int = Field(1800, ge=0)
    yield_level: float = Field(0.02, ge=0, le=1)
    yield_within_ms: int = Field(1000, ge=100, le=60_000)


class Window(_Strict):
    name: str = Field(min_length=1, max_length=60)
    days: list[str]
    start: str
    end: str
    max_level: float = Field(ge=0, le=1)

    @field_validator("days")
    @classmethod
    def _days(cls, v: list[str]) -> list[str]:
        bad = [d for d in v if d not in _DAYS]
        if not v or bad:
            raise ValueError(f"days must be a non-empty list of {sorted(_DAYS)}; got {bad or v}")
        return v

    @field_validator("start", "end")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        if not _HHMM.match(v):
            raise ValueError(f"times are 24-hour HH:MM; got {v!r}")
        return v


class Contribution(_Strict):
    max_memory_fraction: float = Field(0.5, gt=0, le=1)
    max_cpu_fraction: float = Field(0.75, gt=0, le=1)
    allow_battery: bool = False
    windows: list[Window] = []


class Probes(_Strict):
    """How often network figures are refreshed. Most nodes are desktops that never move, so figures are
    recorded on change (first figure, new subnet, a large RTT change) and otherwise only rarely (S5.1)."""
    rtt_refresh_h: float = Field(24, gt=0, le=24 * 30)
    rtt_change_pct: float = Field(50, gt=0, le=1000)
    bandwidth_every_h: float = Field(168, gt=0)
    bandwidth_off_hours_only: bool = True
    # Off-hours for the slow bandwidth refresh, in the coordinator's local time; weekends count all day (S5.2).
    off_hours_start: str = "20:00"
    off_hours_end: str = "07:00"
    bandwidth_test_mb: int = Field(8, ge=1, le=64)  # bytes each way per test, in MiB

    @field_validator("off_hours_start", "off_hours_end")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        if not _HHMM.match(v):
            raise ValueError(f"times are 24-hour HH:MM; got {v!r}")
        return v


class Clusters(_Strict):
    """When nodes share a network cluster (S5.4, D-22)."""
    max_rtt_ms: float = Field(5.0, gt=0, le=1000)
    min_mbps: float = Field(100.0, ge=0)
    max_age_h: float = Field(72, gt=0, le=24 * 30)
    recompute_every_s: int = Field(300, ge=10, le=86_400)


class Predictor(_Strict):
    """The availability predictor (S6.1): idle probability per node by hour of the week, in the coordinator's
    local time."""
    window_days: float = Field(28, gt=0, le=366)        # samples older than this are not used
    horizons_min: list[int] = Field([30, 60, 120], min_length=1, max_length=8)
    default_horizon_min: int = Field(60, ge=1)          # what placement asks for
    prior_strength: float = Field(10.0, ge=0, le=10_000)  # samples' worth of weight given to the node's own rate
    recompute_every_s: int = Field(3600, ge=60, le=7 * 86_400)
    accuracy_every_h: float = Field(6, gt=0, le=24 * 7)  # score the last day against an older fit (S6.4)

    @model_validator(mode="after")
    def _horizons(self):
        if any(h < 1 or h > 24 * 60 for h in self.horizons_min):
            raise ValueError("horizons_min are minutes between 1 and 1440")
        if self.default_horizon_min not in self.horizons_min:
            raise ValueError("default_horizon_min must be one of horizons_min")
        return self


class FleetWindow(_Strict):
    """A time of the week with other fleet bounds (S8.9), such as more nodes overnight. In the coordinator's local
    time; an end before the start runs past midnight."""
    name: str = Field(min_length=1, max_length=60)
    days: list[str]
    start: str
    end: str
    min_active_nodes: int | None = Field(None, ge=0)
    max_active_nodes: int | None = Field(None, ge=1)
    min_copies: int | None = Field(None, ge=1, le=10)   # D-43: copies of each model in use kept in this window

    @field_validator("days")
    @classmethod
    def _days(cls, v: list[str]) -> list[str]:
        return Window._days(v)

    @field_validator("start", "end")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        return Window._hhmm(v)


class Fleet(_Strict):
    """Fleet scaling (S8.9): bounds on the nodes serving autoscaled models' replicas at once."""
    min_active_nodes: int = Field(1, ge=0)
    max_active_nodes: int = Field(50, ge=1)
    warm_standbys: int = Field(1, ge=0)
    min_copies: int = Field(1, ge=1, le=10)  # D-43: outside windows; busy waking hours set 2 in a window
    windows: list[FleetWindow] = []
    scale_down_after_s: int = Field(300, ge=0, le=86_400)

    @model_validator(mode="after")
    def _bounds(self):
        if self.min_active_nodes > self.max_active_nodes:
            raise ValueError("min_active_nodes cannot exceed max_active_nodes")
        return self


class FederationPeer(_Strict):
    """Another network's coordinator, listed by an administrator: its address and its control certificate's
    fingerprint, given by that network's administrator (S8.10, D-38)."""
    name: str = Field(min_length=1, max_length=60, pattern=r"^[A-Za-z0-9_.-]+$")
    url: str = Field(pattern=r"^https://")
    fingerprint: str = Field(min_length=64, max_length=120)


class Federation(_Strict):
    """Federation with other campus networks' coordinators (S8.10). Off while `peers` is empty."""
    name: str = Field("coordinator", min_length=1, max_length=60, pattern=r"^[A-Za-z0-9_.-]+$")
    group_id: str | None = None          # the group whose deployments serve, and whose requests may be forwarded
    peers: list[FederationPeer] = []
    forward_after_s: float = Field(20, ge=0, le=3600)   # forward a request that waited this long here
    serve_share: float = Field(0.5, gt=0, le=1)          # most of a model's slots that peers together may use
    summary_every_s: int = Field(30, ge=5, le=600)


class Recovery(_Strict):
    """A node gone without a word (D-43, docs/design/sudden-departure.md). A reply silent for longer than
    `max(stall_after_s, stall_factor x its deployment's recent p95 gap between tokens)` makes the coordinator probe
    the node through its tunnel; a node that does not answer `probe_tries` probes of `probe_timeout_s` is lost
    at once, about 2 to 3 s in all (Colin, 2026-12-08), unless losing it would cost a long reload (`split_wait_s`)."""
    stall_after_s: float = Field(1.5, ge=0.2, le=60)
    stall_factor: float = Field(5.0, ge=1, le=100)
    probe_timeout_s: float = Field(0.5, ge=0.05, le=10)
    probe_tries: int = Field(2, ge=1, le=5)
    # A split with no other copy (D-51): how long its silent node may take to answer again, as a share of the time the
    # model took to load, and at most this long. Stage connections give up after 47 s, so more than 45 is no use.
    split_wait_s: float = Field(45, ge=0, le=45)
    split_wait_share: float = Field(0.1, ge=0, le=1)
    wait_s: float = Field(1800, ge=0, le=86_400)  # how long a moved reply waits for another copy, or a reload (D-47)
    yield_finish_s: float = Field(300, ge=0, le=86_400)  # replies left on a node whose owner is back (D-47)
    battery_handoff_s: float = Field(15, ge=0, le=20)  # a node leaving for battery keeps serving this long at most


class Updates(_Strict):
    """Pushed updates (D-53, docs/design/updates.md)."""
    release_keys: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9+/]{43}=$")]] = []  # base64 Ed25519 public keys
    soak_min: float = Field(30, ge=0, le=10_080)   # canaries confirmed and healthy this long before everyone
    confirm_min: float = Field(20, ge=1, le=1440)  # a switched node must come back on the version within this
    window: str | None = Field(None, pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]-([01][0-9]|2[0-3]):[0-5][0-9]$")
    llama_builds: str | None = None  # the coordinator's own llama.cpp builds, a folder per backend digest


class Queue(_Strict):
    per_user: int = Field(2, ge=1, le=100)
    total: int = Field(10, ge=1, le=100_000)
    active_generations: int = Field(1, ge=1, le=10_000)
    rate_per_minute: int = Field(30, ge=1, le=10_000)       # S8.1: requests a user may submit per minute
    daily_output_tokens: int = Field(0, ge=0)               # S8.1: output tokens a user may use per UTC day; 0 = none
    wait_deadline_s: float = Field(43_200, gt=0)
    active_deadline_s: float = Field(43_200, gt=0)
    max_context_tokens: int = Field(32_768, ge=512, le=1_048_576)  # D-47
    max_output_tokens: int = Field(16_384, ge=1, le=32_768)
    default_output_tokens: int = Field(8192, ge=1, le=32_768)


class Priority(_Strict):
    """Levels an administrator gives people so their requests skip ahead (S9.2, D-56), highest first."""
    levels: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(["Superintendent", "General"],
                                                                             max_length=10)

    @field_validator("levels")
    @classmethod
    def _unique(cls, v):
        if len({x.casefold() for x in v}) != len(v):
            raise ValueError("priority levels must have different names")
        return v


class Chat(_Strict):
    """The web chat at /chat/ (S9.3) and its privacy defaults (S9.5, D-26)."""
    group_id: str | None = None          # the group people sign in to; None: the only group
    guests: bool = False                 # chat without signing in; the chat is gone when the person leaves
    guest_idle_min: float = Field(30, ge=1, le=24 * 60)
    guests_per_ip_per_hour: int = Field(20, ge=1, le=10_000)
    history_days: int | None = Field(None, ge=1, le=3650)  # signed-in chats; None: the group's retention_days
    temporary_hours: float = Field(24, gt=0, le=24 * 30)    # a "don't save" chat lasts this long at most


class SiteConfig(_Strict):
    site: Site
    logging: Logging = Logging()
    telemetry: Telemetry = Telemetry()
    idle: Idle = Idle()
    contribution: Contribution = Contribution()
    probes: Probes = Probes()
    clusters: Clusters = Clusters()
    predictor: Predictor = Predictor()
    fleet: Fleet = Fleet()
    queue: Queue = Queue()
    federation: Federation = Federation()
    recovery: Recovery = Recovery()
    updates: Updates = Updates()
    chat: Chat = Chat()
    priority: Priority = Priority()
    model_temperatures: dict[str, Annotated[float, Field(ge=0, le=2)]] = {}  # model name or pattern; others: 0
    # Directory of the file it was loaded from; relative paths (the log file) resolve against it.
    base_dir: str = "."

    def log_file(self) -> str | None:
        if not self.logging.file:
            return None
        p = Path(self.logging.file)
        return str(p if p.is_absolute() else Path(self.base_dir) / p)


class SiteConfigError(ValueError):
    pass


def load(path: str | os.PathLike) -> SiteConfig:
    """Read and validate a site file; raise SiteConfigError with every problem listed."""
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise SiteConfigError(f"cannot read site config {path}: {e}") from None
    if not isinstance(data, dict):
        raise SiteConfigError(f"site config {path} must be a mapping of sections")
    try:
        return SiteConfig(**data, base_dir=str(path.resolve().parent))
    except ValidationError as e:
        problems = "; ".join(f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors())
        raise SiteConfigError(f"site config {path} is invalid: {problems}") from None


def from_env() -> SiteConfig | None:
    path = os.environ.get(ENV)
    return load(path) if path else None
