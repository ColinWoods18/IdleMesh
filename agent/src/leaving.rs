//! Leave without dropping a reply (D-43, docs/design/sudden-departure.md, part C).
//!
//! When the power policy says stop (the laptop was unplugged and may not serve on battery, or its battery passed
//! the stop level or is running down fast) while the node is serving, the worker is not stopped at once: the node
//! reports `leaving` and keeps serving for at most `handoff_s` (15 s by default, never more than 20) while the
//! coordinator moves its replies elsewhere. Then it stops, whether or not they have moved. An owner's own pause
//! still stops everything at once, and a node that serves nothing just stops.
//!
//! A battery that dies anyway is a power cut; the coordinator notices that by itself (part A).

use std::collections::VecDeque;
use std::time::{Duration, Instant};

/// Most a node keeps serving after it must stop (Colin, 2026-12-08: "no more than 10-20 seconds").
pub const MAX_HANDOFF: Duration = Duration::from_secs(20);
/// A battery expected to be empty within this long stops contributing, whatever its percentage.
pub const LOW_RUNWAY: Duration = Duration::from_secs(10 * 60);

#[derive(Debug, Default)]
pub struct Leaving {
    want: bool,
    owner: bool,
    serving: bool,
    since: Option<Instant>,
    handoff: Duration,
}

impl Leaving {
    pub fn new(handoff: Duration) -> Self {
        Leaving { handoff: handoff.min(MAX_HANDOFF), ..Default::default() }
    }

    pub fn set_handoff(&mut self, handoff: Duration) {
        self.handoff = handoff.min(MAX_HANDOFF);
    }

    /// The policy's verdict, at each heartbeat: `want_pause` (power or owner), whether the owner paused it
    /// themselves, and whether the node serves a deployment. True when a handoff starts now.
    pub fn set(&mut self, want_pause: bool, owner_paused: bool, serving: bool, now: Instant) -> bool {
        let was = self.want;
        self.want = want_pause;
        self.owner = owner_paused;
        self.serving = serving;
        if !want_pause {
            self.since = None;
            return false;
        }
        if !was && self.since.is_none() && !owner_paused && serving && !self.handoff.is_zero() {
            self.since = Some(now);
            return true;
        }
        false
    }

    /// Whether the worker must be stopped now (checked every watchdog tick, so the deadline holds to 250 ms).
    pub fn paused(&self, now: Instant) -> bool {
        self.want && self.remaining(now).is_none()
    }

    /// Time left to serve while leaving, or None when not leaving.
    pub fn remaining(&self, now: Instant) -> Option<Duration> {
        if !self.want || self.owner || !self.serving {
            return None;
        }
        let left = self.handoff.checked_sub(now.duration_since(self.since?))?;
        (!left.is_zero()).then_some(left)
    }
}

/// Battery percentage over the last few minutes, to see how long it will last at the current drain.
#[derive(Debug, Default)]
pub struct BatteryTrend {
    samples: VecDeque<(Instant, f64)>,
}

impl BatteryTrend {
    const SPAN: Duration = Duration::from_secs(180);

    /// Record a reading; on mains power (`pct` None) the history is cleared.
    pub fn observe(&mut self, pct: Option<f64>, now: Instant) {
        let Some(pct) = pct else {
            self.samples.clear();
            return;
        };
        self.samples.push_back((now, pct));
        while self.samples.front().is_some_and(|(t, _)| now.duration_since(*t) > Self::SPAN) {
            self.samples.pop_front();
        }
    }

    /// Time until empty at the drain seen over at least a minute, or None when it is not draining (or not known).
    pub fn runway(&self) -> Option<Duration> {
        let (t0, p0) = *self.samples.front()?;
        let (t1, p1) = *self.samples.back()?;
        let dt = t1.duration_since(t0).as_secs_f64();
        if dt < 60.0 || p1 >= p0 {
            return None;
        }
        let per_s = (p0 - p1) / dt;
        Some(Duration::from_secs_f64(p1.max(0.0) / per_s))
    }

    pub fn running_low(&self) -> bool {
        self.runway().is_some_and(|r| r < LOW_RUNWAY)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(n: u64) -> Duration {
        Duration::from_secs(n)
    }

    #[test]
    fn a_serving_node_keeps_its_worker_for_the_handoff_then_stops() {
        let t = Instant::now();
        let mut l = Leaving::new(s(15));
        assert!(!l.set(false, false, true, t));
        assert!(!l.paused(t));
        assert!(l.set(true, false, true, t), "unplugged while serving: a handoff starts");
        assert!(!l.paused(t + s(14)));
        assert_eq!(l.remaining(t + s(10)), Some(s(5)));
        assert!(l.paused(t + s(15)), "stops at the deadline, moved or not");
        assert!(!l.set(true, false, true, t + s(16)), "no second handoff while still paused");
        assert!(l.paused(t + s(16)));
        l.set(false, false, true, t + s(30));
        assert!(!l.paused(t + s(30)), "plugged back in");
    }

    #[test]
    fn an_owner_pause_or_an_idle_node_stops_at_once() {
        let t = Instant::now();
        let mut l = Leaving::new(s(15));
        assert!(!l.set(true, true, true, t));
        assert!(l.paused(t), "the owner's own pause is immediate");
        let mut l = Leaving::new(s(15));
        assert!(!l.set(true, false, false, t));
        assert!(l.paused(t), "nothing to hand off");
    }

    #[test]
    fn the_handoff_ends_early_when_the_node_is_released() {
        let t = Instant::now();
        let mut l = Leaving::new(s(15));
        l.set(true, false, true, t);
        l.set(true, false, false, t + s(3)); // the coordinator released its deployment
        assert!(l.paused(t + s(3)));
    }

    #[test]
    fn the_handoff_never_exceeds_twenty_seconds() {
        let t = Instant::now();
        let mut l = Leaving::new(s(120));
        l.set(true, false, true, t);
        assert!(l.paused(t + s(20)));
        let mut l = Leaving::new(Duration::ZERO);
        assert!(!l.set(true, false, true, t));
        assert!(l.paused(t), "0 means stop at once");
    }

    #[test]
    fn a_fast_draining_battery_is_running_low() {
        let t = Instant::now();
        let mut b = BatteryTrend::default();
        b.observe(Some(30.0), t);
        b.observe(Some(28.0), t + s(30));
        assert!(b.runway().is_none(), "under a minute of history");
        b.observe(Some(26.0), t + s(60)); // 4 % a minute: 6.5 minutes left
        assert!(b.running_low());
        let r = b.runway().unwrap().as_secs();
        assert!((380..=400).contains(&r), "{r}");
        b.observe(None, t + s(61)); // plugged in
        assert!(!b.running_low());
        let mut slow = BatteryTrend::default();
        slow.observe(Some(80.0), t);
        slow.observe(Some(79.0), t + s(120)); // 0.5 % a minute: hours left
        assert!(!slow.running_low());
    }
}
