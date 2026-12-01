#![deny(unsafe_code)]

use std::fmt;
use std::io::Write as _;
use std::os::fd::{AsRawFd, OwnedFd, RawFd};

#[cfg(any(test, feature = "testing"))]
#[doc(hidden)]
pub mod testing;

const MAX_LINE: usize = 2048;
const TRUNCATED: &[u8] = b" trunc=1";
const ROOM: usize = MAX_LINE - 1 - TRUNCATED.len();

/// Writes one line to stderr and leaves errno as it was. Nothing in it
/// panics or allocates, though a `Display` impl it formats can. It does not
/// wait for a pipe, socket or tty reader, except in one race on a pipe that
/// /proc cannot reopen, described at `write_if_room`; a regular file can
/// still wait on its disk. A tty that /proc cannot reopen and that is not
/// the controlling terminal loses the line, as under `su -c`, which starts a
/// new session. A process in a background process group whose terminal has
/// TOSTOP set is stopped by SIGTTOU when it writes that terminal, by either
/// route, so `say!` can wait there until the job is foregrounded; nothing in
/// it ignores SIGTTOU, because a disposition is process wide and another
/// thread may change it. Control characters are escaped as `\n`,
/// `\xNN` or, past ASCII, `\u{NN}`, so a message cannot start a second line.
/// A backslash is escaped as `\\`, so a literal `\n` in a message reads
/// differently from an escaped newline.
/// A line longer than 2048 bytes is cut and ends in ` trunc=1`.
#[macro_export]
macro_rules! say {
    ($($arg:tt)*) => {
        $crate::line(::core::format_args!($($arg)*))
    };
}

/// Writes one line to fd 2 for a command-line tool's own foreground
/// messages, such as a usage error or a refusal, as `eprintln!` and a
/// shell's `>&2` do. The line is built as `say!` builds it: escaped, at most
/// 2048 bytes, and errno is left as it was. Nothing in it panics or
/// allocates, though a `Display` impl it formats can. Unlike `say!`, it
/// writes to fd 2 itself and waits for it, retrying a write a signal
/// interrupted and continuing one cut short. So a tty the process cannot
/// reopen still gets the line, as fd 2 under `su -c` does. It never sets
/// `O_NONBLOCK`.
///
/// It can block for as long as fd 2's reader does not read: a stalled
/// terminal (Ctrl-S, a paused pager) or a full pipe holds the process.
/// Daemons, anything holding a lock and code in a forked child must use
/// `say!`. If fd 2's description is already nonblocking, the part of a
/// line that does not fit is dropped. A pipe with no reader raises SIGPIPE,
/// which ends the process unless SIGPIPE is ignored, as Rust's runtime
/// ignores it before a binary's `main`.
#[macro_export]
macro_rules! say_foreground {
    ($($arg:tt)*) => {
        $crate::foreground(::core::format_args!($($arg)*))
    };
}

#[macro_export]
macro_rules! out {
    ($($arg:tt)*) => {
        $crate::out(::core::format_args!($($arg)*))
    };
}

#[doc(hidden)]
pub fn line(args: fmt::Arguments<'_>) {
    line_to(libc::STDERR_FILENO, args);
}

#[doc(hidden)]
pub fn foreground(args: fmt::Arguments<'_>) {
    foreground_to(libc::STDERR_FILENO, args);
}

#[doc(hidden)]
#[expect(
    clippy::disallowed_methods,
    reason = "out! is the one stdout writer, and it ignores every error"
)]
pub fn out(args: fmt::Arguments<'_>) {
    let mut stdout = std::io::stdout().lock();
    let _ = stdout.write_fmt(args);
    let _ = stdout.write_all(b"\n");
}

/// Writes a finished record to stderr as is, on the same terms as `say!`,
/// including its wait on a terminal that stops background writers.
pub fn emit(record: &[u8]) {
    let errno = errno();
    write_record(libc::STDERR_FILENO, record);
    sys::set_errno(errno);
}

fn line_to(fd: RawFd, args: fmt::Arguments<'_>) {
    let errno = errno();
    write_record(fd, Line::from(args).finish());
    sys::set_errno(errno);
}

fn foreground_to(fd: RawFd, args: fmt::Arguments<'_>) {
    let errno = errno();
    drain(Line::from(args).finish(), |rest| sys::write(fd, rest));
    sys::set_errno(errno);
}

struct Line {
    buf: [u8; MAX_LINE],
    len: usize,
    cut: bool,
}

impl Line {
    fn from(args: fmt::Arguments<'_>) -> Self {
        let mut line = Self {
            buf: [0; MAX_LINE],
            len: 0,
            cut: false,
        };
        let _ = fmt::Write::write_fmt(&mut line, args);
        line
    }

    fn push_text(&mut self, text: &str) {
        let room = if self.cut { 0 } else { ROOM - self.len };
        let mut n = text.len().min(room);
        while !text.is_char_boundary(n) {
            n -= 1;
        }
        self.append(&text.as_bytes()[..n]);
        self.cut |= n < text.len();
    }

    fn push_escape(&mut self, c: char) {
        let mut escape = [0u8; 8];
        let mut cursor = &mut escape[..];
        let _ = match c {
            '\n' => cursor.write_all(b"\\n"),
            '\\' => cursor.write_all(b"\\\\"),
            c if c.is_ascii() => write!(cursor, "\\x{:02x}", u32::from(c)),
            c => write!(cursor, "\\u{{{:x}}}", u32::from(c)),
        };
        let left = cursor.len();
        let len = escape.len() - left;
        if self.cut || len > ROOM - self.len {
            self.cut = true;
        } else {
            self.append(&escape[..len]);
        }
    }

    fn append(&mut self, bytes: &[u8]) {
        self.buf[self.len..self.len + bytes.len()].copy_from_slice(bytes);
        self.len += bytes.len();
    }

    fn finish(&mut self) -> &[u8] {
        if self.cut {
            self.append(TRUNCATED);
        }
        self.append(b"\n");
        &self.buf[..self.len]
    }
}

impl fmt::Write for Line {
    fn write_str(&mut self, mut s: &str) -> fmt::Result {
        while let Some((at, c)) = s.char_indices().find(|(_, c)| c.is_control() || *c == '\\') {
            self.push_text(&s[..at]);
            self.push_escape(c);
            s = &s[at + c.len_utf8()..];
        }
        self.push_text(s);
        Ok(())
    }
}

// O_NONBLOCK lives on the open file description, which a dup shares with
// fd 2, the parent shell's terminal and every C writer in the process, so
// it is never set on fd 2. Sockets get MSG_DONTWAIT per call; pipes and
// ttys get a private description opened through /proc, or for a tty the
// /proc reopen refuses, through /dev/tty; regular files must keep fd 2's
// offset, so they are written directly. Nothing is cached, because a
// forked child may close or reuse any fd but 0 to 2. No allocation either,
// for the same forked child.
fn write_record(fd: RawFd, record: &[u8]) {
    let Some((kind, device)) = sys::file_type(fd) else {
        return;
    };
    match kind {
        libc::S_IFSOCK => drain(record, |rest| {
            sys::send(fd, rest, libc::MSG_DONTWAIT | libc::MSG_NOSIGNAL)
        }),
        libc::S_IFIFO => match reopen_nonblocking(fd) {
            Some(own) => drain(record, |rest| sys::write(own.as_raw_fd(), rest)),
            None => write_if_room(fd, record),
        },
        libc::S_IFCHR => {
            if let Some(own) = reopen_nonblocking(fd).or_else(|| controlling_tty(fd, device)) {
                drain(record, |rest| sys::write(own.as_raw_fd(), rest));
            }
        }
        _ => drain(record, |rest| sys::write(fd, rest)),
    }
}

fn drain(mut rest: &[u8], mut write: impl FnMut(&[u8]) -> isize) {
    while !rest.is_empty() {
        match write(rest) {
            n if n > 0 => rest = &rest[n as usize..],
            n if n < 0 && errno() == libc::EINTR => {}
            _ => return,
        }
    }
}

// Best effort for a pipe /proc cannot reopen, such as one with no reader.
// A record within PIPE_BUF goes out whole or not at all, and poll said it
// fits, but another writer can fill the pipe between the poll and the
// write, and then this write blocks until a reader drains it. A tty has no
// such guarantee: poll reports room for one byte, and a blocking write
// sleeps until every byte has room. See `controlling_tty` instead.
fn write_if_room(fd: RawFd, record: &[u8]) {
    if record.len() > libc::PIPE_BUF {
        return;
    }
    while writable_now(fd) {
        if sys::write(fd, record) >= 0 || errno() != libc::EINTR {
            return;
        }
    }
}

fn reopen_nonblocking(fd: RawFd) -> Option<OwnedFd> {
    let mut path = [0u8; 32];
    let mut cursor = &mut path[..];
    write!(cursor, "/proc/self/fd/{fd}\0").ok()?;
    let path = std::ffi::CStr::from_bytes_until_nul(&path).ok()?;
    sys::open(
        path,
        libc::O_WRONLY | libc::O_NONBLOCK | libc::O_CLOEXEC | libc::O_NOCTTY,
    )
}

// /proc refuses to reopen a tty the process may not open by its owner and
// mode, such as the one su leaves on fd 2 when the account it switched to
// does not own it. When that tty is the controlling terminal, /dev/tty
// still opens it, as a private description. TIOCGSID succeeds on a tty
// only for its own session, but on a pty master it answers for the slave,
// so the tty must also be fd's own device. The device is checked again
// after the open, in case the session changed in between. Any other tty
// /proc cannot reopen loses the line, for the reason at `write_if_room`.
fn controlling_tty(fd: RawFd, device: libc::dev_t) -> Option<OwnedFd> {
    let mut session = 0;
    if !sys::ioctl(fd, libc::TIOCGSID, &mut session) || tty_device(fd) != Some(device) {
        return None;
    }
    let own = sys::open(
        c"/dev/tty",
        libc::O_WRONLY | libc::O_NONBLOCK | libc::O_CLOEXEC | libc::O_NOCTTY,
    )?;
    (tty_device(own.as_raw_fd()) == Some(device)).then_some(own)
}

fn tty_device(fd: RawFd) -> Option<libc::dev_t> {
    let mut device = 0;
    sys::ioctl(fd, libc::TIOCGDEV, &mut device).then_some(libc::dev_t::from(device))
}

fn writable_now(fd: RawFd) -> bool {
    sys::poll_out(fd)
        .is_some_and(|revents| revents & (libc::POLLERR | libc::POLLHUP | libc::POLLNVAL) == 0)
}

fn errno() -> i32 {
    std::io::Error::last_os_error().raw_os_error().unwrap_or(0)
}

#[allow(unsafe_code)]
mod sys {
    use std::ffi::CStr;
    use std::os::fd::{FromRawFd, OwnedFd, RawFd};

    pub fn file_type(fd: RawFd) -> Option<(libc::mode_t, libc::dev_t)> {
        // SAFETY: stat is plain C data, for which all zero bytes is a valid value.
        let mut st: libc::stat = unsafe { std::mem::zeroed() };
        // SAFETY: st is a live, writable stat that fstat only fills.
        let ok = unsafe { libc::fstat(fd, &raw mut st) } == 0;
        ok.then_some((st.st_mode & libc::S_IFMT, st.st_rdev))
    }

    pub fn ioctl(fd: RawFd, request: libc::Ioctl, value: &mut libc::c_uint) -> bool {
        // SAFETY: every request passed here reads or writes one int through
        // the pointer, which is live, aligned and writable.
        unsafe { libc::ioctl(fd, request, std::ptr::from_mut(value)) == 0 }
    }

    pub fn send(fd: RawFd, bytes: &[u8], flags: i32) -> isize {
        // SAFETY: send reads at most bytes.len() bytes from the live slice.
        unsafe { libc::send(fd, bytes.as_ptr().cast(), bytes.len(), flags) }
    }

    pub fn write(fd: RawFd, bytes: &[u8]) -> isize {
        // SAFETY: write reads at most bytes.len() bytes from the live slice.
        unsafe { libc::write(fd, bytes.as_ptr().cast(), bytes.len()) }
    }

    pub fn open(path: &CStr, flags: i32) -> Option<OwnedFd> {
        // SAFETY: path is NUL terminated and outlives the call.
        let raw = unsafe { libc::open(path.as_ptr(), flags) };
        // SAFETY: open just returned raw as a new fd that nothing else owns.
        (raw >= 0).then(|| unsafe { OwnedFd::from_raw_fd(raw) })
    }

    pub fn poll_out(fd: RawFd) -> Option<i16> {
        let mut pollfd = libc::pollfd {
            fd,
            events: libc::POLLOUT,
            revents: 0,
        };
        // SAFETY: pollfd is one live entry, and a zero timeout returns at once.
        let ready = unsafe { libc::poll(&raw mut pollfd, 1, 0) } == 1;
        ready.then_some(pollfd.revents)
    }

    pub fn set_errno(value: i32) {
        // SAFETY: __errno_location has no preconditions.
        let slot = unsafe { libc::__errno_location() };
        // SAFETY: the slot is this thread's errno, valid and aligned while the thread lives.
        unsafe { *slot = value };
    }

    // A child the tests spawn starts a session with no controlling
    // terminal, as su -c does, and may then take fd 2 as its terminal.
    #[cfg(test)]
    pub fn new_session() -> bool {
        // SAFETY: setsid has no preconditions.
        let session = unsafe { libc::setsid() };
        session >= 0
    }

    #[cfg(test)]
    pub fn take_controlling_tty(fd: RawFd) -> bool {
        // SAFETY: TIOCSCTTY takes an int by value, here 0: do not steal.
        new_session() && unsafe { libc::ioctl(fd, libc::TIOCSCTTY, 0) } == 0
    }

    #[cfg(test)]
    pub fn status_flags(fd: RawFd) -> i32 {
        // SAFETY: F_GETFL takes no argument and only reads the fd's flags.
        unsafe { libc::fcntl(fd, libc::F_GETFL) }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs::{File, OpenOptions};
    use std::io::Read;
    use std::os::unix::net::UnixStream;
    use std::process::{Command, ExitStatus, Stdio};
    use std::sync::mpsc;
    use std::time::{Duration, Instant};

    fn returns_promptly(fd: RawFd, record: &'static [u8]) -> bool {
        let (done, finished) = mpsc::channel();
        std::thread::spawn(move || {
            write_record(fd, record);
            let _ = done.send(());
        });
        finished.recv_timeout(Duration::from_secs(5)).is_ok()
    }

    fn flags(fd: RawFd) -> i32 {
        sys::status_flags(fd)
    }

    #[test]
    fn a_pipe_with_no_reader_drops_the_line() {
        let (reader, writer) = std::io::pipe().unwrap();
        drop(reader);
        assert!(returns_promptly(writer.as_raw_fd(), b"lost\n"));
    }

    #[test]
    fn a_full_disk_drops_the_line() {
        let full = OpenOptions::new().write(true).open("/dev/full").unwrap();
        assert!(returns_promptly(full.as_raw_fd(), b"lost\n"));
    }

    #[test]
    fn a_closed_fd_drops_the_line() {
        assert!(returns_promptly(-1, b"lost\n"));
    }

    #[test]
    fn a_pipe_nobody_drains_drops_the_line_instead_of_blocking() {
        let (_reader, writer) = std::io::pipe().unwrap();
        testing::fill(&writer);
        assert_eq!(flags(writer.as_raw_fd()) & libc::O_NONBLOCK, 0);
        assert!(returns_promptly(writer.as_raw_fd(), b"lost\n"));
    }

    #[test]
    fn a_socket_nobody_drains_drops_the_line_instead_of_blocking() {
        let (_reader, writer) = UnixStream::pair().unwrap();
        let chunk = [b'x'; 4096];
        while sys::send(writer.as_raw_fd(), &chunk, libc::MSG_DONTWAIT) > 0 {}
        assert_eq!(flags(writer.as_raw_fd()) & libc::O_NONBLOCK, 0);
        assert!(returns_promptly(writer.as_raw_fd(), b"lost\n"));
    }

    const TTY_CHILD: &str = "VIGIL_LOG_TTY_CHILD";

    fn run_child_on(test: &str, slave: &File) -> ExitStatus {
        let mut child = Command::new(std::env::current_exe().unwrap())
            .args(["--exact", test, "--test-threads=1", "--nocapture"])
            .env(TTY_CHILD, "1")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(slave.try_clone().unwrap())
            .spawn()
            .unwrap();
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            if let Some(status) = child.try_wait().unwrap() {
                return status;
            }
            if Instant::now() > deadline {
                let _ = child.kill();
                let _ = child.wait();
                panic!("the child did not exit within 10 seconds");
            }
            std::thread::sleep(Duration::from_millis(20));
        }
    }

    fn log_from_a_session_on(slave: &File) -> ExitStatus {
        run_child_on("tests::child_logs_on_its_controlling_tty", slave)
    }

    #[test]
    fn child_logs_on_its_controlling_tty() {
        if std::env::var_os(TTY_CHILD).is_none() {
            return;
        }
        assert!(sys::take_controlling_tty(libc::STDERR_FILENO));
        line(format_args!("vigil-log: {}", "on the controlling tty"));
    }

    #[test]
    fn a_controlling_tty_it_cannot_reopen_still_gets_the_line() {
        let (master, slave) = testing::pty();
        testing::lock_out(&slave);
        assert!(log_from_a_session_on(&slave).success());
        assert_eq!(flags(slave.as_raw_fd()) & libc::O_NONBLOCK, 0);
        drop(slave);
        assert_eq!(
            testing::read_until_closed(master),
            "vigil-log: on the controlling tty\r\n"
        );
    }

    #[test]
    fn a_stalled_controlling_tty_it_cannot_reopen_drops_the_line_instead_of_blocking() {
        let (_master, slave) = testing::pty();
        testing::fill(&slave);
        testing::lock_out(&slave);
        assert!(log_from_a_session_on(&slave).success());
        assert_eq!(flags(slave.as_raw_fd()) & libc::O_NONBLOCK, 0);
    }

    // The su -c shape: su calls setsid, so the tty on fd 2 is no longer
    // the controlling terminal and /dev/tty cannot reach it either.
    #[test]
    fn a_tty_it_cannot_reopen_that_is_not_the_controlling_terminal_drops_the_line() {
        let (_master, slave) = testing::pty();
        testing::lock_out(&slave);
        assert!(returns_promptly(slave.as_raw_fd(), b"lost\n"));
    }

    #[test]
    fn child_says_both_ways_in_a_new_session() {
        if std::env::var_os(TTY_CHILD).is_none() {
            return;
        }
        assert!(sys::new_session());
        line(format_args!("vigil-log: {}", "said"));
        foreground(format_args!("vigil-log: {}", "in the foreground"));
    }

    // The same su -c shape, run from fd 2 of a child in a session of its
    // own: say! drops the line and say_foreground! delivers it.
    #[test]
    fn a_tty_under_su_c_gets_the_foreground_line_that_say_drops() {
        let (master, slave) = testing::pty();
        testing::lock_out(&slave);
        assert!(run_child_on("tests::child_says_both_ways_in_a_new_session", &slave).success());
        assert_eq!(flags(slave.as_raw_fd()) & libc::O_NONBLOCK, 0);
        drop(slave);
        assert_eq!(
            testing::read_until_closed(master),
            "vigil-log: in the foreground\r\n"
        );
    }

    #[test]
    fn a_foreground_line_is_built_as_say_builds_it() {
        let long = "\u{e9}".repeat(MAX_LINE);
        let message = format!("pam: a\nb\\n\x1b[2J {long}");
        let (mut reader, writer) = std::io::pipe().unwrap();
        let before = flags(writer.as_raw_fd());
        foreground_to(writer.as_raw_fd(), format_args!("{message}"));
        assert_eq!(flags(writer.as_raw_fd()), before);
        drop(writer);
        let mut got = String::new();
        reader.read_to_string(&mut got).unwrap();
        assert_eq!(got, line_through_a_pipe(format_args!("{message}")));
    }

    // The hazard the name warns of: a full pipe holds say_foreground!
    // until someone reads, where say! drops the line.
    #[test]
    fn a_full_pipe_holds_the_foreground_line_until_it_is_read() {
        let (mut reader, writer) = std::io::pipe().unwrap();
        testing::fill(&writer);
        let fd = writer.as_raw_fd();
        let (done, finished) = mpsc::channel();
        std::thread::spawn(move || {
            foreground_to(fd, format_args!("vigil-log: {}", "waited"));
            let _ = done.send(());
        });
        assert!(finished.recv_timeout(Duration::from_millis(300)).is_err());
        let drained = std::thread::spawn(move || {
            let mut got = Vec::new();
            reader.read_to_end(&mut got).unwrap();
            got
        });
        finished.recv_timeout(Duration::from_secs(5)).unwrap();
        drop(writer);
        assert!(drained.join().unwrap().ends_with(b"xvigil-log: waited\n"));
    }

    #[test]
    fn a_line_reaches_a_pipe_whole_and_leaves_its_flags_alone() {
        let (mut reader, writer) = std::io::pipe().unwrap();
        let before = flags(writer.as_raw_fd());
        line_to(
            writer.as_raw_fd(),
            format_args!("vigil-lock: {} {}", "session", 7),
        );
        assert_eq!(flags(writer.as_raw_fd()), before);
        drop(writer);
        let mut got = String::new();
        reader.read_to_string(&mut got).unwrap();
        assert_eq!(got, "vigil-lock: session 7\n");
    }

    #[test]
    fn a_line_reaches_a_socket_whole() {
        let (mut reader, writer) = UnixStream::pair().unwrap();
        line_to(writer.as_raw_fd(), format_args!("journal {}", 1));
        drop(writer);
        let mut got = String::new();
        reader.read_to_string(&mut got).unwrap();
        assert_eq!(got, "journal 1\n");
    }

    #[test]
    fn a_regular_file_is_appended_at_its_offset_not_overwritten() {
        let path = std::env::temp_dir().join(format!("vigil-log-{}", std::process::id()));
        let mut file = OpenOptions::new()
            .create(true)
            .truncate(true)
            .read(true)
            .write(true)
            .open(&path)
            .unwrap();
        file.write_all(b"earlier\n").unwrap();
        line_to(file.as_raw_fd(), format_args!("later"));
        let got = std::fs::read_to_string(&path).unwrap();
        let _ = std::fs::remove_file(&path);
        assert_eq!(got, "earlier\nlater\n");
    }

    fn line_through_a_pipe(args: fmt::Arguments<'_>) -> String {
        let (mut reader, writer) = std::io::pipe().unwrap();
        line_to(writer.as_raw_fd(), args);
        drop(writer);
        let mut got = String::new();
        reader.read_to_string(&mut got).unwrap();
        got
    }

    #[test]
    fn a_long_line_is_cut_on_a_char_boundary_and_marked() {
        let long = "\u{e9}".repeat(MAX_LINE);
        let got = line_through_a_pipe(format_args!("x{long} tail"));
        assert!(got.len() <= MAX_LINE, "{} bytes", got.len());
        assert!(got.ends_with("\u{e9} trunc=1\n"), "{got:?}");
        assert!(!got.contains("tail"));
    }

    #[test]
    fn a_line_that_fills_the_room_exactly_is_not_marked() {
        let exact = "x".repeat(ROOM);
        assert_eq!(
            line_through_a_pipe(format_args!("{exact}")),
            format!("{exact}\n")
        );
    }

    #[test]
    fn a_newline_in_a_message_cannot_start_a_second_line() {
        assert_eq!(
            line_through_a_pipe(format_args!("pam: {}", "a\nb")),
            "pam: a\\nb\n"
        );
    }

    #[test]
    fn a_literal_backslash_n_and_a_real_newline_make_different_lines() {
        let literal = line_through_a_pipe(format_args!("pam: {}", "a\\nb"));
        let newline = line_through_a_pipe(format_args!("pam: {}", "a\nb"));
        assert_eq!(literal, "pam: a\\\\nb\n");
        assert_eq!(newline, "pam: a\\nb\n");
        assert_ne!(literal, newline);
    }

    #[test]
    fn control_characters_are_escaped_so_they_cannot_drive_the_terminal() {
        assert_eq!(
            line_through_a_pipe(format_args!("{}", "\r\x1b[2J\x7f\u{85}\t\u{e9}")),
            "\\x0d\\x1b[2J\\x7f\\u{85}\\x09\u{e9}\n"
        );
    }

    #[test]
    fn an_escape_that_does_not_fit_is_dropped_whole() {
        let fill = "x".repeat(ROOM - 1);
        let got = line_through_a_pipe(format_args!("{fill}\n"));
        assert_eq!(got, format!("{fill} trunc=1\n"));
    }

    #[test]
    fn a_line_leaves_errno_as_it_found_it() {
        let full = OpenOptions::new().write(true).open("/dev/full").unwrap();
        assert!(std::fs::File::open("/nonexistent/vigil-log").is_err());
        line_to(full.as_raw_fd(), format_args!("lost"));
        assert_eq!(
            std::io::Error::last_os_error().raw_os_error(),
            Some(libc::ENOENT)
        );
    }
}
