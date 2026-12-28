//! Advance notice from the operating system (D-43 part D, best effort): it is about to shut down, sleep or log
//! the owner off. The run loop tells the coordinator at once (one heartbeat, 1 s timeout) so the replies on this
//! node move before it goes, and stops the worker. Nothing depends on the notice arriving: the coordinator's
//! watchdog notices a silent node in about 2 s anyway (part A).
//!
//! Windows: a hidden window receives `WM_QUERYENDSESSION` (shutdown, restart, log-off) and `WM_POWERBROADCAST`
//! (`PBT_APMSUSPEND`, sleep). Its handler holds the notice for up to [`HOLD`] while the run loop sends the message:
//! Windows waits for the handler, and that is the only moment the agent is sure to get. Elsewhere, SIGTERM (what
//! systemd sends at shutdown) reaches the run loop through its stop flag, which sends the same message.

use std::sync::{Condvar, Mutex};
use std::time::Duration;

/// How long a notice handler waits for the run loop to send its message.
#[cfg_attr(not(windows), allow(dead_code))]
pub const HOLD: Duration = Duration::from_millis(1500);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[cfg_attr(not(windows), allow(dead_code))] // shutdown, sleep and log-off come from the Windows listener
pub enum Notice {
    Shutdown,
    Sleep,
    Logoff,
    /// The agent itself is stopping (Ctrl-C, SIGTERM, a service stop).
    Stopped,
}

impl Notice {
    /// The coordinator's `leaving_for` value.
    pub fn as_str(self) -> &'static str {
        match self {
            Notice::Shutdown => "shutdown",
            Notice::Sleep => "sleep",
            Notice::Logoff => "logoff",
            Notice::Stopped => "stopped",
        }
    }
}

#[derive(Default)]
struct State {
    pending: Option<Notice>,
    /// Bumped each time the run loop has dealt with a notice; a handler waits for it to change.
    handled: u64,
    resumed: bool,
}

/// Where a notice handler and the run loop meet.
#[derive(Default)]
pub struct Board {
    state: Mutex<State>,
    done: Condvar,
}

#[cfg_attr(not(windows), allow(dead_code))] // the notice handlers are Windows-only (and tested everywhere)
impl Board {
    /// From a notice handler: post the notice and wait (up to `hold`) for the run loop to send it. Returns
    /// whether it was sent in time.
    pub fn post_and_wait(&self, n: Notice, hold: Duration) -> bool {
        let mut st = self.state.lock().unwrap();
        st.pending = Some(n);
        let seen = st.handled;
        let (st, timeout) = self.done.wait_timeout_while(st, hold, |s| s.handled == seen).unwrap();
        drop(st);
        !timeout.timed_out()
    }

    /// From the run loop: the notice to act on, if any.
    pub fn take(&self) -> Option<Notice> {
        self.state.lock().unwrap().pending.take()
    }

    /// From the run loop: the notice is dealt with (sent, or the send failed); the handler may return.
    pub fn handled(&self) {
        self.state.lock().unwrap().handled += 1;
        self.done.notify_all();
    }

    /// The machine woke up: the run loop reports at once.
    pub fn post_resumed(&self) {
        self.state.lock().unwrap().resumed = true;
    }

    pub fn take_resumed(&self) -> bool {
        std::mem::take(&mut self.state.lock().unwrap().resumed)
    }
}

pub static BOARD: std::sync::LazyLock<Board> = std::sync::LazyLock::new(Board::default);

/// Start listening for the operating system's notices (Windows; elsewhere nothing to start).
pub fn listen() {
    #[cfg(windows)]
    windows::listen();
}

#[cfg(windows)]
mod windows {
    use super::{Notice, BOARD, HOLD};
    use tracing::{info, warn};
    use windows_sys::Win32::Foundation::{HWND, LPARAM, LRESULT, WPARAM};
    use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DefWindowProcW, DispatchMessageW, GetMessageW, RegisterClassW, TranslateMessage,
        ENDSESSION_LOGOFF, MSG, PBT_APMRESUMEAUTOMATIC, PBT_APMSUSPEND, WM_ENDSESSION, WM_POWERBROADCAST,
        WM_QUERYENDSESSION, WNDCLASSW, WS_OVERLAPPED,
    };

    fn wide(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }

    fn notice(n: Notice) {
        let sent = BOARD.post_and_wait(n, HOLD);
        info!(notice = n.as_str(), sent, "operating system notice: {}", n.as_str());
    }

    unsafe extern "system" fn proc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
        match msg {
            WM_QUERYENDSESSION => {
                // Shutdown, restart or log-off is starting: say so now; returning 1 lets it go ahead.
                notice(if (lparam as u32) & ENDSESSION_LOGOFF != 0 { Notice::Logoff } else { Notice::Shutdown });
                1
            }
            WM_ENDSESSION => 0, // already told at WM_QUERYENDSESSION; a cancelled shutdown recovers by heartbeat
            WM_POWERBROADCAST if wparam as u32 == PBT_APMSUSPEND => {
                notice(Notice::Sleep);
                1
            }
            WM_POWERBROADCAST if wparam as u32 == PBT_APMRESUMEAUTOMATIC => {
                BOARD.post_resumed();
                1
            }
            _ => DefWindowProcW(hwnd, msg, wparam, lparam),
        }
    }

    pub fn listen() {
        let spawned = std::thread::Builder::new().name("os-notice".into()).spawn(|| unsafe {
            let class = wide("IdleMeshAgentNotices");
            let instance = GetModuleHandleW(std::ptr::null());
            let mut wc: WNDCLASSW = std::mem::zeroed();
            wc.lpfnWndProc = Some(proc);
            wc.hInstance = instance;
            wc.lpszClassName = class.as_ptr();
            RegisterClassW(&wc);
            // A hidden top-level window: message-only windows do not get these broadcasts.
            let hwnd = CreateWindowExW(0, class.as_ptr(), class.as_ptr(), WS_OVERLAPPED, 0, 0, 0, 0,
                                       std::ptr::null_mut(), std::ptr::null_mut(), instance, std::ptr::null());
            if hwnd.is_null() {
                warn!("cannot listen for shutdown and sleep notices (no window); the coordinator still notices \
                       a silent node within seconds");
                return;
            }
            let mut msg: MSG = std::mem::zeroed();
            while GetMessageW(&mut msg, std::ptr::null_mut(), 0, 0) > 0 {
                TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        });
        if let Err(e) = spawned {
            warn!("cannot listen for shutdown and sleep notices: {e}");
        }
    }
}

/// Says when this computer has been asleep (Linux and macOS, where nothing announces it): a clock that counts sleep
/// has moved further than one that does not. Setting the time of day changes neither.
pub struct SleepClock {
    asleep: Duration,
}

impl SleepClock {
    pub fn new() -> Self {
        SleepClock { asleep: asleep_so_far() }
    }

    /// Whether it slept since the last call.
    pub fn slept(&mut self) -> bool {
        self.update(asleep_so_far())
    }

    fn update(&mut self, now: Duration) -> bool {
        let before = std::mem::replace(&mut self.asleep, now);
        now.saturating_sub(before) > Duration::from_secs(2)
    }
}

#[cfg(unix)]
fn asleep_so_far() -> Duration {
    #[cfg(target_os = "linux")]
    let (all, awake) = (libc::CLOCK_BOOTTIME, libc::CLOCK_MONOTONIC);
    #[cfg(target_os = "macos")]
    let (all, awake) = (libc::CLOCK_MONOTONIC_RAW, libc::CLOCK_UPTIME_RAW);
    let read = |clock| {
        // SAFETY: timespec is plain data; the call fills it in.
        let mut t: libc::timespec = unsafe { std::mem::zeroed() };
        unsafe { libc::clock_gettime(clock, &mut t) };
        Duration::new(t.tv_sec.max(0) as u64, t.tv_nsec.clamp(0, 999_999_999) as u32)
    };
    let awake = read(awake); // first, so the difference is never negative
    read(all).saturating_sub(awake)
}

#[cfg(not(unix))]
fn asleep_so_far() -> Duration {
    Duration::ZERO // Windows announces sleep
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;
    use std::time::Instant;

    #[test]
    fn a_handler_waits_until_the_run_loop_has_sent_the_notice() {
        let board = Arc::new(Board::default());
        let b = board.clone();
        let handler = std::thread::spawn(move || b.post_and_wait(Notice::Shutdown, Duration::from_secs(5)));
        let t0 = Instant::now();
        let n = loop {
            if let Some(n) = board.take() {
                break n;
            }
            std::thread::sleep(Duration::from_millis(5));
        };
        assert_eq!(n, Notice::Shutdown);
        board.handled();
        assert!(handler.join().unwrap(), "sent in time");
        assert!(t0.elapsed() < Duration::from_secs(1));
        assert_eq!(board.take(), None);
    }

    #[test]
    fn a_handler_gives_up_after_the_hold() {
        let board = Board::default();
        let t0 = Instant::now();
        assert!(!board.post_and_wait(Notice::Sleep, Duration::from_millis(50)));
        assert!(t0.elapsed() >= Duration::from_millis(50));
        assert_eq!(board.take(), Some(Notice::Sleep), "still there for the run loop when it gets to it");
    }

    #[test]
    fn resume_is_reported_once() {
        let board = Board::default();
        assert!(!board.take_resumed());
        board.post_resumed();
        assert!(board.take_resumed());
        assert!(!board.take_resumed());
    }

    #[test]
    fn sleep_is_noticed_once() {
        let mut c = SleepClock { asleep: Duration::from_secs(100) };
        assert!(!c.update(Duration::from_millis(100_500)));
        assert!(c.update(Duration::from_secs(400)));
        assert!(!c.update(Duration::from_secs(400)));
    }
}
