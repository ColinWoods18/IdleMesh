//! Installing and removing. Per user, in %LOCALAPPDATA%\IdleMesh. Installing again over an existing install updates
//! the programs and keeps the computer's enrollment.

use crate::runner::{self, Settings};
use crate::{config, sys};
use std::net::{TcpStream, ToSocketAddrs};
use std::os::windows::process::CommandExt;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};
use windows_sys::Win32::System::Threading::CREATE_NO_WINDOW;

include!(concat!(env!("OUT_DIR"), "/payload.rs"));

pub struct Choices {
    pub memory_gb: u32,
    pub at_sign_in: bool,
}

/// Half of this computer's memory, in whole gigabytes.
pub fn standard_gb() -> u32 {
    ((sys::ram_gb() / 2.0) as u32).max(1)
}

/// A quarter.
pub fn light_gb() -> u32 {
    ((sys::ram_gb() / 4.0) as u32).max(1)
}

fn computer_name() -> String {
    std::env::var("COMPUTERNAME").ok().filter(|s| !s.trim().is_empty()).unwrap_or_else(|| "Windows computer".into())
}

/// The launcher in `app`, or a version's control window in `app\versions\<v>` (D-53).
pub fn is_installed_copy() -> bool {
    is_launcher() || {
        let real = |p: &Path| p.canonicalize().ok();
        let here = std::env::current_exe().ok().and_then(|p| real(&p));
        let versions = real(&sys::app().join("versions"));
        here.as_deref().and_then(Path::parent).and_then(Path::parent).is_some_and(|d| Some(d) == versions.as_deref())
    }
}

/// This program is the installed launcher itself.
pub fn is_launcher() -> bool {
    let real = |p: &Path| p.canonicalize().ok();
    std::env::current_exe().ok().and_then(|p| real(&p)).is_some_and(|p| Some(p) == real(&sys::installed_exe()))
}

/// Files of the layout before D-53, when everything was in `app`; and what a hand install starts afresh.
const BEFORE: &[&str] = &["idlemesh-agent.exe", "ggml-rpc-server.exe", "llama-bench.exe", "llama-server.exe",
                          "THIRD-PARTY-NOTICES.txt", "previous", "next", "failed"];

pub fn is_enrolled() -> bool {
    sys::data().join("state.json").exists()
}

fn reach(address: &str) -> Result<(), String> {
    let ok = address.to_socket_addrs().ok().into_iter().flatten()
        .any(|a| TcpStream::connect_timeout(&a, Duration::from_secs(5)).is_ok());
    if ok {
        Ok(())
    } else {
        Err(format!("This computer cannot reach the IdleMesh server ({address}).\n\nCheck that it is connected to the \
                     campus network, then try again."))
    }
}

fn node_config(s: &config::Setup, memory_gb: u32, code: Option<&str>) -> String {
    let mut v = serde_json::json!({ // JSON is valid YAML
        "coordinator": s.coordinator, "coordinator_fingerprint": s.fingerprint, "name": computer_name(),
        "memory_cap_gb": memory_gb, "allow_battery": false, "backend_digest": s.backend_digest,
        "consent": {"idle_data": true, "diagnostics": true},
    });
    if let Some(c) = code {
        v["enrollment_code"] = c.into();
    }
    v.to_string()
}

fn write(path: &Path, bytes: &[u8]) -> Result<(), String> {
    std::fs::write(path, bytes).map_err(|e| format!("Cannot write {}: {e}", path.display()))
}

pub fn install(choices: &Choices) -> Result<(), String> {
    let exe = std::env::current_exe().and_then(std::fs::read).map_err(|e| format!("Cannot read the installer: {e}"))?;
    let (program, setup) = config::split(&exe);
    let setup = setup.ok_or("This installer was not prepared for a server. Ask your administrator for another copy.")?;
    if FILES.is_empty() {
        return Err("This installer was built without its programs.".into());
    }
    if !std::arch::is_x86_feature_detected!("avx2") {
        return Err("This computer's processor is too old for IdleMesh (it has no AVX2).".into());
    }
    reach(setup.coordinator.trim_start_matches("https://"))?;
    reach(&setup.node_address)?;

    runner::stop()?;
    for d in [sys::app(), sys::data()] {
        std::fs::create_dir_all(&d).map_err(|e| format!("Cannot create {}: {e}", d.display()))?;
    }
    sys::log("installing");
    for name in BEFORE {
        let _ = std::fs::remove_file(sys::app().join(name));
    }
    for (name, bytes) in FILES {
        let path = sys::app().join(name);
        if let Some(d) = path.parent() {
            std::fs::create_dir_all(d).map_err(|e| format!("Cannot create {}: {e}", d.display()))?;
        }
        write(&path, bytes)?;
    }
    write(&sys::installed_exe(), program)?; // without the setup code
    let threads = std::thread::available_parallelism().map_or(4, |n| n.get() / 2).clamp(2, 16);
    let settings = Settings { node_address: setup.node_address.clone(), threads };
    write(&runner::settings_file(), serde_json::to_string(&settings).unwrap().as_bytes())?;

    if is_enrolled() {
        runner::start()?;
    } else if let Err(e) = enroll(&setup, choices.memory_gb) {
        sys::log(&format!("enrollment failed: {e}"));
        let _ = runner::stop();
        let _ = std::fs::remove_dir_all(sys::root()); // nothing half-installed
        return Err(e);
    }
    if !sys::testing() {
        register(choices.at_sign_in)?;
    }
    sys::log("installed");
    Ok(())
}

/// Start the agent, which joins with the setup code, and wait until it has.
fn enroll(setup: &config::Setup, memory_gb: u32) -> Result<(), String> {
    let file = sys::data().join("node.yaml");
    write(&file, node_config(setup, memory_gb, Some(&setup.code)).as_bytes())?;
    let _ = std::fs::remove_file(runner::error_file());
    runner::start()?;
    let end = Instant::now() + Duration::from_secs(120); // the agent first measures this computer's memory speed
    while !is_enrolled() {
        let said = std::fs::read_to_string(runner::error_file()).unwrap_or_default();
        if let Some(line) = said.lines().rev().find_map(|l| l.strip_prefix("idlemesh-agent: ")) {
            return Err(explain(line));
        }
        if Instant::now() >= end {
            return Err("The IdleMesh server did not answer in time. Try again in a few minutes.".into());
        }
        std::thread::sleep(Duration::from_millis(250));
    }
    write(&file, node_config(setup, memory_gb, None).as_bytes()) // the code is not kept
}

fn explain(line: &str) -> String {
    if line.contains("enrollment code") {
        "This installer has expired, or has already been used on as many computers as it was made for.\n\nAsk your \
         administrator for a new one.".into()
    } else {
        format!("This computer could not join IdleMesh.\n\n{line}")
    }
}

pub fn starts_at_sign_in() -> bool {
    !sys::testing() && sys::has_value(sys::RUN_KEY, "IdleMesh")
}

pub fn set_sign_in(on: bool) -> Result<(), String> {
    if sys::testing() {
        Ok(())
    } else if on {
        sys::set_string(sys::RUN_KEY, "IdleMesh", &format!("\"{}\" --start", sys::installed_exe().display()))
    } else {
        sys::remove_value(sys::RUN_KEY, "IdleMesh");
        Ok(())
    }
}

/// The Start menu entry, and the entry in Settings > Apps.
fn register(at_sign_in: bool) -> Result<(), String> {
    let exe = sys::installed_exe();
    mslnk::ShellLink::new(&exe).map_err(|e| e.to_string())
        .and_then(|l| l.create_lnk(sys::shortcut()).map_err(|e| e.to_string()))
        .map_err(|e| format!("Cannot add IdleMesh to the Start menu: {e}"))?;
    for (name, value) in [("DisplayName", "IdleMesh".to_string()),
                          ("DisplayVersion", env!("CARGO_PKG_VERSION").to_string()),
                          ("DisplayIcon", exe.display().to_string()),
                          ("InstallLocation", sys::root().display().to_string()),
                          ("UninstallString", format!("\"{}\" --uninstall", exe.display())),
                          ("QuietUninstallString", format!("\"{}\" --uninstall --silent", exe.display()))] {
        sys::set_string(sys::UNINSTALL_KEY, name, &value)?;
    }
    set_sign_in(at_sign_in)
}

static REMOVED: AtomicBool = AtomicBool::new(false);

pub fn uninstall() -> Result<(), String> {
    runner::stop()?;
    if !sys::testing() {
        sys::remove_value(sys::RUN_KEY, "IdleMesh");
        sys::remove_key(sys::UNINSTALL_KEY);
        let _ = std::fs::remove_file(sys::shortcut());
    }
    if sys::data().exists() {
        std::fs::remove_dir_all(sys::data()).map_err(|e| format!("Cannot remove {}: {e}", sys::data().display()))?;
    }
    REMOVED.store(true, Ordering::SeqCst);
    Ok(())
}

/// After an uninstall, last of all: the programs. This one cannot delete itself, so a hidden command does, once this
/// process has ended.
pub fn finish_removal() {
    let root = sys::root();
    if REMOVED.load(Ordering::SeqCst) && root.exists() {
        let _ = std::process::Command::new("cmd")
            .raw_arg(format!("/c ping -n 4 127.0.0.1 >nul & rd /s /q \"{}\"", root.display()))
            .current_dir(std::env::temp_dir()).creation_flags(CREATE_NO_WINDOW).spawn();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_node_config_carries_the_code_only_when_asked() {
        let s = config::Setup { coordinator: "https://c:8765".into(), fingerprint: "ab".into(),
                                node_address: "c:8770".into(), code: "enr_x.secret".into(), backend_digest: "b".into() };
        assert!(node_config(&s, 8, Some(&s.code)).contains("enr_x.secret"));
        let kept = node_config(&s, 8, None);
        assert!(!kept.contains("secret") && kept.contains("\"memory_cap_gb\":8"));
    }

    #[test]
    fn a_shortcut_and_registry_values_can_be_written_and_removed() {
        let lnk = std::env::temp_dir().join(format!("idlemesh-test-{}.lnk", std::process::id()));
        mslnk::ShellLink::new(std::env::current_exe().unwrap()).unwrap().create_lnk(&lnk).unwrap();
        assert!(std::fs::metadata(&lnk).unwrap().len() > 0);
        std::fs::remove_file(&lnk).unwrap();
        let key = format!(r"Software\IdleMesh-test-{}", std::process::id());
        sys::set_string(&key, "a", "x").unwrap();
        sys::set_string(&key, "b", "y").unwrap();
        sys::remove_value(&key, "a");
        assert!(!sys::has_value(&key, "a") && sys::has_value(&key, "b"));
        sys::remove_key(&key);
        assert!(!sys::has_value(&key, "b"));
    }

    #[test]
    fn a_spent_code_is_explained_plainly() {
        let e = explain("enrollment failed (404 Not Found): \"This enrollment code is invalid, expired, or already used.\"");
        assert!(e.contains("expired") && !e.contains("404"));
        assert!(explain("cannot reach coordinator: x").contains("cannot reach coordinator"));
    }
}
