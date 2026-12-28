//! Keeping the agent going: `IdleMesh.exe --run` is hidden, starts the agent, restarts it if it fails, and stops it
//! cleanly when asked. One per install (a named mutex); a named event asks it to stop.
//!
//! This is the launcher's part of pushed updates (D-53, docs/design/updates.md), and never changes after install:
//! it runs the agent of `app\versions\<current>`, starts a staged version when the agent exits with SWITCH, and goes
//! back to the previous version when a new one fails 3 times in 10 minutes before it is confirmed.

use crate::sys;
use serde::{Deserialize, Serialize};
use std::os::windows::io::AsRawHandle;
use std::os::windows::process::CommandExt;
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};
use windows_sys::Win32::Foundation::*;
use windows_sys::Win32::Storage::FileSystem::SYNCHRONIZE;
use windows_sys::Win32::System::Console::*;
use windows_sys::Win32::System::JobObjects::*;
use windows_sys::Win32::System::Threading::*;

const REVOKED: i32 = 2; // the agent's exit code when the coordinator has removed this computer
const SWITCH: i32 = 42; // the agent's exit code that asks for the staged version
const FAILS: usize = 3; // a new version that stops this often...
const FAIL_WINDOW: Duration = Duration::from_secs(600); // ...this quickly, before it is confirmed, is put back

#[derive(Deserialize, Serialize)]
pub struct Settings {
    pub node_address: String,
    pub threads: usize,
}

pub fn settings_file() -> std::path::PathBuf {
    sys::data().join("settings.json")
}

/// The agent's error output: its reason, when it cannot start.
pub fn error_file() -> std::path::PathBuf {
    sys::data().join("agent-error.txt")
}

pub fn is_running() -> bool {
    // SAFETY: opens by name and closes the handle.
    unsafe {
        let h = OpenMutexW(SYNCHRONIZE, 0, sys::object_name("Run").as_ptr());
        if !h.is_null() {
            CloseHandle(h);
        }
        !h.is_null()
    }
}

fn wait_until(running: bool, limit: Duration) -> bool {
    let end = Instant::now() + limit;
    while is_running() != running {
        if Instant::now() >= end {
            return false;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    true
}

pub fn start() -> Result<(), String> {
    if is_running() {
        return Ok(());
    }
    // The runner must not hold on to this program's output: whatever is reading it (a deployment tool) would wait.
    // SAFETY: changes one flag on this process's own standard handles; a missing handle is refused harmlessly.
    unsafe {
        for h in [STD_INPUT_HANDLE, STD_OUTPUT_HANDLE, STD_ERROR_HANDLE] {
            SetHandleInformation(GetStdHandle(h), HANDLE_FLAG_INHERIT, 0);
        }
    }
    Command::new(sys::installed_exe()).arg("--run").current_dir(sys::data())
        .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null())
        .spawn().map_err(|e| format!("Cannot start IdleMesh: {e}"))?;
    if wait_until(true, Duration::from_secs(10)) { Ok(()) } else { Err("IdleMesh did not start.".into()) }
}

pub fn stop() -> Result<(), String> {
    // SAFETY: opens the event by name, sets it and closes the handle.
    unsafe {
        let h = OpenEventW(EVENT_MODIFY_STATE, 0, sys::object_name("Stop").as_ptr());
        if !h.is_null() {
            SetEvent(h);
            CloseHandle(h);
        }
    }
    if wait_until(false, Duration::from_secs(20)) { Ok(()) } else { Err("IdleMesh did not stop.".into()) }
}

fn is_failed(v: &str) -> bool {
    std::fs::read_to_string(sys::app().join("failed")).unwrap_or_default().lines().any(|l| l.trim() == v)
}

/// A staged version becomes current, the current one previous.
fn apply_next() {
    let Some(n) = sys::word("next") else { return };
    let _ = std::fs::remove_file(sys::app().join("next"));
    let c = sys::word("current");
    if c.as_deref() != Some(n.as_str()) && sys::version_dir(&n).join("idlemesh-agent.exe").exists() && !is_failed(&n) {
        if let Some(c) = c {
            let _ = sys::put("previous", &c);
        }
        match sys::put("current", &n) {
            Ok(()) => sys::log(&format!("switched to {n}")),
            Err(e) => sys::log(&format!("cannot switch to {n}: {e}")),
        }
    }
}

/// After the agent stopped abnormally: true when the version was put back, so start again at once.
fn roll_back(fails: &mut Vec<Instant>) -> bool {
    let Some(c) = sys::word("current") else { return false };
    if sys::version_dir(&c).join("confirmed").exists() {
        return false;
    }
    fails.retain(|t| t.elapsed() < FAIL_WINDOW);
    fails.push(Instant::now());
    let Some(p) = sys::word("previous").filter(|p| sys::version_dir(p).join("idlemesh-agent.exe").exists()) else {
        return false;
    };
    if fails.len() < FAILS {
        return false;
    }
    use std::io::Write;
    let marked = std::fs::OpenOptions::new().create(true).append(true).open(sys::app().join("failed"))
        .and_then(|mut f| writeln!(f, "{c}"));
    if marked.is_err() || sys::put("current", &p).is_err() {
        sys::log(&format!("cannot go back from {c} to {p}"));
        return false;
    }
    let _ = std::fs::remove_file(sys::app().join("previous"));
    fails.clear();
    sys::log(&format!("version {c} failed {FAILS} times; back to {p}"));
    true
}

fn spawn_agent() -> Result<Child, String> {
    let text = std::fs::read_to_string(settings_file()).map_err(|e| format!("Cannot read the settings: {e}"))?;
    let s: Settings = serde_json::from_str(&text).map_err(|e| format!("The settings are damaged: {e}"))?;
    let app = sys::current_dir().ok_or("IdleMesh is not installed properly: install it again.")?;
    // The worker's loopback port: the usual one, or any free one if another program has it.
    let port = ["127.0.0.1:50052", "127.0.0.1:0"].iter().find_map(|a| std::net::TcpListener::bind(a).ok())
        .and_then(|l| l.local_addr().ok()).map_or(50052, |a| a.port());
    let err = std::fs::File::create(error_file()).map_err(|e| e.to_string())?;
    Command::new(app.join("idlemesh-agent.exe"))
        .arg("run").arg("--config").arg(sys::data().join("node.yaml"))
        .arg("--worker-bin").arg(app.join("ggml-rpc-server.exe"))
        .args(["--worker-port", &port.to_string(), "--worker-threads", &s.threads.to_string(),
               "--tunnel-dial", &s.node_address, "--accept-license", "apache-2.0"])
        .current_dir(sys::data()).stdin(Stdio::null()).stdout(Stdio::null()).stderr(err)
        .creation_flags(CREATE_NO_WINDOW) // a hidden console, which the agent's own programs share
        .spawn().map_err(|e| format!("Cannot start the agent: {e}"))
}

/// Ctrl-C in the agent's hidden console: it tells the coordinator it is leaving and stops its worker.
fn ask_to_stop(child: &mut Child) {
    // SAFETY: this process has no console of its own; it joins the agent's, ignores the Ctrl-C itself, and leaves.
    unsafe {
        FreeConsole();
        if AttachConsole(child.id()) != 0 {
            SetConsoleCtrlHandler(None, 1);
            if GenerateConsoleCtrlEvent(CTRL_C_EVENT, 0) == 0 {
                sys::log(&format!("cannot signal the agent: {}", std::io::Error::last_os_error()));
            }
            std::thread::sleep(Duration::from_millis(200)); // delivered while this process is still on the console
            FreeConsole();
            SetConsoleCtrlHandler(None, 0);
        } else {
            sys::log(&format!("cannot reach the agent's console: {}", std::io::Error::last_os_error()));
        }
    }
    let end = Instant::now() + Duration::from_secs(8);
    while Instant::now() < end {
        if let Ok(Some(status)) = child.try_wait() {
            return sys::log(&format!("the agent stopped ({status})"));
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    sys::log("the agent did not stop in time; ending it");
    let _ = child.kill();
    let _ = child.wait();
}

pub fn run() -> Result<(), String> {
    // SAFETY: handles created here live until the process ends.
    let (stop, job) = unsafe {
        let mutex = CreateMutexW(std::ptr::null(), 0, sys::object_name("Run").as_ptr());
        if mutex.is_null() {
            return Err(format!("Cannot create the lock: {}", std::io::Error::last_os_error()));
        }
        if GetLastError() == ERROR_ALREADY_EXISTS {
            return Ok(()); // already running
        }
        let stop = CreateEventW(std::ptr::null(), 1, 0, sys::object_name("Stop").as_ptr());
        ResetEvent(stop);
        // Whatever started this may have turned Ctrl-C off, which the agent would inherit and so never hear it.
        SetConsoleCtrlHandler(None, 0);
        // If this process is ended, the agent ends with it.
        let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
        let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        SetInformationJobObject(job, JobObjectExtendedLimitInformation, (&raw const info).cast(),
                                std::mem::size_of_val(&info) as u32);
        (stop, job)
    };
    let mut pause = Duration::from_secs(10);
    let mut fails = Vec::new();
    loop {
        apply_next();
        let started = Instant::now();
        let mut child = spawn_agent()?;
        let handles = [stop, child.as_raw_handle() as HANDLE];
        // SAFETY: both handles are open; `handles` outlives the call.
        let woke = unsafe {
            AssignProcessToJobObject(job, handles[1]);
            WaitForMultipleObjects(2, handles.as_ptr(), 0, INFINITE)
        };
        if woke == WAIT_OBJECT_0 {
            ask_to_stop(&mut child);
            return Ok(());
        }
        let code = child.wait().ok().and_then(|s| s.code());
        sys::log(&format!("the agent ended (exit code {code:?}) after {} s", started.elapsed().as_secs()));
        if code == Some(REVOKED) {
            return Err("this computer was removed from IdleMesh by its administrator".into());
        }
        if code == Some(SWITCH) || (code != Some(0) && roll_back(&mut fails)) {
            pause = Duration::from_secs(10);
            continue;
        }
        if started.elapsed() > Duration::from_secs(600) {
            pause = Duration::from_secs(10);
        }
        // SAFETY: waits for the stop event, or until it is time to try again.
        if unsafe { WaitForSingleObject(stop, pause.as_millis() as u32) } == WAIT_OBJECT_0 {
            return Ok(());
        }
        pause = (pause * 2).min(Duration::from_secs(300));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_staged_version_is_switched_to_and_a_failing_new_one_put_back() {
        let root = std::env::temp_dir().join(format!("idlemesh-runner-{}", std::process::id()));
        std::env::set_var("IDLEMESH_TEST_ROOT", &root); // only this test reads it
        for v in ["A", "B"] {
            std::fs::create_dir_all(sys::version_dir(v)).unwrap();
            std::fs::write(sys::version_dir(v).join("idlemesh-agent.exe"), b"").unwrap();
        }
        sys::put("current", "A").unwrap();
        sys::put("next", "B").unwrap();
        apply_next();
        assert_eq!((sys::word("current").unwrap(), sys::word("previous").unwrap()), ("B".into(), "A".into()));
        assert!(sys::word("next").is_none());
        let mut fails = Vec::new();
        assert!(!roll_back(&mut fails) && !roll_back(&mut fails));
        assert!(roll_back(&mut fails), "the third failure goes back");
        assert_eq!(sys::word("current").unwrap(), "A");
        assert!(sys::word("previous").is_none() && is_failed("B"));
        sys::put("next", "B").unwrap();
        apply_next();
        assert_eq!(sys::word("current").unwrap(), "A", "a failed version is not switched to");
        std::fs::create_dir_all(sys::version_dir("C")).unwrap();
        std::fs::write(sys::version_dir("C").join("idlemesh-agent.exe"), b"").unwrap();
        std::fs::write(sys::version_dir("C").join("confirmed"), b"").unwrap();
        sys::put("next", "C").unwrap();
        apply_next();
        let mut fails = Vec::new();
        assert!((0..5).all(|_| !roll_back(&mut fails)), "a confirmed version stays");
        std::env::remove_var("IDLEMESH_TEST_ROOT");
        let _ = std::fs::remove_dir_all(&root);
    }
}
