//! Where things live, and the few Windows calls the rest needs.

use std::path::PathBuf;
use windows_sys::Win32::Foundation::ERROR_SUCCESS;
use windows_sys::Win32::System::Registry::*;
use windows_sys::Win32::System::SystemInformation::{GlobalMemoryStatusEx, MEMORYSTATUSEX};

pub const RUN_KEY: &str = r"Software\Microsoft\Windows\CurrentVersion\Run";
pub const UNINSTALL_KEY: &str = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\IdleMesh";
const TEST_ROOT: &str = "IDLEMESH_TEST_ROOT";

/// Trial installs: another folder, and no registry entries or shortcut.
pub fn testing() -> bool {
    std::env::var_os(TEST_ROOT).is_some()
}

/// %LOCALAPPDATA%\IdleMesh: the programs in `app`, this computer's settings, logs and model files in `data`.
pub fn root() -> PathBuf {
    match std::env::var_os(TEST_ROOT) {
        Some(p) => p.into(),
        None => PathBuf::from(std::env::var_os("LOCALAPPDATA").expect("LOCALAPPDATA is set")).join("IdleMesh"),
    }
}

pub fn app() -> PathBuf {
    root().join("app")
}

pub fn data() -> PathBuf {
    root().join("data")
}

/// The launcher (D-53): installed once, never updated. Everything else is in a version folder.
pub fn installed_exe() -> PathBuf {
    app().join("IdleMesh.exe")
}

/// One word from a file in `app` (`current`, `previous`, `next`), or None.
pub fn word(name: &str) -> Option<String> {
    std::fs::read_to_string(app().join(name)).ok().map(|s| s.trim().to_string()).filter(|s| !s.is_empty())
}

/// Write one word to a file in `app`, replacing it at once.
pub fn put(name: &str, value: &str) -> std::io::Result<()> {
    let tmp = app().join(format!("{name}.tmp"));
    std::fs::write(&tmp, format!("{value}\n"))?;
    std::fs::rename(&tmp, app().join(name))
}

pub fn version_dir(v: &str) -> PathBuf {
    app().join("versions").join(v)
}

/// The current version's folder, when there is one.
pub fn current_dir() -> Option<PathBuf> {
    word("current").map(|v| version_dir(&v)).filter(|d| d.is_dir())
}

pub fn shortcut() -> PathBuf {
    PathBuf::from(std::env::var_os("APPDATA").unwrap_or_default())
        .join(r"Microsoft\Windows\Start Menu\Programs\IdleMesh.lnk")
}

/// A name for this install's mutex and event: a trial install gets its own.
pub fn object_name(what: &str) -> Vec<u16> {
    let suffix: String = if testing() {
        root().to_string_lossy().chars().filter(char::is_ascii_alphanumeric).collect()
    } else {
        String::new()
    };
    wide(&format!("Local\\IdleMesh{what}{suffix}"))
}

pub fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain([0]).collect()
}

/// One line in data\setup.log, when that folder exists.
pub fn log(line: &str) {
    use std::io::Write;
    if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(data().join("setup.log")) {
        let t = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_secs());
        let _ = writeln!(f, "{t} {line}");
    }
}

pub fn ram_gb() -> f64 {
    // SAFETY: a plain struct whose size field is set, filled by Windows.
    unsafe {
        let mut m: MEMORYSTATUSEX = std::mem::zeroed();
        m.dwLength = std::mem::size_of::<MEMORYSTATUSEX>() as u32;
        GlobalMemoryStatusEx(&mut m);
        m.ullTotalPhys as f64 / 1e9
    }
}

pub fn set_string(key: &str, name: &str, value: &str) -> Result<(), String> {
    let (k, n, v) = (wide(key), wide(name), wide(value));
    // SAFETY: zero-terminated strings that outlive the call; the length is in bytes.
    let r = unsafe { RegSetKeyValueW(HKEY_CURRENT_USER, k.as_ptr(), n.as_ptr(), REG_SZ, v.as_ptr().cast(),
                                     (v.len() * 2) as u32) };
    if r == ERROR_SUCCESS { Ok(()) } else { Err(format!("Cannot write the registry (error {r}).")) }
}

pub fn has_value(key: &str, name: &str) -> bool {
    let (k, n) = (wide(key), wide(name));
    // SAFETY: only asks whether the value exists; nothing is written.
    unsafe { RegGetValueW(HKEY_CURRENT_USER, k.as_ptr(), n.as_ptr(), RRF_RT_REG_SZ, std::ptr::null_mut(),
                          std::ptr::null_mut(), std::ptr::null_mut()) == ERROR_SUCCESS }
}

pub fn remove_value(key: &str, name: &str) {
    let (k, n) = (wide(key), wide(name));
    // SAFETY: zero-terminated strings; a missing value is fine.
    unsafe { RegDeleteKeyValueW(HKEY_CURRENT_USER, k.as_ptr(), n.as_ptr()) };
}

pub fn remove_key(key: &str) {
    let k = wide(key);
    // SAFETY: as above.
    unsafe { RegDeleteTreeW(HKEY_CURRENT_USER, k.as_ptr()) };
}
