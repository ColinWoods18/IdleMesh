//! IdleMesh for Windows, in one file (D-48). Opened from a download or a USB stick it is the installer; installed,
//! it is the window that starts, stops and removes IdleMesh, and (`--run`) the hidden runner that keeps the agent
//! going. Everything is per user: no administrator, no service, nothing listening on the network.
#![cfg_attr(not(test), windows_subsystem = "windows")]

mod config;
mod install;
mod runner;
mod sys;
mod ui;

use install::Choices;

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let has = |flag: &str| args.iter().any(|a| a == flag);
    let silent = has("--silent");
    // The launcher keeps only what must never change (D-53): the window and removal come from the current version.
    if install::is_launcher() && !has("--run") && !has("--start") && !has("--stop") && (has("--uninstall") || !silent) {
        if let Some(exe) = sys::current_dir().map(|d| d.join("IdleMesh.exe")).filter(|e| e.exists()) {
            // Waits, so a silent uninstall is finished when this returns.
            match std::process::Command::new(&exe).args(&args).current_dir(std::env::temp_dir()).status() {
                Ok(s) => std::process::exit(s.code().unwrap_or(1)),
                Err(e) => sys::log(&format!("cannot open {}: {e}", exe.display())),
            }
        }
    }
    let result = if has("--run") {
        runner::run()
    } else if has("--start") {
        runner::start()
    } else if has("--stop") {
        runner::stop()
    } else if has("--uninstall") {
        if silent { install::uninstall() } else { ui::uninstall() }
    } else if silent {
        let memory_gb = args.iter().position(|a| a == "--memory-gb").and_then(|i| args.get(i + 1)?.parse().ok());
        install::install(&Choices { memory_gb: memory_gb.unwrap_or_else(install::standard_gb),
                                    at_sign_in: has("--at-sign-in") })
    } else if install::is_installed_copy() {
        ui::panel()
    } else {
        ui::installer()
    };
    if let Err(e) = result {
        sys::log(&format!("error: {e}"));
        if silent || has("--run") || has("--start") || has("--stop") {
            eprintln!("{e}");
        } else {
            ui::error(&e);
        }
        std::process::exit(1);
    }
    install::finish_removal();
}
