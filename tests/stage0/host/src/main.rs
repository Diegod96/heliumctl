// Test-only Native Messaging relay. The driver owns the listening socket.
use std::fs;
use std::io::{self, Read, Write};
use std::os::unix::{fs::MetadataExt, net::UnixStream};
use std::thread;

const REQUEST: usize = 256 * 1024;
const RESPONSE: usize = 16 * 1024 * 1024;

fn forward(mut input: impl Read, mut output: impl Write, limit: usize) -> io::Result<()> {
    loop {
        let mut prefix = [0; 4];
        if input.read(&mut prefix[..1])? == 0 {
            return Ok(());
        }
        input.read_exact(&mut prefix[1..])?;
        let n = u32::from_ne_bytes(prefix) as usize;
        if n == 0 || n > limit {
            return Err(io::ErrorKind::InvalidData.into());
        }
        let mut body = vec![0; n];
        input.read_exact(&mut body)?;
        output.write_all(&prefix)?;
        output.write_all(&body)?;
        output.flush()?;
    }
}

fn main() -> io::Result<()> {
    let exe = std::env::current_exe()?;
    let root = exe.parent().ok_or(io::ErrorKind::InvalidInput)?;
    let meta = root.metadata()?;
    let origin = fs::read_to_string(root.join("origin"))?;
    // SAFETY: neither POSIX getter takes pointers or changes process state.
    let (uid, pid) = unsafe { (libc::geteuid(), libc::getppid()) };
    if meta.uid() != uid
        || meta.mode() & 0o077 != 0
        || std::env::args().nth(1).as_deref() != Some(&origin)
    {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    let mut socket = UnixStream::connect(root.join("driver.sock"))?;
    socket.write_all(&pid.to_ne_bytes())?;
    let to_browser = socket.try_clone()?;
    thread::spawn(move || {
        let result = forward(to_browser, io::stdout().lock(), REQUEST);
        std::process::exit(i32::from(result.is_err()));
    });
    forward(io::stdin().lock(), socket, RESPONSE)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn forwards_multiple_complete_frames() {
        let data = b"\x01\0\0\0a\x02\0\0\0bc";
        let mut out = Vec::new();
        forward(data.as_slice(), &mut out, 2).unwrap();
        assert_eq!(out, data);
    }
    #[test]
    fn rejects_bad_frames_before_writing() {
        for data in [
            b"\x01".as_slice(),
            b"\x01\0\0\0",
            b"\0\0\0\0",
            b"\xff\xff\xff\xff",
        ] {
            let mut out = Vec::new();
            assert!(forward(data, &mut out, REQUEST).is_err());
            assert!(out.is_empty());
        }
    }
}
