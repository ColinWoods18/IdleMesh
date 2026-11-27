//! Throttle the worker while it runs (S7.8, D-12): duty cycling and a run-time core limit.
//!
//! llama.cpp has no run-time control for either (`-t` is read at start by rpc-server and llama-server, and
//! neither can pause between decode steps), so the agent does it from outside, with no patch:
//!
//! - **Duty cycling.** Below `DUTY_BELOW`, a thread suspends and resumes the worker process, so it runs for a
//!   share of each period equal to the contribution level (at least `MIN_DUTY`). A suspended process issues
//!   no CPU work and launches no GPU kernels, so CPU and GPU use both fall to about that share, and a
//!   request still makes progress. Each running slice lasts at least `MIN_ON` (Windows timers tick every
//!   15.6 ms), so the period grows at low levels, up to `MAX_PERIOD`.
//! - **Cores.** The worker's CPU affinity follows the level (Windows, Linux), so it competes for fewer cores
//!   than it started with. macOS has no affinity API; duty cycling still applies there.
//!
//! Windows suspends each thread (SuspendThread); Unix sends SIGSTOP and SIGCONT. The worker is always resumed
//! when throttling ends, when the worker changes, and when the throttle is dropped.

use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::Arc;
use std::time::Duration;
use tracing::{debug, info};

/// Levels at or above this run the worker without pauses (priority and cores still follow the level).
pub const DUTY_BELOW: f64 = 0.5;
pub const MIN_DUTY: f64 = 0.02;
const MIN_ON: Duration = Duration::from_millis(20);
const MIN_PERIOD: Duration = Duration::from_millis(100);
const MAX_PERIOD: Duration = Duration::from_millis(1000);

/// The share of time the worker may run at `level`: 1 at or above `DUTY_BELOW`, otherwise the level itself, but
/// never below `MIN_DUTY` (a request keeps progressing while the node yields).
pub fn duty_for(level: f64) -> f64 {
    if level >= DUTY_BELOW {
        1.0
    } else {
        level.max(MIN_DUTY)
    }
}

/// One period's (running, paused) slices for a duty below 1.
pub fn slices(duty: f64) -> (Duration, Duration) {
    let period = MIN_ON.div_f64(duty.clamp(MIN_DUTY, 1.0)).clamp(MIN_PERIOD, MAX_PERIOD);
    let on = period.mul_f64(duty).max(MIN_ON.min(period));
    (on, period.saturating_sub(on))
}

pub struct Throttle {
    pid: Arc<AtomicU32>,
    duty_permille: Arc<AtomicU32>,
    stop: Arc<AtomicBool>,
    thread: Option<std::thread::JoinHandle<()>>,
}

impl Throttle {
    pub fn start() -> Self {
        let (pid, duty, stop) = (Arc::new(AtomicU32::new(0)), Arc::new(AtomicU32::new(1000)),
                                 Arc::new(AtomicBool::new(false)));
        let (p, d, s) = (pid.clone(), duty.clone(), stop.clone());
        let thread = std::thread::Builder::new().name("worker-throttle".into())
            .spawn(move || run(&p, &d, &s)).expect("cannot start the throttle thread");
        Throttle { pid, duty_permille: duty, stop, thread: Some(thread) }
    }

    /// Throttle process `pid` (None: no worker) to `duty` (1: not throttled).
    pub fn set(&self, pid: Option<u32>, duty: f64) {
        self.pid.store(pid.unwrap_or(0), Ordering::SeqCst);
        self.duty_permille.store((duty.clamp(0.0, 1.0) * 1000.0).round() as u32, Ordering::SeqCst);
    }
}

impl Drop for Throttle {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}

fn run(pid: &AtomicU32, duty: &AtomicU32, stop: &AtomicBool) {
    let mut paused: Option<u32> = None; // a process this thread has suspended and must resume
    let mut throttled: Option<u32> = None;
    while !stop.load(Ordering::SeqCst) {
        let (p, d) = (pid.load(Ordering::SeqCst), duty.load(Ordering::SeqCst));
        if let Some(old) = paused.take() {
            let _ = resume(old);
        }
        if p == 0 || d >= 1000 {
            if throttled.take().is_some() {
                info!("worker throttle off");
            }
            std::thread::sleep(Duration::from_millis(50));
            continue;
        }
        if throttled != Some(p) {
            info!(duty = d as f64 / 1000.0, "worker throttle on: running {:.0}% of the time", d as f64 / 10.0);
            throttled = Some(p);
        }
        let duty_now = d as f64 / 1000.0;
        let (on, _) = slices(duty_now);
        let started = std::time::Instant::now();
        std::thread::sleep(on);
        if stop.load(Ordering::SeqCst) || pid.load(Ordering::SeqCst) != p {
            continue;
        }
        match suspend(p) {
            Ok(()) => paused = Some(p),
            Err(e) => debug!("cannot pause the worker: {e}"),
        }
        // Size the pause from how long the worker really ran (a sleep overruns by up to a timer tick, and
        // suspending takes time), so the share stays at the duty whatever the timer resolution.
        let ran = started.elapsed();
        std::thread::sleep(ran.mul_f64(1.0 / duty_now - 1.0).min(MAX_PERIOD * 4));
    }
    if let Some(old) = paused {
        let _ = resume(old);
    }
}

#[cfg(unix)]
fn suspend(pid: u32) -> Result<(), String> {
    signal(pid, libc::SIGSTOP)
}

#[cfg(unix)]
fn resume(pid: u32) -> Result<(), String> {
    signal(pid, libc::SIGCONT)
}

#[cfg(unix)]
fn signal(pid: u32, sig: libc::c_int) -> Result<(), String> {
    // SAFETY: kill only sends a signal to the given process id.
    if unsafe { libc::kill(pid as libc::pid_t, sig) } == 0 {
        Ok(())
    } else {
        Err(std::io::Error::last_os_error().to_string())
    }
}

#[cfg(windows)]
fn suspend(pid: u32) -> Result<(), String> {
    win::each_thread(pid, true)
}

#[cfg(windows)]
fn resume(pid: u32) -> Result<(), String> {
    win::each_thread(pid, false)
}

/// Limit process `pid` to `cores` logical CPUs (the highest-numbered, leaving CPU 0 to the owner's work first).
pub fn limit_cores(pid: u32, cores: usize) -> Result<(), String> {
    let total = std::thread::available_parallelism().map_or(1, |n| n.get());
    let cores = cores.clamp(1, total);
    platform_limit(pid, (total - cores..total).collect())
}

#[cfg(windows)]
fn platform_limit(pid: u32, cpus: Vec<usize>) -> Result<(), String> {
    win::affinity(pid, cpus.iter().filter(|&&c| c < usize::BITS as usize).fold(0usize, |m, &c| m | (1 << c)))
}

#[cfg(target_os = "linux")]
fn platform_limit(pid: u32, cpus: Vec<usize>) -> Result<(), String> {
    // SAFETY: cpu_set_t is plain data; CPU_ZERO/CPU_SET only write inside it.
    let mut set: libc::cpu_set_t = unsafe { std::mem::zeroed() };
    for c in cpus {
        unsafe { libc::CPU_SET(c, &mut set) };
    }
    // Every thread of the worker: affinity is per thread on Linux.
    let tasks = std::fs::read_dir(format!("/proc/{pid}/task")).map_err(|e| e.to_string())?;
    for t in tasks.flatten() {
        if let Ok(tid) = t.file_name().to_string_lossy().parse::<libc::pid_t>() {
            // SAFETY: sched_setaffinity reads `set`, which lives for the call.
            unsafe { libc::sched_setaffinity(tid, std::mem::size_of::<libc::cpu_set_t>(), &set) };
        }
    }
    Ok(())
}

#[cfg(all(unix, not(target_os = "linux")))]
fn platform_limit(_pid: u32, _cpus: Vec<usize>) -> Result<(), String> {
    Err("this OS has no CPU affinity control; duty cycling still applies".into())
}

#[cfg(windows)]
mod win {
    use windows_sys::Win32::Foundation::{CloseHandle, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, Thread32First, Thread32Next, TH32CS_SNAPTHREAD, THREADENTRY32,
    };
    use windows_sys::Win32::System::Threading::{
        OpenProcess, OpenThread, ResumeThread, SetProcessAffinityMask, SuspendThread, PROCESS_QUERY_LIMITED_INFORMATION,
        PROCESS_SET_INFORMATION, THREAD_SUSPEND_RESUME,
    };

    /// Suspend or resume every thread of `pid`.
    pub fn each_thread(pid: u32, suspend: bool) -> Result<(), String> {
        // SAFETY: the snapshot handle is closed below; THREADENTRY32 is plain data with its size set.
        unsafe {
            let snap = CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0);
            if snap == INVALID_HANDLE_VALUE {
                return Err(std::io::Error::last_os_error().to_string());
            }
            let mut e: THREADENTRY32 = std::mem::zeroed();
            e.dwSize = std::mem::size_of::<THREADENTRY32>() as u32;
            let mut ok = Thread32First(snap, &mut e) != 0;
            while ok {
                if e.th32OwnerProcessID == pid {
                    let t = OpenThread(THREAD_SUSPEND_RESUME, 0, e.th32ThreadID);
                    if !t.is_null() {
                        if suspend {
                            SuspendThread(t);
                        } else {
                            ResumeThread(t);
                        }
                        CloseHandle(t);
                    }
                }
                ok = Thread32Next(snap, &mut e) != 0;
            }
            CloseHandle(snap);
        }
        Ok(())
    }

    pub fn affinity(pid: u32, mask: usize) -> Result<(), String> {
        // SAFETY: the process handle is closed after use.
        unsafe {
            let h = OpenProcess(PROCESS_SET_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
            if h.is_null() {
                return Err(std::io::Error::last_os_error().to_string());
            }
            let ok = SetProcessAffinityMask(h, mask) != 0;
            CloseHandle(h);
            if ok { Ok(()) } else { Err(std::io::Error::last_os_error().to_string()) }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn duty_follows_the_level_below_the_threshold() {
        assert_eq!(duty_for(1.0), 1.0);
        assert_eq!(duty_for(0.5), 1.0);
        assert_eq!(duty_for(0.3), 0.3);
        assert_eq!(duty_for(0.02), 0.02);
        assert_eq!(duty_for(0.0), MIN_DUTY); // a request still progresses
    }

    #[test]
    fn running_slices_are_never_shorter_than_a_timer_tick() {
        let (on, off) = slices(0.02);
        assert_eq!((on, on + off), (MIN_ON, MAX_PERIOD.min(Duration::from_millis(1000))));
        let (on, off) = slices(0.3);
        assert!(on >= MIN_ON && on + off == MIN_PERIOD, "{on:?} {off:?}");
        assert!((on.as_secs_f64() / (on + off).as_secs_f64() - 0.3).abs() < 0.01);
    }

    /// Spawns a busy process and checks its CPU use under a 5% duty. Timing-dependent, so run it by hand:
    /// cargo test --release throttle -- --ignored
    #[test]
    #[ignore]
    fn a_busy_process_runs_about_its_duty_share() {
        let mut child = if cfg!(windows) {
            std::process::Command::new("powershell").args(["-NoProfile", "-Command", "while($true){}"]).spawn()
        } else {
            std::process::Command::new("sh").args(["-c", "while :; do :; done"]).spawn()
        }.unwrap();
        let pid = child.id();
        let mut sys = sysinfo::System::new();
        let cpu = |sys: &mut sysinfo::System| {
            sys.refresh_processes(sysinfo::ProcessesToUpdate::Some(&[sysinfo::Pid::from_u32(pid)]), true);
            sys.process(sysinfo::Pid::from_u32(pid)).map_or(0.0, |p| p.cpu_usage())
        };
        std::thread::sleep(Duration::from_secs(2));
        cpu(&mut sys);
        std::thread::sleep(Duration::from_secs(2));
        let free = cpu(&mut sys);
        let t = Throttle::start();
        t.set(Some(pid), 0.05);
        std::thread::sleep(Duration::from_secs(1));
        cpu(&mut sys);
        std::thread::sleep(Duration::from_secs(4));
        let throttled = cpu(&mut sys);
        t.set(Some(pid), 1.0);
        drop(t);
        std::thread::sleep(Duration::from_millis(300));
        cpu(&mut sys);
        std::thread::sleep(Duration::from_secs(2));
        let after = cpu(&mut sys);
        let _ = child.kill();
        let _ = child.wait();
        eprintln!("CPU: free {free:.1}%, at 5% duty {throttled:.1}%, after {after:.1}%");
        assert!(free > 50.0, "the busy loop did not run ({free}%)");
        assert!(throttled < free * 0.15, "throttled {throttled}% against free {free}%");
        assert!(after > free * 0.5, "the process was not resumed ({after}%)");
    }
}
