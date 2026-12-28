//! Pushed updates (D-53, docs/design/updates.md). The installer lays the programs out as
//! `<app>/versions/<version>/`, run by a frozen launcher in `<app>`. This module:
//!
//! - reports the release this agent runs, what it has staged, and versions the launcher went back from;
//! - on an `update` in the heartbeat reply: checks the manifest's Ed25519 signature against the release keys built
//!   into this agent, downloads every file over the pinned connection into `versions/<v>.part/`, checks each size
//!   and SHA-256, renames the folder to `versions/<v>/` and writes `<app>/next` (staged; nothing restarts);
//! - when the reply says `switch`: tells the caller to stop the worker and exit with `SWITCH_EXIT`, so the launcher
//!   starts the staged version;
//! - after the first heartbeat the coordinator accepts: writes `versions/<running>/confirmed` and removes version
//!   folders that are neither current, previous nor staged.
//!
//! A development build (not inside `versions/`) or one built without `IDLEMESH_RELEASE_KEYS` takes no updates.

use serde::Deserialize;
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tracing::{info, warn};

/// The agent's exit code that asks the launcher to start the staged version.
pub const SWITCH_EXIT: i32 = 42;
/// How long to wait before trying a failed download again.
const RETRY: Duration = Duration::from_secs(600);
/// The release public keys this build trusts: base64 Ed25519, comma-separated, fixed when it is built.
const KEYS: Option<&str> = option_env!("IDLEMESH_RELEASE_KEYS");

pub fn platform() -> String {
    format!("{}-{}", std::env::consts::OS, std::env::consts::ARCH)
}

#[derive(Deserialize, Clone, Debug)]
pub struct OfferFile {
    pub name: String,
    pub url: String,
}

/// The `update` part of a heartbeat reply.
#[derive(Deserialize, Clone, Debug)]
pub struct Offer {
    pub version: String,
    pub platform: String,
    pub manifest: String,
    pub signature: String,
    pub files: Vec<OfferFile>,
    #[serde(default)]
    pub older: bool,
    #[serde(default)]
    pub switch: bool,
}

#[derive(Deserialize, Debug)]
struct ManifestFile {
    name: String,
    size: u64,
    sha256: String,
    #[serde(default)]
    executable: bool,
}

#[derive(Deserialize, Debug)]
struct Manifest {
    version: String,
    platform: String,
    #[serde(default)]
    sequence: i64,
    files: Vec<ManifestFile>,
}

/// Where this agent runs: `<app>/versions/<running>/`.
#[derive(Clone, Debug)]
pub struct Layout {
    pub app: PathBuf,
    pub running: String,
}

impl Layout {
    pub fn detect() -> Option<Layout> {
        let exe = std::env::current_exe().ok()?;
        Self::of(&exe)
    }

    fn of(exe: &Path) -> Option<Layout> {
        let vdir = exe.parent()?;
        let versions = vdir.parent()?;
        if versions.file_name()? != "versions" {
            return None;
        }
        Some(Layout { app: versions.parent()?.to_path_buf(), running: vdir.file_name()?.to_str()?.to_string() })
    }

    fn versions(&self) -> PathBuf {
        self.app.join("versions")
    }

    fn read(&self, name: &str) -> Option<String> {
        std::fs::read_to_string(self.app.join(name)).ok().map(|s| s.trim().to_string()).filter(|s| !s.is_empty())
    }

    /// Versions the launcher went back from: never offered to it again.
    fn failed(&self) -> Vec<String> {
        std::fs::read_to_string(self.app.join("failed")).unwrap_or_default().lines()
            .map(|l| l.trim().to_string()).filter(|l| !l.is_empty()).collect()
    }

    fn sequence_of(&self, version: &str) -> Option<i64> {
        let text = std::fs::read_to_string(self.versions().join(version).join("manifest.json")).ok()?;
        serde_json::from_str::<Manifest>(&text).ok().map(|m| m.sequence)
    }
}

#[derive(Default, Clone)]
struct Status {
    staged: Option<String>,
    state: &'static str,
    progress: Option<f64>,
    error: Option<String>,
}

pub struct Updater {
    layout: Option<Layout>,
    keys: Vec<Vec<u8>>,
    status: Arc<Mutex<Status>>,
    busy: Arc<AtomicBool>,
    retry_at: Option<(String, Instant)>,
    confirmed: bool,
}

impl Updater {
    pub fn new() -> Self {
        Self::with(Layout::detect(), KEYS.unwrap_or(""))
    }

    fn with(layout: Option<Layout>, keys: &str) -> Self {
        let keys: Vec<Vec<u8>> = keys.split(',').filter_map(|k| b64decode(k.trim())).filter(|k| k.len() == 32).collect();
        match (&layout, keys.is_empty()) {
            (Some(l), false) => info!(release = %l.running, "pushed updates on: running release {}", l.running),
            (Some(_), true) => warn!(error_code = "UPDATE_FAILED", "this build has no release key: it takes no updates"),
            (None, _) => info!("not an installed release (no versions/ folder): updates off"),
        }
        let staged = layout.as_ref().and_then(|l| l.read("next"));
        let state = if staged.is_some() { "staged" } else { "idle" };
        Updater { layout, keys, status: Arc::new(Mutex::new(Status { staged, state, ..Default::default() })),
                  busy: Arc::new(AtomicBool::new(false)), retry_at: None, confirmed: false }
    }

    pub fn running(&self) -> Option<&str> {
        self.layout.as_ref().map(|l| l.running.as_str())
    }

    /// The heartbeat's `update` field; None for a build that takes no updates.
    pub fn report(&self) -> Option<Value> {
        let l = self.layout.as_ref()?;
        let s = self.status.lock().unwrap().clone();
        let mut v = json!({"release": l.running, "state": s.state, "failed": l.failed()});
        if let Some(x) = s.staged { v["staged"] = json!(x); }
        if let Some(x) = s.progress { v["progress"] = json!(x); }
        if let Some(x) = s.error { v["error"] = json!(x.chars().take(300).collect::<String>()); }
        Some(v)
    }

    /// Follow the reply's `update`. Returns true when the agent should stop its worker and exit with SWITCH_EXIT.
    pub fn offer(&mut self, o: Option<&Offer>, source: &crate::decode::Source) -> bool {
        let (Some(l), Some(o)) = (self.layout.clone(), o) else { return false };
        if self.keys.is_empty() || o.version == l.running || l.failed().contains(&o.version) {
            return false;
        }
        if self.status.lock().unwrap().staged.as_deref() == Some(o.version.as_str()) {
            return o.switch;
        }
        if self.busy.load(Ordering::SeqCst)
            || self.retry_at.as_ref().is_some_and(|(v, at)| v == &o.version && Instant::now() < *at) {
            return false;
        }
        let m = match self.check(&l, o) {
            Ok(m) => m,
            Err(e) => {
                warn!(error_code = "UPDATE_FAILED", version = %o.version, "refusing the update: {e}");
                self.fail(&o.version, e);
                return false;
            }
        };
        self.busy.store(true, Ordering::SeqCst);
        *self.status.lock().unwrap() = Status { staged: None, state: "downloading", progress: Some(0.0), error: None };
        let (status, busy, offer, source) = (self.status.clone(), self.busy.clone(), o.clone(), source.clone());
        self.retry_at = Some((o.version.clone(), Instant::now() + RETRY));
        std::thread::Builder::new().name("update".into()).spawn(move || {
            let r = stage(&l, &offer, &m, &source, &status);
            let mut s = status.lock().unwrap();
            match r {
                Ok(()) => {
                    info!(version = %offer.version, "update staged: waiting for the coordinator's switch");
                    *s = Status { staged: Some(offer.version.clone()), state: "staged", progress: Some(1.0), error: None };
                }
                Err(e) => {
                    warn!(error_code = "UPDATE_FAILED", version = %offer.version, "update download failed: {e}");
                    *s = Status { staged: None, state: "failed", progress: None, error: Some(e) };
                }
            }
            busy.store(false, Ordering::SeqCst);
        }).expect("cannot start the update thread");
        false
    }

    fn fail(&mut self, version: &str, e: String) {
        self.retry_at = Some((version.to_string(), Instant::now() + RETRY));
        let mut s = self.status.lock().unwrap();
        s.state = "failed";
        s.error = Some(e);
    }

    /// Signature, platform, version, file list, and no going back unless the rollout says so.
    fn check(&self, l: &Layout, o: &Offer) -> Result<Manifest, String> {
        let sig = b64decode(o.signature.trim()).ok_or("the signature is not base64")?;
        let good = self.keys.iter().any(|k| {
            ring::signature::UnparsedPublicKey::new(&ring::signature::ED25519, k).verify(o.manifest.as_bytes(), &sig)
                .is_ok()
        });
        if !good {
            return Err("the manifest is not signed by a release key this agent trusts".into());
        }
        let m: Manifest = serde_json::from_str(&o.manifest).map_err(|e| format!("the manifest does not parse: {e}"))?;
        if m.version != o.version || m.platform != platform() || o.platform != m.platform {
            return Err(format!("the manifest is for {} {}, this node is {}", m.platform, m.version, platform()));
        }
        if !valid_version(&m.version) {
            return Err(format!("version {:?} is not allowed", m.version));
        }
        for f in &m.files {
            if !valid_name(&f.name) || !o.files.iter().any(|x| x.name == f.name) {
                return Err(format!("file {:?} is not allowed or not offered", f.name));
            }
        }
        if let Some(seq) = l.sequence_of(&l.running) {
            if m.sequence <= seq && !o.older {
                return Err(format!("release {} is not newer than {} (sequence {} <= {seq})", m.version, l.running,
                                   m.sequence));
            }
        }
        Ok(m)
    }

    /// After a heartbeat the coordinator accepted: this version works. Removes versions no longer needed.
    pub fn confirm(&mut self) {
        if self.confirmed {
            return;
        }
        let Some(l) = self.layout.as_ref() else { return };
        self.confirmed = true;
        let mark = l.versions().join(&l.running).join("confirmed");
        if !mark.exists() {
            if let Err(e) = std::fs::write(&mark, b"") {
                warn!(error_code = "UPDATE_FAILED", "cannot mark this release confirmed: {e}");
                return;
            }
            info!(release = %l.running, "release confirmed");
        }
        let keep: Vec<String> = [Some(l.running.clone()), l.read("current"), l.read("previous"), l.read("next")]
            .into_iter().flatten().collect();
        if let Ok(entries) = std::fs::read_dir(l.versions()) {
            for e in entries.flatten() {
                let name = e.file_name().to_string_lossy().to_string();
                if !keep.contains(&name) && !name.ends_with(".part") && e.path().is_dir() {
                    match std::fs::remove_dir_all(e.path()) {
                        Ok(()) => info!(version = %name, "old release removed"),
                        Err(e) => warn!("cannot remove the old release {name}: {e}"),
                    }
                }
            }
        }
    }
}

/// Download, verify and stage one release.
fn stage(l: &Layout, o: &Offer, m: &Manifest, source: &crate::decode::Source, status: &Arc<Mutex<Status>>)
         -> Result<(), String> {
    let versions = l.versions();
    let part = versions.join(format!("{}.part", m.version));
    std::fs::create_dir_all(&part).map_err(|e| format!("cannot create {}: {e}", part.display()))?;
    let total: u64 = m.files.iter().map(|f| f.size).sum::<u64>().max(1);
    let mut done = 0u64;
    for f in &m.files {
        let url = &o.files.iter().find(|x| x.name == f.name).ok_or("a file is not offered")?.url;
        let path = crate::decode::fetch_verified(&part, source, &f.name, &f.sha256, f.size, url, "update file")?;
        #[cfg(unix)]
        if f.executable {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).map_err(|e| e.to_string())?;
        }
        #[cfg(not(unix))]
        let _ = (&path, f.executable);
        let _ = std::fs::remove_file(part.join(format!("{}.sha256", f.name)));
        done += f.size;
        status.lock().unwrap().progress = Some(done as f64 / total as f64);
    }
    std::fs::write(part.join("manifest.json"), &o.manifest).map_err(|e| e.to_string())?;
    std::fs::write(part.join("manifest.sig"), &o.signature).map_err(|e| e.to_string())?;
    let dest = versions.join(&m.version);
    if dest.exists() {
        std::fs::remove_dir_all(&dest).map_err(|e| format!("cannot replace {}: {e}", dest.display()))?;
    }
    std::fs::rename(&part, &dest).map_err(|e| format!("cannot stage {}: {e}", dest.display()))?;
    let tmp = l.app.join("next.tmp");
    std::fs::write(&tmp, format!("{}\n", m.version)).map_err(|e| e.to_string())?;
    std::fs::rename(&tmp, l.app.join("next")).map_err(|e| e.to_string())?;
    Ok(())
}

fn valid_version(v: &str) -> bool {
    !v.is_empty() && v.len() <= 40 && v.as_bytes()[0].is_ascii_digit()
        && v.chars().all(|c| c.is_ascii_alphanumeric() || c == '.' || c == '-')
}

fn valid_name(n: &str) -> bool {
    !n.is_empty() && n.len() <= 100 && !n.starts_with('.')
        && n.chars().all(|c| c.is_ascii_alphanumeric() || c == '.' || c == '-' || c == '_')
}

/// Standard base64 (with padding), or None.
pub fn b64decode(s: &str) -> Option<Vec<u8>> {
    const T: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let s = s.trim_end_matches('=');
    let (mut out, mut acc, mut bits) = (Vec::with_capacity(s.len() * 3 / 4), 0u32, 0u32);
    for c in s.bytes() {
        let v = T.iter().position(|&t| t == c)? as u32;
        acc = (acc << 6) | v;
        bits += 6;
        if bits >= 8 {
            bits -= 8;
            out.push((acc >> bits) as u8);
            acc &= (1 << bits) - 1;
        }
    }
    Some(out)
}

/// The backend digest of the llama.cpp beside `worker_bin`, read from `llama-server --version` (S10.6): the build
/// itself, not a label written at enrollment. v0.9.0 (commit cd959ba) keeps the name the fleet has always used.
pub fn llama_digest(worker_bin: &Path) -> Option<String> {
    let server = crate::decode::tool_beside(worker_bin, "llama-server")?;
    let out = std::process::Command::new(server).arg("--version").output().ok()?;
    let text = format!("{}{}", String::from_utf8_lossy(&out.stdout), String::from_utf8_lossy(&out.stderr));
    digest_from_version(&text)
}

fn digest_from_version(text: &str) -> Option<String> {
    let at = text.find("commit ")? + "commit ".len();
    let commit: String = text[at..].chars().take_while(|c| c.is_ascii_hexdigit()).collect();
    if commit.len() < 7 {
        return None;
    }
    // Seven characters, whatever length this build printed: the coordinator names releases the same way.
    let commit = &commit[..7];
    Some(if commit == "cd959ba" { "llama.cpp-v0.9.0".into() } else { format!("llama.cpp-{commit}") })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn base64_round_trips_known_values() {
        assert_eq!(b64decode("aGVsbG8=").unwrap(), b"hello");
        assert_eq!(b64decode("aGVsbG8hIQ==").unwrap(), b"hello!!");
        assert_eq!(b64decode("").unwrap(), b"");
        assert!(b64decode("not base64!").is_none());
    }

    #[test]
    fn the_layout_is_found_only_inside_versions() {
        let l = Layout::of(Path::new("/home/u/.local/share/idlemesh/app/versions/2026.12.28-1/idlemesh-agent")).unwrap();
        assert_eq!(l.running, "2026.12.28-1");
        assert!(l.app.ends_with("idlemesh/app"));
        assert!(Layout::of(Path::new("/home/u/idlemesh/target/release/idlemesh-agent")).is_none());
    }

    #[test]
    fn the_digest_is_read_from_the_build() {
        assert_eq!(digest_from_version("version: 1.2.0-dev (build 1651, commit 5f7397193)\nbuilt with GNU"),
                   Some("llama.cpp-5f73971".into()));
        assert_eq!(digest_from_version("version: 0.9.0-dev (build 1, commit cd959ba)"), Some("llama.cpp-v0.9.0".into()));
        assert_eq!(digest_from_version("no version here"), None);
    }

    #[test]
    fn names_and_versions_are_checked() {
        assert!(valid_version("2026.12.28-1") && !valid_version("../x") && !valid_version("v1"));
        assert!(valid_name("ggml-rpc-server") && valid_name("libggml.so.1") && !valid_name("../x")
                && !valid_name(".hidden") && !valid_name("a/b"));
    }

    fn signed(key: &ring::signature::Ed25519KeyPair, manifest: &str) -> String {
        const T: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
        let sig = key.sign(manifest.as_bytes());
        let b = sig.as_ref();
        let mut s = String::new();
        for c in b.chunks(3) {
            let n = (c[0] as u32) << 16 | (*c.get(1).unwrap_or(&0) as u32) << 8 | *c.get(2).unwrap_or(&0) as u32;
            for i in 0..4 {
                s.push(if i <= c.len() { T[(n >> (18 - 6 * i) & 63) as usize] as char } else { '=' });
            }
        }
        s
    }

    fn keypair() -> (ring::signature::Ed25519KeyPair, String) {
        use ring::signature::KeyPair;
        let rng = ring::rand::SystemRandom::new();
        let pkcs8 = ring::signature::Ed25519KeyPair::generate_pkcs8(&rng).unwrap();
        let kp = ring::signature::Ed25519KeyPair::from_pkcs8(pkcs8.as_ref()).unwrap();
        let public = kp.public_key().as_ref().to_vec();
        const T: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
        let mut s = String::new();
        for c in public.chunks(3) {
            let n = (c[0] as u32) << 16 | (*c.get(1).unwrap_or(&0) as u32) << 8 | *c.get(2).unwrap_or(&0) as u32;
            for i in 0..4 {
                s.push(if i <= c.len() { T[(n >> (18 - 6 * i) & 63) as usize] as char } else { '=' });
            }
        }
        (kp, s)
    }

    fn offer(manifest: &str, signature: String, version: &str) -> Offer {
        Offer { version: version.into(), platform: platform(), manifest: manifest.into(), signature,
                files: vec![OfferFile { name: "idlemesh-agent".into(), url: "/x".into() }], older: false, switch: false }
    }

    #[test]
    fn only_a_manifest_signed_by_a_built_in_key_for_this_platform_and_newer_passes() {
        let dir = std::env::temp_dir().join(format!("im-update-{}", std::process::id()));
        let l = Layout { app: dir.clone(), running: "2026.12.28-1".into() };
        std::fs::create_dir_all(dir.join("versions/2026.12.28-1")).unwrap();
        std::fs::write(dir.join("versions/2026.12.28-1/manifest.json"),
                       r#"{"version":"2026.12.28-1","platform":"x","sequence":5,"files":[]}"#).unwrap();
        let (kp, public) = keypair();
        let (other, _) = keypair();
        let u = Updater::with(Some(l.clone()), &public);
        let m = |v: &str, p: &str, seq: i64| format!(
            r#"{{"version":"{v}","platform":"{p}","sequence":{seq},"files":[{{"name":"idlemesh-agent","size":1,"sha256":"00"}}]}}"#);
        let good = m("2026.12.29-1", &platform(), 6);
        assert!(u.check(&l, &offer(&good, signed(&kp, &good), "2026.12.29-1")).is_ok());
        assert!(u.check(&l, &offer(&good, signed(&other, &good), "2026.12.29-1")).unwrap_err().contains("not signed"));
        let tampered = good.replace("\"size\":1", "\"size\":2");
        assert!(u.check(&l, &offer(&tampered, signed(&kp, &good), "2026.12.29-1")).is_err());
        let elsewhere = m("2026.12.29-1", "plan9-mips", 6);
        assert!(u.check(&l, &offer(&elsewhere, signed(&kp, &elsewhere), "2026.12.29-1")).unwrap_err().contains("this node"));
        let older = m("2026.12.27-1", &platform(), 4);
        assert!(u.check(&l, &offer(&older, signed(&kp, &older), "2026.12.27-1")).unwrap_err().contains("not newer"));
        let mut allowed = offer(&older, signed(&kp, &older), "2026.12.27-1");
        allowed.older = true;
        assert!(u.check(&l, &allowed).is_ok());
        let _ = std::fs::remove_dir_all(&dir);
    }
}
