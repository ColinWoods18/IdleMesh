//! What to join: a small JSON record that scripts/make_installer.py appends to the program, so one built file serves
//! any coordinator. Layout: program | JSON | JSON length (u32, little endian) | MAGIC.

use serde::{Deserialize, Serialize};

const MAGIC: &[u8] = b"IDLEMESH-SETUP-1";

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub struct Setup {
    /// https://ADDRESS:PORT
    pub coordinator: String,
    pub fingerprint: String,
    /// ADDRESS:PORT this computer opens its tunnel to (D-46).
    pub node_address: String,
    pub code: String,
    pub backend_digest: String,
}

/// The program without the record, and the record if there is one.
pub fn split(exe: &[u8]) -> (&[u8], Option<Setup>) {
    let found = exe.strip_suffix(MAGIC).and_then(|rest| {
        let (rest, len) = rest.split_last_chunk::<4>()?;
        let at = rest.len().checked_sub(u32::from_le_bytes(*len) as usize)?;
        Some((&exe[..at], serde_json::from_slice(&rest[at..]).ok()?))
    });
    match found {
        Some((program, setup)) => (program, Some(setup)),
        None => (exe, None),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_record_is_found_and_removed() {
        let json = br#"{"coordinator":"https://c:1","fingerprint":"f","node_address":"c:2","code":"x","backend_digest":"b"}"#;
        let mut exe = b"MZprogram".to_vec();
        exe.extend_from_slice(json);
        exe.extend_from_slice(&(json.len() as u32).to_le_bytes());
        exe.extend_from_slice(MAGIC);
        let (program, setup) = split(&exe);
        assert_eq!((program, setup.unwrap().node_address.as_str()), (&b"MZprogram"[..], "c:2"));
        assert_eq!(split(b"MZprogram"), (&b"MZprogram"[..], None));
        assert_eq!(split(MAGIC), (MAGIC, None));
        let bad = [b"MZ\xff\xff\xff\xff", MAGIC].concat(); // a length past the start of the file
        assert_eq!(split(&bad), (&bad[..], None));
    }
}
