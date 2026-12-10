//! Embeds the node's programs (IDLEMESH_PAYLOAD: a folder of files) and the manifest that task dialogs need.

use std::path::PathBuf;

fn main() {
    println!("cargo:rerun-if-env-changed=IDLEMESH_PAYLOAD");
    let out = PathBuf::from(std::env::var("OUT_DIR").unwrap()).join("payload.rs");
    let mut items = String::new();
    if let Ok(dir) = std::env::var("IDLEMESH_PAYLOAD") {
        let mut files: Vec<_> = std::fs::read_dir(&dir).expect("IDLEMESH_PAYLOAD").map(|e| e.unwrap().path()).collect();
        files.sort();
        for f in files {
            println!("cargo:rerun-if-changed={}", f.display());
            items += &format!("({:?}, include_bytes!({:?})),", f.file_name().unwrap().to_string_lossy(),
                              f.to_string_lossy());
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
