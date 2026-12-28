//! Keeping a sharing computer from falling asleep by itself (D-49). Only automatic sleep is held off, and only while
//! it is plugged in and its owner has not paused sharing: the screen still blanks and locks, and choosing Sleep or
//! closing the lid still works. It is a request that ends with the agent; no setting of the owner's is changed.

use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};
use tracing::{info, warn};

/// How often to ask again when the program that holds the request has ended (a desktop restart, or none running).
const RETRY: Duration = Duration::from_secs(60);

#[derive(Default)]
pub struct KeepAwake {
    on: bool,
    /// macOS and Linux: the program that holds the request for as long as it runs.
    holder: Option<Child>,
    retry_at: Option<Instant>,
    warned: bool,
}

impl KeepAwake {
    /// Call regularly, always from the same thread (Windows ties the request to it).
    pub fn set(&mut self, on: bool) {
        if on != self.on {
            self.on = on;
            info!(keep_awake = on, "automatic sleep is {}", if on { "held off" } else { "allowed" });
            if cfg!(windows) {
                request(on);
            } else if !on {
                self.release();
            }
        }
        if on && !cfg!(windows) {
            self.hold();
        }
    }

    fn hold(&mut self) {
        if let Some(c) = self.holder.as_mut() {
            match c.try_wait() {
                Ok(None) => return,
                ended => {
                    self.holder = None;
                    self.retry_at = Some(Instant::now() + RETRY);
                    self.warn(&format!("the program holding off sleep ended ({ended:?})"));
                }
            }
        }
        if self.retry_at.is_some_and(|t| Instant::now() < t) {
            return;
        }
        match holder_command().spawn() {
            Ok(c) => self.holder = Some(c),
            Err(e) => {
                self.retry_at = Some(Instant::now() + RETRY);
                self.warn(&format!("cannot hold off sleep: {e}"));
            }
        }
    }

    fn warn(&mut self, message: &str) {
        if !std::mem::replace(&mut self.warned, true) {
            warn!(error_code = "KEEP_AWAKE_FAILED", "{message}; this computer may fall asleep");
        }
    }

    fn release(&mut self) {
        if let Some(mut c) = self.holder.take() {
            #[cfg(unix)]
            // SAFETY: kill only sends a signal, to the group this struct started and has not yet waited for.
            unsafe {
                libc::kill(-(c.id() as libc::pid_t), libc::SIGTERM);
            }
            let _ = c.kill();
            let _ = c.wait();
        }
        self.retry_at = None;
    }
}

impl Drop for KeepAwake {
    fn drop(&mut self) {
        self.release();
    }
}

#[cfg(windows)]
fn request(on: bool) {
    use windows_sys::Win32::System::Power::{SetThreadExecutionState, ES_CONTINUOUS, ES_SYSTEM_REQUIRED};
    // SAFETY: sets this thread's power request; it ends with the thread.
    if unsafe { SetThreadExecutionState(if on { ES_CONTINUOUS | ES_SYSTEM_REQUIRED } else { ES_CONTINUOUS }) } == 0 {
        warn!(error_code = "KEEP_AWAKE_FAILED", "Windows refused to hold off sleep; this computer may fall asleep");
    }
}

#[cfg(not(windows))]
fn request(_on: bool) {}

/// Only programs every Mac or Linux desktop has. Each ends when the agent does.
fn holder_command() -> Command {
    let me = std::process::id().to_string();
    let mut cmd;
    if cfg!(target_os = "macos") {
        cmd = Command::new("/usr/bin/caffeinate");
        cmd.args(["-i", "-w", &me]);
    } else if std::path::Path::new("/usr/bin/gnome-session-inhibit").exists() {
        // GNOME's own automatic sleep heeds this one. The same request to logind would also refuse the owner's Sleep.
        cmd = Command::new("/usr/bin/gnome-session-inhibit");
        cmd.args(["--app-id", "IdleMesh", "--reason", "Sharing this computer", "--inhibit", "suspend", "--inhibit-only"]);
    } else {
        cmd = Command::new("systemd-inhibit");
        cmd.args(["--what=idle", "--who=IdleMesh", "--why=Sharing this computer", "--mode=block",
                  "tail", "-f", "/dev/null", "--pid", &me]);
    }
    cmd.stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
    #[cfg(target_os = "linux")]
    {
        use std::os::unix::process::CommandExt;
        // SAFETY: prctl is async-signal-safe and only touches the child between fork and exec.
        unsafe {
            cmd.pre_exec(|| {
                libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGTERM);
                Ok(())
            });
        }
    }
    cmd
}

/// Plugged in, and the owner has not paused sharing.
pub fn wanted(power: crate::policy::Power, owner_paused: bool) -> bool {
    power == crate::policy::Power::Ac && !owner_paused
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::policy::Power;

    #[test]
    fn only_when_plugged_in_and_sharing() {
        assert!(wanted(Power::Ac, false));
        assert!(!wanted(Power::Ac, true));
        assert!(!wanted(Power::Battery(Some(90.0)), false));
        assert!(!wanted(Power::Unknown, false)); // may be a laptop on battery
    }

    #[test]
    fn it_can_be_turned_on_and_off_again() {
        let mut k = KeepAwake::default();
        k.set(true);
        k.set(true);
        k.set(false);
        assert!(!k.on && k.holder.is_none());
    }
}
