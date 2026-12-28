//! The windows, all standard Windows task dialogs: install, progress, control, uninstall.

use crate::install::{self, Choices};
use crate::{runner, sys};
use std::cell::RefCell;
use std::sync::mpsc::{self, TryRecvError};
use windows_sys::core::HRESULT;
use windows_sys::Win32::Foundation::{HWND, LPARAM, WPARAM};
use windows_sys::Win32::UI::Controls::*;
use windows_sys::Win32::UI::WindowsAndMessaging::SendMessageW;

const TITLE: &str = "IdleMesh";
const CANCEL: i32 = 2;

#[derive(Default)]
struct Dialog<'a> {
    heading: &'a str,
    text: &'a str,
    /// Buttons with their own words (id, text), beside Cancel. None: only OK.
    buttons: &'a [(i32, &'a str)],
    /// Large buttons, each with a line of explanation after a newline, beside Close.
    links: bool,
    radios: &'a [(i32, &'a str)],
    radio: i32,
    /// A checkbox, and whether it starts ticked.
    check: Option<(&'a str, bool)>,
    failed: bool,
}

struct Answer {
    button: i32,
    radio: i32,
    checked: bool,
}

/// Work going on behind a progress window.
struct Work {
    task: mpsc::Receiver<Result<(), String>>,
    result: RefCell<Option<Result<(), String>>>,
}

fn show(d: &Dialog, work: Option<&Work>) -> Answer {
    let (title, heading, text) = (sys::wide(TITLE), sys::wide(d.heading), sys::wide(d.text));
    let check = d.check.map(|(s, _)| sys::wide(s));
    let words = |items: &[(i32, &str)]| items.iter().map(|(i, s)| (*i, sys::wide(s))).collect::<Vec<_>>();
    let (button_words, radio_words) = (words(d.buttons), words(d.radios));
    let list = |items: &[(i32, Vec<u16>)]| items.iter()
        .map(|(i, s)| TASKDIALOG_BUTTON { nButtonID: *i, pszButtonText: s.as_ptr() }).collect::<Vec<_>>();
    let (buttons, radios) = (list(&button_words), list(&radio_words));
    let (mut pressed, mut radio, mut checked) = (0, 0, 0);
    // SAFETY: every pointer in the struct refers to a local that outlives the call.
    unsafe {
        let mut c: TASKDIALOGCONFIG = std::mem::zeroed();
        c.cbSize = std::mem::size_of::<TASKDIALOGCONFIG>() as u32;
        c.dwFlags = TDF_SIZE_TO_CONTENT;
        c.dwCommonButtons = if d.links {
            c.dwFlags |= TDF_USE_COMMAND_LINKS | TDF_ALLOW_DIALOG_CANCELLATION;
            TDCBF_CLOSE_BUTTON
        } else if work.is_some() || !d.buttons.is_empty() {
            TDCBF_CANCEL_BUTTON
        } else {
            TDCBF_OK_BUTTON
        };
        c.pszWindowTitle = title.as_ptr();
        c.pszMainInstruction = heading.as_ptr();
        c.pszContent = text.as_ptr();
        if d.failed {
            c.Anonymous1.pszMainIcon = TD_ERROR_ICON;
        }
        c.cButtons = buttons.len() as u32;
        c.pButtons = buttons.as_ptr();
        c.cRadioButtons = radios.len() as u32;
        c.pRadioButtons = radios.as_ptr();
        c.nDefaultRadioButton = d.radio;
        if let (Some(t), Some((_, on))) = (&check, d.check) {
            c.pszVerificationText = t.as_ptr();
            if on {
                c.dwFlags |= TDF_VERIFICATION_FLAG_CHECKED;
            }
        }
        if let Some(w) = work {
            c.dwFlags |= TDF_SHOW_MARQUEE_PROGRESS_BAR | TDF_CALLBACK_TIMER;
            c.pfCallback = Some(on_event);
            c.lpCallbackData = std::ptr::from_ref(w) as isize;
        }
        TaskDialogIndirect(&c, &mut pressed, &mut radio, &mut checked);
    }
    Answer { button: pressed, radio, checked: checked != 0 }
}

unsafe extern "system" fn on_event(window: HWND, message: u32, wparam: WPARAM, _: LPARAM,
                                   data: isize) -> HRESULT {
    let event = message as TASKDIALOG_NOTIFICATIONS;
    // SAFETY: `data` is the Work that `show` was given, alive until the dialog closes.
    let work = unsafe { &*(data as *const Work) };
    // SAFETY: the dialog's own window, during its callback.
    let send = |m: i32, w: usize, l: isize| unsafe { SendMessageW(window, m as u32, w, l) };
    if event == TDN_CREATED {
        send(TDM_SET_PROGRESS_BAR_MARQUEE, 1, 30);
        send(TDM_ENABLE_BUTTON, CANCEL as usize, 0); // half an install helps nobody, and it is soon over
    } else if event == TDN_TIMER && work.result.borrow().is_none() {
        let done = match work.task.try_recv() {
            Ok(r) => r,
            Err(TryRecvError::Empty) => return 0,
            Err(TryRecvError::Disconnected) => Err("IdleMesh stopped unexpectedly.".into()),
        };
        *work.result.borrow_mut() = Some(done);
        send(TDM_ENABLE_BUTTON, CANCEL as usize, 1);
        send(TDM_CLICK_BUTTON, CANCEL as usize, 0);
    } else if event == TDN_BUTTON_CLICKED && wparam as i32 == CANCEL && work.result.borrow().is_none() {
        return 1; // the window stays until the work is done
    }
    0
}

/// Run `f` behind a progress window.
fn busy(heading: &str, f: impl FnOnce() -> Result<(), String> + Send + 'static) -> Result<(), String> {
    let (tx, task) = mpsc::channel();
    std::thread::spawn(move || tx.send(f()));
    let work = Work { task, result: RefCell::new(None) };
    show(&Dialog { heading, text: "This can take up to two minutes.", ..Default::default() }, Some(&work));
    let done = work.result.borrow_mut().take();
    done.unwrap_or_else(|| work.task.recv().unwrap_or_else(|_| Err("IdleMesh stopped unexpectedly.".into())))
}

pub fn error(text: &str) {
    show(&Dialog { heading: "Something went wrong", text, failed: true, ..Default::default() }, None);
}

pub fn installer() -> Result<(), String> {
    const INSTALL: i32 = 100;
    const STANDARD: i32 = 200;
    const LIGHT: i32 = 201;
    let update = install::is_enrolled();
    let standard = format!("Up to {} GB of memory (half)", install::standard_gb());
    let light = format!("Up to {} GB of memory (a quarter)", install::light_gb());
    let radios = [(STANDARD, standard.as_str()), (LIGHT, light.as_str())];
    let a = show(&Dialog {
        heading: if update { "Update IdleMesh on this computer?" } else { "Share this computer when it is idle?" },
        text: "IdleMesh runs AI models on computers nobody is using. It eases off within a second or two of you \
               touching the keyboard or mouse, and it works only while plugged in. While it is on and plugged in, the \
               computer does not go to sleep by itself.\n\nIt tells the IdleMesh server how \
               long the computer has been idle, whether it is locked, its hardware and how busy it is, and sends its \
               own error logs. It never reads what you type, your files or your screen.",
        buttons: &[(INSTALL, if update { "Update" } else { "Install" })],
        radios: if update { &[] } else { &radios },
        radio: STANDARD,
        check: Some(("Start IdleMesh when I sign in", install::starts_at_sign_in())),
        ..Default::default()
    }, None);
    if a.button != INSTALL {
        return Ok(());
    }
    let choices = Choices { memory_gb: if a.radio == LIGHT { install::light_gb() } else { install::standard_gb() },
                            at_sign_in: a.checked };
    busy("Setting up IdleMesh", move || install::install(&choices))?;
    show(&Dialog {
        heading: "IdleMesh is ready",
        text: "This computer now helps out whenever it is idle and plugged in.\n\nTo turn it off or remove it, open \
               IdleMesh from the Start menu.",
        ..Default::default()
    }, None);
    Ok(())
}

pub fn panel() -> Result<(), String> {
    const TOGGLE: i32 = 100;
    const REMOVE: i32 = 101;
    loop {
        let on = runner::is_running();
        let at_sign_in = install::starts_at_sign_in();
        let a = show(&Dialog {
            heading: if on { "IdleMesh is on" } else { "IdleMesh is off" },
            text: if on { "This computer helps out whenever it is idle and plugged in." }
                  else { "This computer is not sharing anything." },
            buttons: &[(TOGGLE, if on { "Turn off\nStop sharing this computer" }
                                else { "Turn on\nShare this computer whenever it is idle" }),
                       (REMOVE, "Remove IdleMesh\nDelete it and everything it stored on this computer")],
            links: true,
            check: Some(("Start IdleMesh when I sign in", at_sign_in)),
            ..Default::default()
        }, None);
        if a.checked != at_sign_in {
            install::set_sign_in(a.checked)?;
        }
        match a.button {
            TOGGLE if on => busy("Turning IdleMesh off", runner::stop)?,
            TOGGLE => busy("Turning IdleMesh on", runner::start)?,
            REMOVE => return uninstall(),
            _ => return Ok(()),
        }
    }
}

pub fn uninstall() -> Result<(), String> {
    const REMOVE: i32 = 100;
    let a = show(&Dialog {
        heading: "Remove IdleMesh from this computer?",
        text: "This deletes IdleMesh and everything it stored here.",
        buttons: &[(REMOVE, "Remove")],
        ..Default::default()
    }, None);
    if a.button == REMOVE {
        busy("Removing IdleMesh", install::uninstall)?;
        show(&Dialog { heading: "IdleMesh has been removed", ..Default::default() }, None);
    }
    Ok(())
}
