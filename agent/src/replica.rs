//! Whole-model replicas (S7.1, D-05, D-31; docs/design/replica-serving.md).
//!
//! A replica assignment in the heartbeat reply names a model the coordinator serves. The agent downloads the
//! whole file once, on its own thread, over the pinned control channel, and keeps it in `<cache>/models/`
//! after checking its size and SHA-256 (the same check as the decode-probe model). When the file is ready the
//! worker switches to llama-server on its usual loopback port, so the tunnel and every owner control apply
//! unchanged. When the assignment goes away the worker goes back to rpc-server.

use crate::decode::{fetch_verified, Source};
use crate::worker::{Mode, ReplicaRun};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use tracing::{info, warn};

/// The `replica` block of a heartbeat assignment.
#[derive(Clone, Debug, PartialEq, serde::Deserialize)]
pub struct Spec {
    pub deployment_id: String,
    pub model: String,
    pub file: String,
    pub sha256: String,
    pub nbytes: u64,
    /// Path on the coordinator, fetched with the device token.
    pub url: String,
    pub api_key: String,
    #[serde(default = "default_ctx")]
    pub ctx: u32,
    #[serde(default = "default_slots")]
    pub slots: u32,
}

fn default_ctx() -> u32 {
    4096
}

fn default_slots() -> u32 {
    1
}

#[derive(Clone, Debug, PartialEq)]
enum Fetch {
    Running,
    Ready(PathBuf),
    Failed(String),
}

pub struct Replicas {
    server_bin: Option<PathBuf>,
    dir: PathBuf,
    source: Arc<Source>,
    current: Option<Spec>,
    fetch: Arc<Mutex<Option<(String, Fetch)>>>,
}

impl Replicas {
    /// `server_bin` is llama-server beside the worker binary, if the node has one.
    pub fn new(server_bin: Option<PathBuf>, cache: &Path, source: Source) -> Self {
        Replicas { server_bin, dir: cache.join("models"), source: Arc::new(source), current: None,
                   fetch: Arc::new(Mutex::new(None)) }
    }

    /// Whether this node can serve replicas at all (llama-server beside the worker).
    pub fn capable(&self) -> bool {
        self.server_bin.is_some()
    }

    /// Follow the coordinator's assignment: start a download for a new replica, forget a withdrawn one.
    pub fn assign(&mut self, spec: Option<Spec>) {
        if spec == self.current {
            return;
        }
        self.current = spec.clone();
        let Some(spec) = spec else {
            *self.fetch.lock().unwrap() = None;
            return;
        };
        if self.server_bin.is_none() {
            warn!(error_code = "WORKER_START_FAILED", deployment_id = %spec.deployment_id,
                  "replica assigned, but there is no llama-server beside the worker binary");
            *self.fetch.lock().unwrap() = Some((spec.deployment_id.clone(),
                                                Fetch::Failed("no llama-server beside the worker binary".into())));
            return;
        }
        info!(deployment_id = %spec.deployment_id, model = %spec.model, "replica assigned: {}", spec.model);
        *self.fetch.lock().unwrap() = Some((spec.deployment_id.clone(), Fetch::Running));
        let (dir, source, slot) = (self.dir.clone(), self.source.clone(), self.fetch.clone());
        std::thread::Builder::new().name("replica-fetch".into()).spawn(move || {
            let out = match fetch_verified(&dir, &source, &spec.file, &spec.sha256, spec.nbytes, &spec.url,
                                           "replica model") {
                Ok(p) => {
                    info!(deployment_id = %spec.deployment_id, "replica model ready: {}", p.display());
                    Fetch::Ready(p)
                }
                Err(e) => {
                    warn!(error_code = "PREFETCH_FAILED", deployment_id = %spec.deployment_id,
                          "replica model unavailable: {e}");
                    Fetch::Failed(e)
                }
            };
            let mut s = slot.lock().unwrap();
            if s.as_ref().is_some_and(|(d, _)| *d == spec.deployment_id) { // still the current assignment
                *s = Some((spec.deployment_id, out));
            }
        }).expect("cannot start the replica download thread");
    }

    /// The worker mode the assignment calls for now: the replica once its model is ready, otherwise rpc-server.
    pub fn mode(&self) -> Mode {
        let (Some(spec), Some(bin)) = (&self.current, &self.server_bin) else { return Mode::Rpc };
        match self.fetch.lock().unwrap().as_ref() {
            Some((d, Fetch::Ready(model))) if *d == spec.deployment_id => Mode::Replica(ReplicaRun {
                deployment_id: spec.deployment_id.clone(), server_bin: bin.clone(), model: model.clone(),
                api_key: spec.api_key.clone(), ctx: spec.ctx, slots: spec.slots }),
            _ => Mode::Rpc,
        }
    }

    /// For the heartbeat: the assigned replica's download state.
    pub fn status(&self) -> Option<serde_json::Value> {
        let spec = self.current.as_ref()?;
        let state = self.fetch.lock().unwrap().clone().filter(|(d, _)| *d == spec.deployment_id).map(|(_, f)| f);
        let (name, error) = match state {
            Some(Fetch::Running) | None => ("fetching", None),
            Some(Fetch::Ready(_)) => ("ready", None),
            Some(Fetch::Failed(e)) => ("failed", Some(e.chars().take(200).collect::<String>())),
        };
        Some(serde_json::json!({"deployment_id": spec.deployment_id, "state": name, "error": error}))
    }
}

/// Read the `replica` block of an assignment, if it has one.
pub fn spec_of(assignment: Option<&serde_json::Value>) -> Option<Spec> {
    let a = assignment?;
    if a.get("route").and_then(|r| r.as_str()) != Some("replica") {
        return None;
    }
    match serde_json::from_value::<Spec>(a.get("replica")?.clone()) {
        Ok(s) => Some(s),
        Err(e) => {
            warn!(error_code = "CONFIG_INVALID", "the coordinator sent an invalid replica assignment: {e}");
            None
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn source() -> Source {
        Source { coordinator: "https://127.0.0.1:1".into(), device_token: "t".into(), fingerprint: None }
    }

    fn spec(dep: &str, sha: &str) -> serde_json::Value {
        serde_json::json!({"deployment_id": dep, "model": "m", "file": "m.gguf", "sha256": sha, "nbytes": 3,
                           "url": "/api/v1/devices/d/replica-model", "api_key": "k"})
    }

    #[test]
    fn only_replica_assignments_are_read() {
        assert!(spec_of(Some(&serde_json::json!({"deployment_id": "d", "layers": [0, 4]}))).is_none());
        let a = serde_json::json!({"deployment_id": "d", "route": "replica", "replica": spec("d", "x")});
        let s = spec_of(Some(&a)).unwrap();
        assert_eq!((s.ctx, s.slots, s.api_key.as_str()), (4096, 1, "k"));
        assert!(spec_of(Some(&serde_json::json!({"route": "replica", "replica": {"x": 1}}))).is_none());
    }

    #[test]
    fn a_cached_model_switches_the_worker_to_the_replica_and_back() {
        let cache = std::env::temp_dir().join(format!("idlemesh-replica-{}", std::process::id()));
        std::fs::create_dir_all(cache.join("models")).unwrap();
        std::fs::write(cache.join("models/m.gguf"), b"abc").unwrap();
        let sha = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad";
        std::fs::write(cache.join("models/m.gguf.sha256"), sha).unwrap();
        let mut r = Replicas::new(Some(PathBuf::from("llama-server")), &cache, source());
        assert_eq!(r.mode(), Mode::Rpc);
        r.assign(spec_of(Some(&serde_json::json!({"route": "replica", "replica": spec("d1", sha)}))));
        for _ in 0..100 {
            if matches!(r.mode(), Mode::Replica(_)) {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        let Mode::Replica(run) = r.mode() else { panic!("still {:?}", r.status()) };
        assert_eq!((run.deployment_id.as_str(), run.model), ("d1", cache.join("models/m.gguf")));
        assert_eq!(r.status().unwrap()["state"], "ready");
        r.assign(None);
        assert_eq!(r.mode(), Mode::Rpc);
        assert!(r.status().is_none());
    }

    #[test]
    fn a_failed_download_is_reported_and_keeps_rpc_mode() {
        let cache = std::env::temp_dir().join(format!("idlemesh-replica-fail-{}", std::process::id()));
        let mut r = Replicas::new(Some(PathBuf::from("llama-server")), &cache, source());
        r.assign(spec_of(Some(&serde_json::json!({"route": "replica", "replica": spec("d2", &"0".repeat(64))}))));
        for _ in 0..200 {
            if r.status().unwrap()["state"] == "failed" {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(25));
        }
        assert_eq!(r.status().unwrap()["state"], "failed");
        assert_eq!(r.mode(), Mode::Rpc);
        let mut none = Replicas::new(None, &cache, source());
        none.assign(spec_of(Some(&serde_json::json!({"route": "replica", "replica": spec("d3", "x")}))));
        assert!(none.status().unwrap()["error"].as_str().unwrap().contains("no llama-server"));
    }
}
