//! Embeds the node's programs (IDLEMESH_PAYLOAD: a folder, with `current` and `versions/<v>/...`, D-53) and the
//! manifest that task dialogs need.

use std::path::{Path, PathBuf};

fn walk(dir: &Path, base: &Path, out: &mut Vec<(String, PathBuf)>) {
    let mut entries: Vec<_> = std::fs::read_dir(dir).expect("IDLEMESH_PAYLOAD").map(|e| e.unwrap().path()).collect();
    entries.sort();
    for p in entries {
        if p.is_dir() {
            walk(&p, base, out);
        } else {
            let rel = p.strip_prefix(base).unwrap().to_string_lossy().replace('\\', "/");
            out.push((rel, p));
        }
    }
}

fn main() {
    println!("cargo:rerun-if-env-changed=IDLEMESH_PAYLOAD");
    let out = PathBuf::from(std::env::var("OUT_DIR").unwrap()).join("payload.rs");
    let mut items = String::new();
    if let Ok(dir) = std::env::var("IDLEMESH_PAYLOAD") {
        let mut files = Vec::new();
        walk(Path::new(&dir), Path::new(&dir), &mut files);
        for (name, f) in files {
            println!("cargo:rerun-if-changed={}", f.display());
            items += &format!("({name:?}, include_bytes!({:?})),", f.to_string_lossy());
        }
    }
    std::fs::write(out, format!("pub static FILES: &[(&str, &[u8])] = &[{items}];")).unwrap();
    // asInvoker: everything is per user, so Windows never asks for an administrator.
    for a in ["/MANIFEST:EMBED", "/MANIFESTUAC:level='asInvoker' uiAccess='false'",
              "/MANIFESTDEPENDENCY:type='win32' name='Microsoft.Windows.Common-Controls' version='6.0.0.0' \
               processorArchitecture='*' publicKeyToken='6595b64144ccf1df' language='*'"] {
        println!("cargo:rustc-link-arg={a}");
    }
}
