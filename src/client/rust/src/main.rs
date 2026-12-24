//! A gRPC client for executing FFmpeg commands remotely.
//!
//! This client connects to an `FFmpegService` gRPC server, allowing users to
//! execute FFmpeg commands as if they were running locally. It supports SSL/TLS
//! for secure communication, authentication via a bearer token, and a retry
//! mechanism for transient network issues.
//!
//! The arguments are sent as an exact argv list, so values containing spaces,
//! quotes or other special characters reach the remote FFmpeg unchanged. A
//! shell-quoted command string is sent alongside for older servers.
//!
//! The client behaves like the local process it stands in for: its stdin is
//! forwarded to the remote process once that runs (so e.g. the "q" Jellyfin
//! writes to stop ffmpeg gracefully works), SIGINT and SIGTERM are passed on,
//! and the remote process runs in the client's working directory if the
//! worker has that directory too.
//!
//! Settings are read from a `grpc-ffmpeg.conf` file (`KEY=VALUE` lines) next
//! to the client (see [`config_file`]), or the file named by
//! `GRPC_FFMPEG_CONFIG`. Environment variables override the file. Each can be
//! given under its own name or, where that name could mean something else in
//! the caller's environment, with the prefix `GRPC_FFMPEG_` (which wins):
//! - `GRPC_HOST`: Hostname or IP of the gRPC server (default: "ffmpeg-workers")
//! - `GRPC_PORT`: Port of the gRPC server (default: "50051")
//! - `USE_SSL`: "true" or "false" to enable/disable SSL/TLS (default: "false")
//! - `CERTIFICATE_PATH`: Path to the CA certificate the worker's certificate is
//!   checked against if `USE_SSL` is "true" (default: "server.crt")
//! - `AUTH_TOKEN`: Bearer token for authentication (default: none)
//! - `FALLBACK_DIR`: Directory with local binaries of the same names; used when
//!   no worker is reachable, the token is rejected, or the settings cannot be
//!   used (default: none)
//! - `RETRIES`: Attempts while no worker is reachable or all are busy (default: 5)
//! - `CONNECT_TIMEOUT`: Seconds to wait for a connection per attempt, including
//!   the TLS handshake; 0 for no limit (default: 10)
//! - `LOG_FILE`: File or named pipe (FIFO) to write an activity log to: each
//!   command with its exit code, the client's own messages, and the end of
//!   ffmpeg's stderr for failed commands (default: none). A FIFO is written
//!   without blocking; lines are dropped while nobody reads it.
//! - `CLASS_ADDRESSES` (experimental): worker pools per hardware class, e.g.
//!   `nvidia=workers-nvidia:50051;intel=workers-intel:50051`. Each command is
//!   classified from its own arguments (see [`hardware_class`]) and sent to its
//!   class's address; commands without hardware arguments, or of a class
//!   without an entry, go to `GRPC_HOST`/`GRPC_PORT` (default: none).

use futures_util::stream::{self, Stream, StreamExt};
use std::borrow::Cow;
use std::collections::HashMap;
use std::env;
use std::error::Error;
use std::ffi::OsString;
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::sync::{mpsc, oneshot, watch, Mutex};
use tokio::time::sleep;
use tonic::metadata::{Ascii, MetadataValue};
use tonic::service::interceptor::InterceptedService;
use tonic::service::Interceptor;
use tonic::transport::{Certificate, Channel, ClientTlsConfig, Uri};
use tonic::{Request, Status, Streaming};

// Import the generated protobuf and gRPC service definitions.
use ffmpeg::f_fmpeg_service_client::FFmpegServiceClient;
use ffmpeg::{CommandRequest, CommandResponse, ExecuteRequest, SignalRequest};

/// The `ffmpeg` module contains the generated Rust code from `ffmpeg.proto`.
pub mod ffmpeg {
    tonic::include_proto!("ffmpeg");
}

const CONFIG_FILE_NAME: &str = "grpc-ffmpeg.conf";
/// Settings can be given as environment variables with this prefix, which
/// no other program reads or sets.
const ENV_PREFIX: &str = "GRPC_FFMPEG_";

/// Size at which the activity log is rotated to `<file>.1`.
const LOG_MAX_BYTES: u64 = 1024 * 1024;
/// How much of ffmpeg's stderr is kept for the activity log.
const STDERR_TAIL_BYTES: usize = 4096;

/// The activity log (see `LOG_FILE`), set up once in `main`.
static ACTIVITY_LOG: OnceLock<Option<ActivityLog>> = OnceLock::new();
/// The end of the remote process's stderr, for the activity log.
static STDERR_TAIL: std::sync::Mutex<Vec<u8>> = std::sync::Mutex::new(Vec::new());

struct ActivityLog {
    path: PathBuf,
    /// "[pid] ffmpeg", so lines of concurrent commands can be told apart.
    prefix: String,
}

/// Longest wait between two attempts.
const MAX_RETRY_DELAY: Duration = Duration::from_secs(5);
/// After a run found no worker reachable, later runs within this time go to
/// the fallback right away instead of waiting through the retries again (e.g.
/// the dozens of ffmpeg calls of Jellyfin's startup while the workers are down).
const UNREACHABLE_GRACE: Duration = Duration::from_secs(20);

/// HTTP/2 pings on the connection of a call, and how long the answer may
/// take. A worker that stops answering (its node died, a load balancer keeps
/// the connection without a backend) is given up after the sum of the two;
/// before the command has started that means the next attempt or the
/// fallback. Workers accept pings this often.
const KEEP_ALIVE: Duration = Duration::from_secs(20);
const KEEP_ALIVE_TIMEOUT: Duration = Duration::from_secs(10);
/// For workers from before the `Execute` method: they still had gRPC's
/// default, which treats pings more often than every five minutes as abuse.
const LEGACY_KEEP_ALIVE: Duration = Duration::from_secs(300);
/// How long a worker has to answer a call before stdin is forwarded anyway.
/// Current workers answer at once and say that they announce the start of
/// the command, which is then waited for; an older one may be silent because
/// its command already runs and waits for its input.
const STDIN_GRACE: Duration = Duration::from_secs(2);
/// How long passing a signal on to the worker may take.
const SIGNAL_TIMEOUT: Duration = Duration::from_secs(3);
/// Response header in which workers list what they support (see ffmpeg.proto).
const FEATURES_HEADER: &str = "x-grpc-ffmpeg-features";
/// Output chunks that may wait to be written before reading from the worker
/// pauses.
const OUTPUT_QUEUE: usize = 32;

/// Longest line written to the activity log. Writes of up to PIPE_BUF (4096)
/// bytes to a FIFO are atomic, so lines of concurrent commands never mix.
const LOG_MAX_LINE_BYTES: usize = 4000;

/// Appends a line to the activity log, if one is configured. Failures are
/// ignored: logging must never break or slow down a command.
fn log_activity(message: &str) {
    let Some(Some(log)) = ACTIVITY_LOG.get() else {
        return;
    };
    // One line per message, whatever it contains: file names and messages
    // from the worker are not ours to trust
    let mut line = format!("{} {} {}", utc_timestamp(), log.prefix, escape_control(message));
    if line.len() > LOG_MAX_LINE_BYTES {
        let mut cut = LOG_MAX_LINE_BYTES - 3;
        while !line.is_char_boundary(cut) {
            cut -= 1;
        }
        line.truncate(cut);
        line.push('…');
    }
    line.push('\n');

    #[cfg(unix)]
    {
        use std::os::unix::fs::{FileTypeExt, OpenOptionsExt};
        if std::fs::metadata(&log.path).is_ok_and(|m| m.file_type().is_fifo()) {
            // Non-blocking: fails right away if nobody reads the pipe (ENXIO)
            // or its buffer is full (EAGAIN); the line is dropped then.
            if let Ok(mut pipe) = std::fs::OpenOptions::new()
                .write(true)
                .custom_flags(libc::O_NONBLOCK)
                .open(&log.path)
            {
                let _ = pipe.write_all(line.as_bytes());
            }
            return;
        }
    }

    if std::fs::metadata(&log.path).is_ok_and(|m| m.len() > LOG_MAX_BYTES) {
        let mut rotated = log.path.clone().into_os_string();
        rotated.push(".1");
        let _ = std::fs::rename(&log.path, rotated);
    }
    let mut options = std::fs::OpenOptions::new();
    options.create(true).append(true);
    #[cfg(unix)]
    {
        // Command lines can carry credentials: a new log is the user's alone
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    // One write per line in append mode keeps concurrent writers' lines whole
    if let Ok(mut file) = options.open(&log.path) {
        let _ = file.write_all(line.as_bytes());
    }
}

/// Prints a message of the client itself to stderr and the activity log.
macro_rules! diag {
    ($($arg:tt)*) => {{
        let message = format!($($arg)*);
        // Not eprintln!, which panics when stderr cannot be written: a caller
        // that closed it still gets its command run
        let _ = writeln!(io::stderr(), "{}", message);
        log_activity(&message);
    }};
}

/// Text for one line of the log: control characters (a newline in a file
/// name, an escape sequence in a message from the worker) become `\xNN`.
fn escape_control(text: &str) -> Cow<'_, str> {
    if !text.chars().any(char::is_control) {
        return Cow::Borrowed(text);
    }
    let mut escaped = String::with_capacity(text.len() + 8);
    for c in text.chars() {
        if c.is_control() {
            escaped.push_str(&format!("\\x{:02x}", c as u32));
        } else {
            escaped.push(c);
        }
    }
    Cow::Owned(escaped)
}

/// Masks the `user:password` of URLs (`scheme://user:password@host/...`).
fn redact_credentials(text: &str) -> Cow<'_, str> {
    let mut redacted = String::new();
    let (mut copied, mut searched) = (0, 0);
    while let Some(found) = text[searched..].find("://") {
        let start = searched + found + 3;
        let end = text[start..]
            .find(|c: char| matches!(c, '/' | '@' | '\'' | '"') || c.is_whitespace())
            .map(|offset| start + offset);
        searched = start;
        if let Some(at) = end.filter(|&at| at > start && text[at..].starts_with('@')) {
            redacted.push_str(&text[copied..start]);
            redacted.push_str("***");
            copied = at;
        }
    }
    if copied == 0 {
        return Cow::Borrowed(text);
    }
    redacted.push_str(&text[copied..]);
    Cow::Owned(redacted)
}

/// Keeps the last `STDERR_TAIL_BYTES` of the remote stderr.
fn remember_stderr(data: &[u8]) {
    if !matches!(ACTIVITY_LOG.get(), Some(Some(_))) {
        return;
    }
    let mut tail = STDERR_TAIL.lock().unwrap_or_else(|e| e.into_inner());
    tail.extend_from_slice(data);
    let excess = tail.len().saturating_sub(STDERR_TAIL_BYTES);
    tail.drain(..excess);
}

/// Logs the last lines of the remote stderr, one log line each.
fn log_stderr_tail() {
    let tail = STDERR_TAIL.lock().unwrap_or_else(|e| e.into_inner());
    let text = String::from_utf8_lossy(&tail);
    // ffmpeg ends progress lines with \r
    let lines: Vec<&str> = text
        .split(['\n', '\r'])
        .map(str::trim_end)
        .filter(|line| !line.is_empty())
        .collect();
    for line in &lines[lines.len().saturating_sub(10)..] {
        log_activity(&format!("  stderr: {}", line));
    }
}

/// Current UTC time as "YYYY-MM-DD HH:MM:SS".
fn utc_timestamp() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0);
    let (days, rem) = (secs.div_euclid(86_400), secs.rem_euclid(86_400));
    // Civil date from days since 1970-01-01 (Howard Hinnant's algorithm)
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!(
        "{:04}-{:02}-{:02} {:02}:{:02}:{:02}",
        year,
        month,
        day,
        rem / 3600,
        rem % 3600 / 60,
        rem % 60
    )
}

/// Shortens long command lines (transcodes) for the activity log, and masks
/// the credentials of URLs in them.
fn preview(args: &[String]) -> String {
    const MAX: usize = 400;
    let line = args.iter().map(|a| shell_quote(a)).collect::<Vec<_>>().join(" ");
    let line = redact_credentials(&line);
    match line.char_indices().nth(MAX) {
        Some((cut, _)) => format!("{}…", &line[..cut]),
        None => line.into_owned(),
    }
}

/// Client settings.
struct Config {
    host: String,
    port: String,
    use_ssl: bool,
    certificate_path: PathBuf,
    /// The token to send, if one is configured.
    auth_token: Option<String>,
    fallback_dir: Option<PathBuf>,
    log_file: Option<PathBuf>,
    retries: u32,
    /// `None`: no limit.
    connect_timeout: Option<Duration>,
    /// Worker address (host, port) per hardware class, see `CLASS_ADDRESSES`.
    class_addresses: HashMap<String, (String, String)>,
    /// Settings that cannot be used and have no safe meaning, such as a
    /// `USE_SSL` that is neither yes nor no. The command is then not sent
    /// anywhere (it runs on the fallback, if there is one).
    errors: Vec<String>,
    /// Things the user should know that do not keep the command from running.
    warnings: Vec<String>,
}

impl Config {
    /// Reads the config file (if any), with environment variables taking
    /// precedence over its values.
    fn load(argv0: &Path) -> Config {
        let mut warnings = Vec::new();
        let mut errors = Vec::new();
        let mut file_values = HashMap::new();
        let mut config_dir = None;
        if let Some(path) = config_file(argv0, &mut warnings) {
            match std::fs::read(&path) {
                Ok(bytes) => {
                    // Lossy: one stray byte must not make every setting vanish
                    file_values = parse_config(&String::from_utf8_lossy(&bytes));
                    config_dir = path.parent().map(Path::to_path_buf);
                }
                Err(error) => warnings.push(format!(
                    "Cannot read the config file {}: {}",
                    path.display(),
                    error
                )),
            }
        }
        // An empty value is no value, wherever it is found: an empty
        // variable does not hide what the file says
        let from_env = |key: &str| {
            [ENV_PREFIX, ""].iter().find_map(|prefix| {
                let value = env::var_os(format!("{}{}", prefix, key))?;
                let value = value.to_string_lossy().trim().to_string();
                (!value.is_empty()).then_some(value)
            })
        };
        let get = |key: &str| {
            from_env(key).or_else(|| file_values.get(key).filter(|v| !v.is_empty()).cloned())
        };
        let get_or = |key: &str, default: &str| get(key).unwrap_or_else(|| default.to_string());
        let mut number = |key: &str, default: u64| match get(key) {
            None => default,
            Some(value) => value.parse().unwrap_or_else(|_| {
                warnings.push(format!("{}={} is not a number, using {}", key, value, default));
                default
            }),
        };
        let retries = number("RETRIES", 5).clamp(1, u64::from(u32::MAX)) as u32;
        let connect_timeout = match number("CONNECT_TIMEOUT", 10) {
            0 => None,
            seconds => Some(Duration::from_secs(seconds)),
        };

        let use_ssl = match get("USE_SSL") {
            None => false,
            Some(value) => parse_bool(&value).unwrap_or_else(|| {
                // Not a guess: "no TLS" for USE_SSL=enabled would send the
                // token in the clear without anyone noticing
                errors.push(format!("USE_SSL={} is not a yes/no value, use true or false", value));
                false
            }),
        };
        let auth_token = get("AUTH_TOKEN");
        if auth_token.as_ref().is_some_and(|token| !token.bytes().all(|b| (0x20..0x7f).contains(&b))) {
            errors.push("AUTH_TOKEN contains characters that cannot be sent in a gRPC header".to_string());
        }
        let port = get_or("GRPC_PORT", "50051");
        Config {
            host: get_or("GRPC_HOST", "ffmpeg-workers"),
            class_addresses: get("CLASS_ADDRESSES")
                .map(|value| parse_class_addresses(&value, &port))
                .unwrap_or_default(),
            port,
            use_ssl,
            certificate_path: beside_config(
                config_dir.as_deref(),
                &get_or("CERTIFICATE_PATH", "server.crt"),
            ),
            auth_token,
            fallback_dir: get("FALLBACK_DIR").map(PathBuf::from),
            log_file: get("LOG_FILE").map(PathBuf::from),
            retries,
            connect_timeout,
            errors,
            warnings,
        }
    }
}

/// A yes/no setting; `None` for anything that is not clearly one of the two.
fn parse_bool(value: &str) -> Option<bool> {
    match value.trim().to_ascii_lowercase().as_str() {
        "true" | "1" | "yes" | "on" => Some(true),
        "false" | "0" | "no" | "off" => Some(false),
        _ => None,
    }
}

/// A path from the settings. A relative one is looked for next to the config
/// file first: the working directory is whatever the caller happens to be in.
fn beside_config(config_dir: Option<&Path>, path: &str) -> PathBuf {
    let path = PathBuf::from(path);
    if path.is_relative() {
        if let Some(beside) = config_dir.map(|dir| dir.join(&path)).filter(|p| p.exists()) {
            return beside;
        }
    }
    path
}

/// Finds the config file: `GRPC_FFMPEG_CONFIG` if set, otherwise
/// `grpc-ffmpeg.conf` in the directory the client was invoked from (where e.g.
/// the `ffmpeg` symlink lives), then in the directory of the binary itself.
fn config_file(argv0: &Path, warnings: &mut Vec<String>) -> Option<PathBuf> {
    if let Some(path) = env::var_os("GRPC_FFMPEG_CONFIG").filter(|path| !path.is_empty()) {
        return Some(PathBuf::from(path));
    }
    let invoked_dir = argv0
        .parent()
        .filter(|dir| !dir.as_os_str().is_empty())
        .map(Path::to_path_buf);
    let binary_dir = env::current_exe()
        .ok()
        .and_then(|exe| exe.parent().map(Path::to_path_buf));
    invoked_dir
        .into_iter()
        .chain(binary_dir)
        .map(|dir| dir.join(CONFIG_FILE_NAME))
        .find(|path| path.is_file() && is_ours_to_trust(path, warnings))
}

/// Whether a config file found next to the client may be used. In a directory
/// that everyone can write to (a client linked into /tmp, say) anyone can
/// leave one, and a config decides which local binary the fallback runs: there
/// only a file of the user's own, or root's, counts.
#[cfg(unix)]
fn is_ours_to_trust(path: &Path, warnings: &mut Vec<String>) -> bool {
    use std::os::unix::fs::MetadataExt;
    let directory = path.parent().unwrap_or(Path::new("."));
    let Ok(directory) = std::fs::metadata(directory) else {
        return true;
    };
    if directory.mode() & 0o002 == 0 {
        return true;
    }
    // SAFETY: geteuid has no preconditions.
    let user = unsafe { libc::geteuid() };
    let owned = |metadata: std::io::Result<std::fs::Metadata>| {
        metadata.is_ok_and(|m| m.uid() == user || m.uid() == 0)
    };
    // The file, and the link to it if it is one
    if owned(std::fs::metadata(path)) && owned(std::fs::symlink_metadata(path)) {
        return true;
    }
    warnings.push(format!(
        "Ignoring {}: its directory is writable by everyone and the file belongs to someone else",
        path.display()
    ));
    false
}

#[cfg(not(unix))]
fn is_ours_to_trust(_path: &Path, _warnings: &mut Vec<String>) -> bool {
    true
}

/// Parses `KEY=VALUE` lines. Blank lines and lines starting with `#` are
/// ignored; so is a comment after a value (` # ...`). Values may be wrapped in
/// single or double quotes, which keeps a ` #` inside them.
fn parse_config(text: &str) -> HashMap<String, String> {
    // Editors on Windows like to start a file with a byte order mark
    text.trim_start_matches('\u{feff}')
        .lines()
        .filter(|line| !line.trim().is_empty() && !line.trim_start().starts_with('#'))
        .filter_map(|line| line.split_once('='))
        .map(|(key, value)| (key.trim().to_string(), config_value(value)))
        .collect()
}

/// The value of a config line, without quotes or a trailing comment.
fn config_value(raw: &str) -> String {
    let value = raw.trim();
    for quote in ['"', '\''] {
        let Some(rest) = value.strip_prefix(quote) else {
            continue;
        };
        // "value" or "value" # comment
        if let Some(end) = rest.find(quote) {
            let after = rest[end + 1..].trim_start();
            if after.is_empty() || after.starts_with('#') {
                return rest[..end].to_string();
            }
        }
        if let Some(inner) = rest.strip_suffix(quote) {
            return inner.to_string();
        }
    }
    // A comment starts at a # that follows whitespace: "abc#def" is a value
    let comment = raw
        .char_indices()
        .find(|&(at, c)| c == '#' && raw[..at].ends_with(char::is_whitespace));
    match comment {
        Some((at, _)) => raw[..at].trim().to_string(),
        None => value.to_string(),
    }
}

/// Parses `CLASS_ADDRESSES`: `class=host[:port]` entries separated by `;` (or
/// `,`). Class names are case-insensitive; a missing port means `default_port`.
/// Malformed entries are skipped.
fn parse_class_addresses(value: &str, default_port: &str) -> HashMap<String, (String, String)> {
    value
        .split([';', ','])
        .filter_map(|entry| entry.split_once('='))
        .filter_map(|(class, address)| {
            let (class, address) = (class.trim().to_ascii_lowercase(), address.trim());
            // "[::1]:50051", "[::1]", "host:50051", "host"
            let (host, port) = match address.rsplit_once(':') {
                Some((host, port))
                    if !port.is_empty()
                        && port.chars().all(|c| c.is_ascii_digit())
                        && (!host.contains(':') || host.ends_with(']')) =>
                {
                    (host, port)
                }
                _ => (address, default_port),
            };
            let host = host.trim_start_matches('[').trim_end_matches(']');
            (!class.is_empty() && !host.is_empty()).then(|| (class, (host.to_string(), port.to_string())))
        })
        .collect()
}

/// The hardware class a command needs, from the devices it initializes:
/// `-init_hw_device cuda…` is "nvidia"; `qsv…`, or `vaapi…` with an Intel
/// driver (`driver=iHD`/`i965`, as Jellyfin derives QSV from VAAPI on Linux), is
/// "intel". Without a hardware device, an `*_nvenc`/`*_qsv` encoder decides.
/// Anything else (software commands, probes, AMD VAAPI) has no class.
fn hardware_class(args: &[String]) -> Option<&'static str> {
    let mut class = None;
    for pair in args.windows(2) {
        if pair[0] != "-init_hw_device" {
            continue;
        }
        // type[=name][:device[,key=value...]] or type[=name]@source
        let device = pair[1].as_str();
        let kind = device.split(['=', ':', '@', ',']).next().unwrap_or(device);
        match kind {
            // The CUDA device is what needs the NVIDIA GPU, whatever else is set up
            "cuda" => return Some("nvidia"),
            "qsv" => class = Some("intel"),
            "vaapi" if device.contains("driver=iHD") || device.contains("driver=i965") => {
                class = Some("intel")
            }
            _ => {}
        }
    }
    class.or_else(|| {
        let is_codec_option = |option: &str| {
            option == "-c" || option == "-vcodec" || option.starts_with("-c:") || option.starts_with("-codec")
        };
        args.windows(2).find_map(|pair| {
            let (option, arg) = (&pair[0], &pair[1]);
            if !is_codec_option(option) {
                None
            } else if arg.ends_with("_nvenc") || arg.ends_with("_cuvid") {
                Some("nvidia")
            } else if arg.ends_with("_qsv") {
                Some("intel")
            } else {
                None
            }
        })
    })
}

/// Quotes an argument for a POSIX shell, identical to Python's `shlex.quote`,
/// so the server's `shlex.split` recovers the exact argument.
fn shell_quote(arg: &str) -> String {
    if arg.is_empty() {
        return "''".to_string();
    }
    let is_safe = |c: char| c.is_ascii_alphanumeric() || "_@%+=:,./-".contains(c);
    if arg.chars().all(is_safe) {
        return arg.to_string();
    }
    format!("'{}'", arg.replace('\'', "'\"'\"'"))
}

/// Where the client keeps what it remembers between runs: a directory only
/// the user can write to. Not the temp directory itself, where a file of a
/// known name can be planted by anyone, or be a link to somewhere else.
#[cfg(unix)]
fn state_dir() -> Option<PathBuf> {
    use std::os::unix::fs::{DirBuilderExt, MetadataExt};
    // SAFETY: geteuid has no preconditions.
    let user = unsafe { libc::geteuid() };
    let dir = match env::var_os("XDG_RUNTIME_DIR").filter(|dir| !dir.is_empty()) {
        Some(runtime) => PathBuf::from(runtime).join("grpc-ffmpeg"),
        None => env::temp_dir().join(format!("grpc-ffmpeg-{}", user)),
    };
    let _ = std::fs::DirBuilder::new().mode(0o700).create(&dir);
    // Ours, a real directory, and closed to others: or nothing is remembered
    let metadata = std::fs::symlink_metadata(&dir).ok()?;
    (metadata.is_dir() && metadata.uid() == user && metadata.mode() & 0o077 == 0).then_some(dir)
}

/// The temp directory is the user's own on Windows.
#[cfg(not(unix))]
fn state_dir() -> Option<PathBuf> {
    Some(env::temp_dir())
}

/// Marker file whose modification time records when the workers at this
/// address were last found unreachable.
fn unreachable_marker(config: &Config) -> Option<PathBuf> {
    let address: String = format!("{}_{}", config.host, config.port)
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() || c == '.' || c == '-' { c } else { '_' })
        .collect();
    Some(state_dir()?.join(format!("grpc-ffmpeg-unreachable-{}", address)))
}

/// How long ago the workers were found unreachable, if within `UNREACHABLE_GRACE`.
fn recently_unreachable(marker: &Path) -> Option<Duration> {
    let metadata = std::fs::symlink_metadata(marker).ok()?;
    if !metadata.is_file() {
        return None;
    }
    let age = metadata.modified().ok()?.elapsed().ok()?;
    (age <= UNREACHABLE_GRACE).then_some(age)
}

/// Records that the workers were just found unreachable.
fn mark_unreachable(marker: &Path) {
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create(true).truncate(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600).custom_flags(libc::O_NOFOLLOW);
    }
    if let Ok(file) = options.open(marker) {
        let _ = file.set_modified(SystemTime::now());
    }
}

/// Delay before attempt `attempt + 1`: 1s, 2s, 4s, ..., at most `MAX_RETRY_DELAY`.
fn retry_delay(attempt: u32) -> Duration {
    (Duration::from_secs(1) * 2u32.saturating_pow(attempt)).min(MAX_RETRY_DELAY)
}

/// The host as written in a URI: IPv6 addresses in brackets.
fn uri_host(host: &str) -> String {
    if host.contains(':') && !host.starts_with('[') {
        format!("[{}]", host)
    } else {
        host.to_string()
    }
}

/// An error with everything that caused it: "transport error" alone says
/// nothing, "transport error: invalid peer certificate: UnknownIssuer" does.
fn error_chain(error: &(dyn Error + 'static)) -> String {
    let mut text = error.to_string();
    let mut source = error.source();
    while let Some(cause) = source {
        let cause_text = cause.to_string();
        if !text.contains(&cause_text) {
            text.push_str(": ");
            text.push_str(&cause_text);
        }
        source = cause.source();
    }
    text
}

/// What a failed call says, for messages to the user.
fn describe(status: &Status) -> String {
    let mut text = status.message().to_string();
    // The connection failed; the message alone is just "transport error".
    // Add what caused it, without repeating what the message already says.
    if let Some(source) = status.source() {
        for part in error_chain(source).split(": ") {
            if !text.contains(part) {
                if !text.is_empty() {
                    text.push_str(": ");
                }
                text.push_str(part);
            }
        }
    }
    text
}

/// Adds the token to every call.
#[derive(Clone)]
struct Auth(Option<MetadataValue<Ascii>>);

impl Interceptor for Auth {
    fn call(&mut self, mut request: Request<()>) -> Result<Request<()>, Status> {
        if let Some(token) = &self.0 {
            request.metadata_mut().insert("authorization", token.clone());
        }
        Ok(request)
    }
}

type Client = FFmpegServiceClient<InterceptedService<Channel, Auth>>;

/// Why no connection could be made.
enum ConnectError {
    /// The settings cannot be used (an address that is none, a certificate
    /// that cannot be read). Trying again would not help.
    Setup(anyhow::Error),
    /// The worker did not answer, or not as expected.
    Unreachable(String),
}

/// Connects to the worker: TCP, the TLS handshake if TLS is used, and the
/// start of HTTP/2, all within `CONNECT_TIMEOUT`.
async fn connect(config: &Config, keep_alive: Duration) -> Result<Channel, ConnectError> {
    // The URI parser takes "host:abc" as well, and then means port 80
    if !config.port.parse::<u16>().is_ok_and(|port| port != 0) {
        return Err(ConnectError::Setup(anyhow::anyhow!(
            "{:?} is not a port number",
            config.port
        )));
    }
    let scheme = if config.use_ssl { "https" } else { "http" };
    let address = format!("{}://{}:{}", scheme, uri_host(&config.host), config.port);
    let uri: Uri = address.parse().map_err(|error| {
        ConnectError::Setup(anyhow::anyhow!("{:?} is not a usable worker address: {}", address, error))
    })?;

    let mut endpoint = Channel::builder(uri)
        .tcp_keepalive(Some(Duration::from_secs(60)))
        .http2_keep_alive_interval(keep_alive)
        .keep_alive_timeout(KEEP_ALIVE_TIMEOUT);
    if let Some(limit) = config.connect_timeout {
        endpoint = endpoint.connect_timeout(limit);
    }

    if config.use_ssl {
        let path = &config.certificate_path;
        let pem = tokio::fs::read(path).await.map_err(|error| {
            ConnectError::Setup(anyhow::anyhow!("Failed to read certificate {}: {}", path.display(), error))
        })?;
        let tls_config = ClientTlsConfig::new()
            .ca_certificate(Certificate::from_pem(pem))
            .domain_name(config.host.trim_start_matches('[').trim_end_matches(']'));
        endpoint = endpoint.tls_config(tls_config).map_err(|error| {
            ConnectError::Setup(anyhow::anyhow!("TLS cannot be set up: {}", error_chain(&error)))
        })?;
    }

    let connecting = endpoint.connect();
    let connected = match config.connect_timeout {
        Some(limit) => tokio::time::timeout(limit, connecting).await.map_err(|_| {
            ConnectError::Unreachable(format!("no connection within {} seconds", limit.as_secs()))
        })?,
        None => connecting.await,
    };
    connected.map_err(|error| ConnectError::Unreachable(error_chain(&error)))
}

/// Local stdin, read on a background thread and shared by all attempts. The
/// thread only starts once the command runs remotely (see `execute_requests`),
/// so nothing is consumed from stdin if the command is retried or ends up
/// running locally instead.
type StdinReceiver = Arc<OnceLock<Mutex<mpsc::Receiver<Vec<u8>>>>>;

/// Reads stdin on a dedicated thread (a blocking read cannot be cancelled)
/// and forwards it with backpressure. EOF closes the channel.
fn spawn_stdin_reader() -> Mutex<mpsc::Receiver<Vec<u8>>> {
    let (tx, rx) = mpsc::channel::<Vec<u8>>(16);
    std::thread::spawn(move || {
        let mut stdin = io::stdin().lock();
        let mut buf = vec![0u8; 64 * 1024];
        loop {
            match stdin.read(&mut buf) {
                Ok(0) => break,
                Ok(n) => {
                    if tx.blocking_send(buf[..n].to_vec()).is_err() {
                        break;
                    }
                }
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(_) => break,
            }
        }
    });
    Mutex::new(rx)
}

/// Whether the remote process may read stdin, as far as its arguments tell.
/// ffprobe, mediainfo and `ffmpeg -nostdin` do not unless an input names
/// stdin: forwarding it to them anyway would take it away from whatever the
/// caller meant it for (the rest of a `while read` loop, for example).
fn wants_stdin(command: &str, args: &[String]) -> bool {
    let is_stdin = |arg: &String| {
        arg == "-"
            || arg.contains("pipe:")
            || arg.contains("fd:")
            || ["/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"].iter().any(|path| arg.ends_with(path))
    };
    if command != "ffmpeg" {
        return args.iter().any(is_stdin);
    }
    // ffmpeg reads keys ("q" to stop) from stdin unless told not to. As an
    // input stdin follows -i; a "-" elsewhere is an output, i.e. stdout.
    !args.iter().any(|arg| arg == "-nostdin")
        || args.windows(2).any(|pair| pair[0] == "-i" && is_stdin(&pair[1]))
}

/// The request stream for `Execute`: the command, followed by stdin data if
/// the command reads stdin. The stream ends (half-closing the call, which
/// closes the remote stdin) when stdin reaches EOF, or right away without it.
///
/// Stdin is only read once `started` says the command runs: a call that fails
/// before that leaves stdin untouched for the next attempt or the fallback.
fn execute_requests(
    request: CommandRequest,
    stdin: Option<StdinReceiver>,
    started: watch::Receiver<bool>,
) -> impl Stream<Item = ExecuteRequest> + Send + 'static {
    let first = ExecuteRequest {
        request: Some(request),
        stdin: Vec::new(),
    };
    let forwarded = stream::unfold((stdin, Some(started)), |(stdin, started)| async move {
        let stdin = stdin?;
        if let Some(mut started) = started {
            // An error means the call ended without the command starting
            started.wait_for(|started| *started).await.ok()?;
        }
        let data = stdin
            .get_or_init(spawn_stdin_reader)
            .lock()
            .await
            .recv()
            .await?;
        Some((
            ExecuteRequest {
                request: None,
                stdin: data,
            },
            (Some(stdin), None),
        ))
    });
    stream::once(async move { first }).chain(forwarded)
}

/// How a remote run ended.
enum Outcome {
    /// The command ran (or failed) remotely with this exit code.
    Exited(i32),
    /// The command never started remotely and should run on the local
    /// fallback, for the given reason.
    Fallback(String),
}

/// A call the worker answered: its first message, and the stream of the rest.
type Started = (CommandResponse, Streaming<CommandResponse>);

/// Sends the command and waits for the worker's first message: the command
/// then runs, or its outcome is known. `None` if the worker ended the call
/// without a word. An error means
/// the command did not start.
async fn start(
    client: &mut Client,
    request: CommandRequest,
    legacy: bool,
    stdin: Option<&StdinReceiver>,
) -> Result<Option<Started>, Status> {
    let (first, stream) = if legacy {
        let mut stream = client.execute_command(Request::new(request)).await?.into_inner();
        (stream.message().await?, stream)
    } else {
        let (started, wait_for_start) = watch::channel(false);
        let call = client.execute(execute_requests(request, stdin.cloned(), wait_for_start));
        tokio::pin!(call);
        let response = tokio::select! {
            response = &mut call => response?,
            _ = sleep(STDIN_GRACE) => {
                // No answer yet. A current worker would have answered, so this
                // may be an older one whose command runs and waits for stdin.
                let _ = started.send(true);
                call.await?
            }
        };
        let announces_start = response
            .metadata()
            .get(FEATURES_HEADER)
            .and_then(|features| features.to_str().ok())
            .is_some_and(|features| features.split(',').any(|feature| feature.trim() == "started"));
        if !announces_start {
            let _ = started.send(true);
        }
        let mut stream = response.into_inner();
        let first = stream.message().await?;
        let _ = started.send(true);
        (first, stream)
    };
    Ok(first.map(|first| (first, stream)))
}

/// The settings do not allow sending the command anywhere: it runs on the
/// fallback if there is one, so that a mistake in them does not take ffmpeg
/// away from the caller altogether.
fn setup_failure(config: &Config, error: anyhow::Error) -> Result<Outcome, anyhow::Error> {
    if config.fallback_dir.is_some() {
        Ok(Outcome::Fallback(format!("unusable settings: {}", error)))
    } else {
        Err(error)
    }
}

/// The argv as bytes, if `args` (text) cannot carry it exactly.
fn exact_argv(command: &str, args: &[OsString]) -> Vec<Vec<u8>> {
    #[cfg(unix)]
    {
        use std::os::unix::ffi::OsStrExt;
        if args.iter().any(|arg| arg.to_str().is_none()) {
            return std::iter::once(command.as_bytes().to_vec())
                .chain(args.iter().map(|arg| arg.as_bytes().to_vec()))
                .collect();
        }
    }
    let _ = (command, args);
    Vec::new()
}

/// The working directory, for the worker to run the command in if it has the
/// same directory.
fn working_directory() -> Vec<u8> {
    let Ok(directory) = env::current_dir() else {
        return Vec::new();
    };
    #[cfg(unix)]
    {
        use std::os::unix::ffi::OsStrExt;
        directory.as_os_str().as_bytes().to_vec()
    }
    #[cfg(not(unix))]
    {
        directory.to_string_lossy().into_owned().into_bytes()
    }
}

/// An id for this run that nobody else can guess (it names the run when a
/// signal is passed on). The standard library seeds its hashers from the
/// system's random source, which makes them a source of random numbers.
fn random_id() -> String {
    use std::hash::{BuildHasher, Hasher};
    let random = || {
        let mut hasher = std::collections::hash_map::RandomState::new().build_hasher();
        hasher.write_u32(std::process::id());
        hasher.finish()
    };
    format!("{:016x}{:016x}", random(), random())
}

/// The running remote command, for passing signals on to it.
#[derive(Clone)]
struct Remote {
    client: Client,
    id: String,
}

type SharedRemote = Arc<std::sync::Mutex<Option<Remote>>>;

/// Executes the command on the remote server.
///
/// Retries with exponential backoff while the server is unavailable or all
/// its ffmpeg slots are busy, but only until the command has started:
/// re-running a partially streamed command would duplicate its output. Each
/// attempt opens a new connection, so behind a load balancer a retry can land
/// on a different worker.
async fn run_command(
    command: &str,
    args: &[String],
    raw_args: &[OsString],
    config: &Config,
    remote: &SharedRemote,
) -> Result<Outcome, anyhow::Error> {
    if let Some(error) = config.errors.first() {
        return setup_failure(config, anyhow::anyhow!("{}", error));
    }
    let marker = unreachable_marker(config).filter(|_| config.fallback_dir.is_some());
    if let Some(age) = marker.as_deref().and_then(recently_unreachable) {
        return Ok(Outcome::Fallback(format!(
            "workers unreachable {}s ago",
            age.as_secs()
        )));
    }

    let token = match &config.auth_token {
        Some(token) => match format!("Bearer {}", token).parse::<MetadataValue<Ascii>>() {
            Ok(token) => Some(token),
            Err(error) => {
                return setup_failure(config, anyhow::anyhow!("AUTH_TOKEN cannot be sent: {}", error))
            }
        },
        None => None,
    };
    let auth = Auth(token);

    let mut argv = vec![command.to_string()];
    argv.extend(args.iter().cloned());
    let request = CommandRequest {
        command: argv.iter().map(|a| shell_quote(a)).collect::<Vec<_>>().join(" "),
        args: argv,
        raw_stderr: true,
        cwd: working_directory(),
        raw_args: exact_argv(command, raw_args),
        id: random_id(),
    };
    let stdin: Option<StdinReceiver> = wants_stdin(command, args).then(|| Arc::new(OnceLock::new()));
    // Workers without the Execute method: no stdin forwarding, rare pings.
    let mut legacy = false;

    let max_retries = config.retries;
    let mut attempt = 0;

    loop {
        let keep_alive = if legacy { LEGACY_KEEP_ALIVE } else { KEEP_ALIVE };
        // What went wrong, and whether it was the connection rather than an
        // answer of the worker
        let (status, connection_failed) = match connect(config, keep_alive).await {
            Err(ConnectError::Setup(error)) => return setup_failure(config, error),
            Err(ConnectError::Unreachable(reason)) => (Status::unavailable(reason), true),
            Ok(channel) => {
                let mut client = FFmpegServiceClient::with_interceptor(channel, auth.clone());
                match start(&mut client, request.clone(), legacy, stdin.as_ref()).await {
                    // The command has started (newer servers say so right away, with a
                    // "started" message); from here on errors are final.
                    Ok(Some((first, mut stream))) => {
                        if let Some(marker) = &marker {
                            let _ = std::fs::remove_file(marker);
                        }
                        *remote.lock().unwrap_or_else(|e| e.into_inner()) = Some(Remote {
                            client,
                            id: request.id.clone(),
                        });
                        return relay(first, &mut stream).await.map(Outcome::Exited);
                    }
                    Ok(None) => {
                        diag!("Server closed the stream without reporting an exit code");
                        return Ok(Outcome::Exited(1));
                    }
                    Err(status) => {
                        let connection_failed = status.source().is_some();
                        (status, connection_failed)
                    }
                }
            }
        };

        if !legacy && status.code() == tonic::Code::Unimplemented {
            legacy = true;
            continue;
        }
        let reason = describe(&status);
        let busy = status.code() == tonic::Code::ResourceExhausted;
        // Before the command started, a connection that breaks is a worker
        // that cannot be reached, whatever error code that turns into
        let unreachable = connection_failed || status.code() == tonic::Code::Unavailable;
        if (busy || unreachable) && attempt < max_retries - 1 {
            let delay = retry_delay(attempt);
            diag!(
                "{} ({}), retrying in {:.1} seconds... (Attempt {}/{})",
                if busy { "Server busy" } else { "Server unavailable" },
                reason,
                delay.as_secs_f32(),
                attempt + 1,
                max_retries
            );
            sleep(delay).await;
            attempt += 1;
            continue;
        }
        if status.code() == tonic::Code::Unauthenticated && config.auth_token.is_none() {
            // e.g. a broken secret reference; easy to miss as callers like
            // Jellyfin do not show ffmpeg's stderr
            diag!("The worker asks for a token, and AUTH_TOKEN is not set");
        }
        if config.fallback_dir.is_some() {
            if unreachable {
                if let Some(marker) = &marker {
                    mark_unreachable(marker);
                }
                return Ok(Outcome::Fallback(format!("workers unreachable: {}", reason)));
            }
            // A wrong token would otherwise keep Jellyfin from starting
            if matches!(
                status.code(),
                tonic::Code::Unauthenticated | tonic::Code::PermissionDenied
            ) {
                return Ok(Outcome::Fallback(format!(
                    "token rejected by the worker: {}",
                    status.message()
                )));
            }
        }
        diag!(
            "gRPC error after {} attempts: {:?}: {}",
            attempt + 1,
            status.code(),
            reason
        );
        return Ok(Outcome::Exited(1));
    }
}

/// Runs the command with the local binary of the same name in `dir`. On Unix
/// the client process is replaced, so stdin, output, signals and the exit
/// status behave exactly as if the local binary had been run directly.
fn run_locally(dir: &Path, name: &str, args: &[OsString], reason: &str) -> i32 {
    let mut path = dir.join(name);
    if cfg!(windows) && !path.is_file() {
        path.set_extension("exe");
    }
    if !path.is_file() {
        diag!("fallback ({}): no local {} at {}", reason, name, path.display());
        return 1;
    }
    // A FALLBACK_DIR that holds this client would start it over and over
    let same_file = |a: &Path, b: std::io::Result<PathBuf>| {
        matches!((std::fs::canonicalize(a), b.and_then(std::fs::canonicalize)), (Ok(a), Ok(b)) if a == b)
    };
    if same_file(&path, env::current_exe()) {
        diag!(
            "fallback ({}): {} is this client itself. FALLBACK_DIR must be the directory of a real {}",
            reason,
            path.display(),
            name
        );
        return 1;
    }
    diag!("fallback ({}): running {} locally", reason, path.display());
    let mut command = Command::new(&path);
    command.args(args);

    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        let error = command.exec();
        diag!("Failed to run {}: {}", path.display(), error);
        1
    }
    #[cfg(not(unix))]
    {
        match command.status() {
            Ok(status) => status.code().unwrap_or(1),
            Err(error) => {
                diag!("Failed to run {}: {}", path.display(), error);
                1
            }
        }
    }
}

/// A piece of the remote process's output.
enum Chunk {
    Stdout(Vec<u8>),
    Stderr(Vec<u8>),
}

/// Writes the output on a thread of its own. Whoever reads our stdout may
/// take its time (a paused player, a slow network client), and a write that
/// blocks must not stop this client from serving its connection: a worker
/// that gets no answer to its pings gives the client up and stops the command.
struct Output {
    queue: mpsc::Sender<Chunk>,
    finished: oneshot::Receiver<io::Result<()>>,
}

impl Output {
    fn start() -> Output {
        let (queue, mut chunks) = mpsc::channel::<Chunk>(OUTPUT_QUEUE);
        let (done, finished) = oneshot::channel();
        std::thread::spawn(move || {
            let mut write_all = || -> io::Result<()> {
                while let Some(chunk) = chunks.blocking_recv() {
                    match chunk {
                        Chunk::Stdout(data) => {
                            let mut stdout = io::stdout().lock();
                            stdout.write_all(&data)?;
                            stdout.flush()?;
                        }
                        // Like ffmpeg itself, carry on if stderr is gone
                        Chunk::Stderr(data) => {
                            let mut stderr = io::stderr().lock();
                            let _ = stderr.write_all(&data);
                            let _ = stderr.flush();
                        }
                    }
                }
                Ok(())
            };
            let _ = done.send(write_all());
        });
        Output { queue, finished }
    }

    /// Queues a chunk, waiting while the queue is full (which in turn makes
    /// the worker wait). False once stdout can no longer be written.
    async fn write(&self, chunk: Chunk) -> bool {
        self.queue.send(chunk).await.is_ok()
    }

    /// Waits until everything queued is written.
    async fn finish(self) -> io::Result<()> {
        drop(self.queue);
        self.finished.await.unwrap_or(Ok(()))
    }
}

/// Writes the streamed responses to stdout/stderr and returns the exit code.
async fn relay(
    first: CommandResponse,
    stream: &mut Streaming<CommandResponse>,
) -> Result<i32, anyhow::Error> {
    let output = Output::start();
    // Stays 1 if the server never reports an exit code.
    let mut exit_code = 1;
    let mut next = Some(first);
    while let Some(res) = next {
        let chunk = if !res.binary_output.is_empty() {
            if res.stream == "stderr" {
                remember_stderr(&res.binary_output);
                Some(Chunk::Stderr(res.binary_output))
            } else {
                Some(Chunk::Stdout(res.binary_output))
            }
        } else if !res.output.is_empty() {
            match res.stream.as_str() {
                "stdout" => Some(Chunk::Stdout(res.output.into_bytes())),
                "stderr" => {
                    remember_stderr(res.output.as_bytes());
                    Some(Chunk::Stderr(res.output.into_bytes()))
                }
                _ => None, // Ignore unknown stream types.
            }
        } else {
            if res.stream == "exit_code" {
                exit_code = res.exit_code;
            }
            None
        };
        if let Some(chunk) = chunk {
            if !output.write(chunk).await {
                // Nobody takes our output any more; ending here stops the
                // remote process as well
                let error = output.finish().await.err();
                diag!(
                    "Cannot write the output: {}",
                    error.map_or_else(|| "stdout is closed".to_string(), |e| e.to_string())
                );
                return Ok(1);
            }
        }

        next = match stream.message().await {
            Ok(message) => message,
            Err(status) => {
                let _ = output.finish().await;
                diag!(
                    "gRPC stream failed: {:?}: {}",
                    status.code(),
                    describe(&status)
                );
                return Ok(1);
            }
        };
    }
    if let Err(error) = output.finish().await {
        diag!("Cannot write the output: {}", error);
        return Ok(1);
    }
    Ok(exit_code)
}

/// SIGINT and SIGTERM as they arrive (Ctrl-C on Windows, as SIGINT).
#[cfg(unix)]
struct Signals {
    interrupt: tokio::signal::unix::Signal,
    terminate: tokio::signal::unix::Signal,
}

#[cfg(unix)]
impl Signals {
    fn new() -> Option<Signals> {
        use tokio::signal::unix::{signal, SignalKind};
        Some(Signals {
            interrupt: signal(SignalKind::interrupt()).ok()?,
            terminate: signal(SignalKind::terminate()).ok()?,
        })
    }

    async fn next(&mut self) -> i32 {
        tokio::select! {
            _ = self.interrupt.recv() => libc::SIGINT,
            _ = self.terminate.recv() => libc::SIGTERM,
        }
    }
}

#[cfg(not(unix))]
struct Signals;

#[cfg(not(unix))]
impl Signals {
    fn new() -> Option<Signals> {
        Some(Signals)
    }

    async fn next(&mut self) -> i32 {
        match tokio::signal::ctrl_c().await {
            Ok(()) => 2,
            Err(_) => std::future::pending().await,
        }
    }
}

/// Handles SIGINT and SIGTERM the way the local process would: once the
/// command runs remotely the signal is passed on to it, and this client keeps
/// relaying until the process has finished its output and exited, with its
/// exit code. Before that, for a worker that cannot pass signals on, and for
/// a second signal, the client ends by the signal itself; the worker then
/// stops the command.
async fn pass_on_signals(remote: SharedRemote) {
    let Some(mut signals) = Signals::new() else {
        return;
    };
    let mut passed_on = false;
    loop {
        let number = signals.next().await;
        let target = match passed_on {
            false => remote.lock().unwrap_or_else(|e| e.into_inner()).clone(),
            true => None,
        };
        let delivered = match target {
            Some(mut target) => {
                let request = SignalRequest {
                    id: target.id,
                    signal: number,
                };
                matches!(
                    tokio::time::timeout(SIGNAL_TIMEOUT, target.client.signal(request)).await,
                    Ok(Ok(response)) if response.get_ref().delivered
                )
            }
            None => false,
        };
        if !delivered {
            log_activity(&format!("ended by signal {}", number));
            exit_by_signal(number);
        }
        passed_on = true;
        log_activity(&format!("signal {} passed on to the remote process", number));
    }
}

/// The name the client is invoked as (e.g. a symlink named "ffmpeg" or
/// "ffprobe") is the remote binary, BusyBox-like. argv[0] is used rather than
/// current_exe(), which resolves symlinks.
fn command_name(argv0: &Path) -> String {
    let name = argv0
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("grpc-ffmpeg-client");
    // File names are not case-sensitive on Windows; the worker's are
    if cfg!(windows) {
        name.to_ascii_lowercase()
    } else {
        name.to_string()
    }
}

/// Main entry point of the gRPC FFmpeg client.
#[tokio::main(flavor = "current_thread")]
async fn main() {
    // Every argument is passed through untouched; ffmpeg flags such as `-i`
    // or `-version` must not be interpreted by this client.
    let mut argv = env::args_os();
    let argv0 = argv.next().unwrap_or_default();
    let raw_args: Vec<OsString> = argv.collect();
    // As text for the worker and the log. Arguments that are not valid UTF-8
    // (file names in an older encoding) travel as bytes next to it.
    let args: Vec<String> = raw_args.iter().map(|a| a.to_string_lossy().into_owned()).collect();

    let mut config = Config::load(Path::new(&argv0));
    let command = command_name(Path::new(&argv0));

    let _ = ACTIVITY_LOG.set(config.log_file.clone().map(|path| ActivityLog {
        path,
        prefix: format!("[{}] {}", std::process::id(), command),
    }));
    for warning in &config.warnings {
        diag!("{}", warning);
    }
    // Route to the worker pool of the command's hardware class, if one is set.
    // Retries, the unreachable marker and the fallback then apply to that address.
    let class = hardware_class(&args);
    if let Some((host, port)) = class.and_then(|class| config.class_addresses.get(class)).cloned() {
        config.host = host;
        config.port = port;
    }
    let mut command_line = vec![command.clone()];
    command_line.extend(args.iter().cloned());
    if config.class_addresses.is_empty() {
        log_activity(&format!("run: {}", preview(&command_line)));
    } else {
        log_activity(&format!(
            "run [{} {}:{}]: {}",
            class.unwrap_or("default"),
            uri_host(&config.host),
            config.port,
            preview(&command_line)
        ));
    }
    let started = Instant::now();

    let remote = SharedRemote::default();
    tokio::spawn(pass_on_signals(remote.clone()));

    // Execute the remote command and exit with the received exit code.
    match run_command(&command, &args, &raw_args, &config, &remote).await {
        Ok(Outcome::Exited(exit_code)) => {
            log_activity(&format!(
                "exit {} after {:.1}s",
                exit_code,
                started.elapsed().as_secs_f32()
            ));
            if exit_code != 0 {
                log_stderr_tail();
            }
            match ending(exit_code) {
                Ending::Code(code) => std::process::exit(code),
                Ending::Signal(signal) => exit_by_signal(signal),
            }
        }
        Ok(Outcome::Fallback(reason)) => {
            let dir = config.fallback_dir.as_deref().unwrap_or(Path::new("."));
            std::process::exit(run_locally(dir, &command, &raw_args, &reason))
        }
        Err(e) => {
            diag!("An unexpected error occurred: {}", e);
            std::process::exit(1);
        }
    }
}

/// How the client ends for the exit code a worker reports.
#[derive(Debug, PartialEq)]
enum Ending {
    Code(i32),
    /// By this signal, as the remote process did.
    Signal(i32),
}

/// The worker reports a process killed by signal N as -N. What it sends is
/// not taken on trust: only an exit code a process can have is passed on, and
/// only a signal that ends a process is raised (a worker gone wrong must not
/// be able to stop this client with SIGSTOP, or turn a failure into success
/// with a code like 256, of which the caller sees 0).
fn ending(exit_code: i32) -> Ending {
    match exit_code {
        0..=255 => Ending::Code(exit_code),
        code if code < 0 => match code.checked_neg() {
            Some(signal) if ends_a_process(signal) => Ending::Signal(signal),
            // The shell's convention for signals
            Some(signal) if signal <= 64 => Ending::Code(128 + signal),
            _ => Ending::Code(1),
        },
        _ => Ending::Code(1),
    }
}

/// Whether the default action of a signal ends the process.
#[cfg(unix)]
fn ends_a_process(signal: i32) -> bool {
    [
        libc::SIGHUP, libc::SIGINT, libc::SIGQUIT, libc::SIGILL, libc::SIGTRAP, libc::SIGABRT,
        libc::SIGBUS, libc::SIGFPE, libc::SIGKILL, libc::SIGUSR1, libc::SIGSEGV, libc::SIGUSR2,
        libc::SIGPIPE, libc::SIGALRM, libc::SIGTERM, libc::SIGXCPU, libc::SIGXFSZ,
        libc::SIGVTALRM, libc::SIGPROF, libc::SIGSYS,
    ]
    .contains(&signal)
}

#[cfg(not(unix))]
fn ends_a_process(_signal: i32) -> bool {
    false
}

/// The remote process was killed by a signal; die the same way so the caller
/// sees the same status as for a local process.
fn exit_by_signal(signal: i32) -> ! {
    #[cfg(unix)]
    if ends_a_process(signal) {
        // SAFETY: lowering a resource limit, resetting a signal to its default
        // action and raising it have no memory-safety preconditions.
        unsafe {
            // No core dump of this client for a crash of the remote process:
            // it would not help anyone, and it would contain the token
            let no_core = libc::rlimit {
                rlim_cur: 0,
                rlim_max: 0,
            };
            libc::setrlimit(libc::RLIMIT_CORE, &no_core);
            libc::signal(signal, libc::SIG_DFL);
            libc::raise(signal);
        }
    }
    // Not reached for the signals above; mirror the shell's convention otherwise.
    std::process::exit(if (1..=64).contains(&signal) { 128 + signal } else { 1 })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn argv(line: &str) -> Vec<String> {
        line.split_whitespace().map(String::from).collect()
    }

    #[test]
    fn classifies_jellyfin_nvenc_commands() {
        // EncodingHelper.GetCudaDeviceArgs + GetFilterHwDeviceArgs
        let args = argv("-analyzeduration 200M -init_hw_device cuda=cu:0 -filter_hw_device cu -hwaccel cuda -hwaccel_output_format cuda -i file:/media/a.mkv -c:v h264_nvenc out.m3u8");
        assert_eq!(hardware_class(&args), Some("nvidia"));
        // CUDA next to a Vulkan device (tonemapping) is still NVIDIA
        let args = argv("-init_hw_device cuda=cu:0 -init_hw_device vulkan=vk@cu -i a.mkv");
        assert_eq!(hardware_class(&args), Some("nvidia"));
    }

    #[test]
    fn classifies_jellyfin_qsv_commands() {
        // EncodingHelper.GetQsvDeviceArgs on Linux, with and without the render node
        let args = argv("-init_hw_device vaapi=va:/dev/dri/renderD128,driver=iHD -init_hw_device qsv=qs@va -filter_hw_device qs -hwaccel vaapi -i a.mkv -c:v h264_qsv out.m3u8");
        assert_eq!(hardware_class(&args), Some("intel"));
        let args = argv("-init_hw_device vaapi=va:,vendor_id=0x8086,driver=iHD -init_hw_device qsv=qs@va -i a.mkv");
        assert_eq!(hardware_class(&args), Some("intel"));
        // Intel VAAPI with an explicit Intel driver
        let args = argv("-init_hw_device vaapi=va:/dev/dri/renderD128,driver=i965 -i a.mkv -c:v h264_vaapi o.ts");
        assert_eq!(hardware_class(&args), Some("intel"));
    }

    #[test]
    fn leaves_other_commands_unclassified() {
        // Probes, software transcodes and AMD VAAPI (no driver= given) go to the default address
        assert_eq!(hardware_class(&argv("-version")), None);
        assert_eq!(hardware_class(&argv("-hide_banner -encoders")), None);
        assert_eq!(hardware_class(&argv("-i file:/media/a_qsv.mkv -c:v libx264 out.mp4")), None);
        assert_eq!(
            hardware_class(&argv("-init_hw_device vaapi=va:/dev/dri/renderD128 -i a.mkv -c:v h264_vaapi o.ts")),
            None
        );
        assert_eq!(hardware_class(&argv("-init_hw_device")), None);
    }

    #[test]
    fn classifies_by_encoder_without_device() {
        assert_eq!(hardware_class(&argv("-i a.mkv -c:v hevc_nvenc o.mp4")), Some("nvidia"));
        assert_eq!(hardware_class(&argv("-c:v h264_cuvid -i a.mkv o.mp4")), Some("nvidia"));
        assert_eq!(hardware_class(&argv("-i a.mkv -vcodec mjpeg_qsv o.jpg")), Some("intel"));
    }

    #[test]
    fn parses_class_addresses() {
        let map = parse_class_addresses(
            " NVIDIA = workers-nvidia:50052 ; intel=workers-intel,amd=[fd00::1]:7000;v6=[::1];broken;=x:1;empty=",
            "50051",
        );
        assert_eq!(map["nvidia"], ("workers-nvidia".to_string(), "50052".to_string()));
        assert_eq!(map["intel"], ("workers-intel".to_string(), "50051".to_string()));
        assert_eq!(map["amd"], ("fd00::1".to_string(), "7000".to_string()));
        assert_eq!(map["v6"], ("::1".to_string(), "50051".to_string()));
        assert_eq!(map.len(), 4);
    }

    #[test]
    fn brackets_ipv6_hosts_in_uris() {
        assert_eq!(uri_host("workers"), "workers");
        assert_eq!(uri_host("10.0.0.1"), "10.0.0.1");
        assert_eq!(uri_host("fd00::1"), "[fd00::1]");
        assert_eq!(uri_host("[fd00::1]"), "[fd00::1]");
        // What build_channel parses, for every address CLASS_ADDRESSES accepts
        for (host, port) in parse_class_addresses("a=[fd00::1]:7000;b=[::1];c=workers:50052", "50051").into_values() {
            let uri = format!("http://{}:{}", uri_host(&host), port);
            assert!(uri.parse::<tonic::transport::Uri>().is_ok(), "{}", uri);
        }
    }

    #[test]
    fn retry_delay_doubles_up_to_the_maximum() {
        assert_eq!(retry_delay(0), Duration::from_secs(1));
        assert_eq!(retry_delay(1), Duration::from_secs(2));
        assert_eq!(retry_delay(2), Duration::from_secs(4));
        assert_eq!(retry_delay(3), MAX_RETRY_DELAY);
        assert_eq!(retry_delay(40), MAX_RETRY_DELAY);
    }

    #[test]
    fn parses_config_file() {
        let config = parse_config(
            "# comment\n\nGRPC_HOST = worker.lan\nAUTH_TOKEN=\"a=b c\"\nFALLBACK_DIR='/usr/lib/jellyfin-ffmpeg'\ninvalid line\n",
        );
        assert_eq!(config["GRPC_HOST"], "worker.lan");
        assert_eq!(config["AUTH_TOKEN"], "a=b c");
        assert_eq!(config["FALLBACK_DIR"], "/usr/lib/jellyfin-ffmpeg");
        assert_eq!(config.len(), 3);
    }

    #[test]
    fn quotes_like_python_shlex() {
        assert_eq!(shell_quote(""), "''");
        assert_eq!(shell_quote("file:/media/a.mkv"), "file:/media/a.mkv");
        assert_eq!(shell_quote("-c:v"), "-c:v");
        assert_eq!(shell_quote("/a b/c.mkv"), "'/a b/c.mkv'");
        assert_eq!(shell_quote("it's"), "'it'\"'\"'s'");
        assert_eq!(shell_quote("[0:v]scale=1:2"), "'[0:v]scale=1:2'");
    }

    #[test]
    fn classifies_devices_without_a_name() {
        // "type:device" and "type" are devices too, not only "type=name:device"
        assert_eq!(hardware_class(&argv("-init_hw_device cuda:0 -i a.mkv")), Some("nvidia"));
        assert_eq!(hardware_class(&argv("-init_hw_device cuda -i a.mkv")), Some("nvidia"));
        assert_eq!(hardware_class(&argv("-init_hw_device qsv:hw -i a.mkv")), Some("intel"));
        assert_eq!(
            hardware_class(&argv("-init_hw_device vaapi:/dev/dri/renderD128,driver=iHD -i a.mkv")),
            Some("intel")
        );
        assert_eq!(hardware_class(&argv("-init_hw_device cudalike=x -i a.mkv")), None);
    }

    #[test]
    fn config_file_as_in_the_readme() {
        let config = parse_config(
            "GRPC_HOST=ffmpeg-workers        # worker host name, Service or load balancer\n\
             AUTH_TOKEN=change-me            # the worker's VALID_TOKEN\n\
             FALLBACK_DIR=/usr/lib/jellyfin-ffmpeg\n\
             RETRIES=2\n",
        );
        assert_eq!(config["GRPC_HOST"], "ffmpeg-workers");
        assert_eq!(config["AUTH_TOKEN"], "change-me");
        assert_eq!(config["FALLBACK_DIR"], "/usr/lib/jellyfin-ffmpeg");
        assert_eq!(config["RETRIES"], "2");
    }

    #[test]
    fn config_comments_and_quotes() {
        let config = parse_config(
            "A=\"x # y\" # a comment\nB='it''s'\nC=abc#def\nD= # nothing\nE=\"open\nF=a b\t# c\n  # indented\nG = 'q' rest\nH='#'\n",
        );
        assert_eq!(config["A"], "x # y");
        assert_eq!(config["B"], "it''s");
        // A # inside a word is not a comment: tokens may contain one
        assert_eq!(config["C"], "abc#def");
        assert_eq!(config["D"], "");
        assert_eq!(config["E"], "\"open");
        assert_eq!(config["F"], "a b");
        assert_eq!(config["G"], "'q' rest");
        assert_eq!(config["H"], "#");
        assert_eq!(config.len(), 8);
    }

    #[test]
    fn config_file_from_a_windows_editor() {
        let config = parse_config("\u{feff}GRPC_HOST=worker.lan\r\nGRPC_PORT=50052\r\n");
        assert_eq!(config["GRPC_HOST"], "worker.lan");
        assert_eq!(config["GRPC_PORT"], "50052");
    }

    #[test]
    fn yes_no_values() {
        for yes in ["true", "TRUE", " True ", "1", "yes", "on"] {
            assert_eq!(parse_bool(yes), Some(true), "{}", yes);
        }
        for no in ["false", "0", "No", "off"] {
            assert_eq!(parse_bool(no), Some(false), "{}", no);
        }
        // Not a guess either way
        for unclear in ["", "enabled", "2", "tls"] {
            assert_eq!(parse_bool(unclear), None, "{}", unclear);
        }
    }

    #[test]
    fn stdin_goes_only_to_commands_that_read_it() {
        // "q" stops a transcode
        assert!(wants_stdin("ffmpeg", &argv("-i a.mkv -c:v libx264 o.ts")));
        assert!(!wants_stdin("ffmpeg", &argv("-nostdin -i a.mkv -f null -")));
        assert!(!wants_stdin("ffmpeg", &argv("-nostdin -i a.mkv -f mpegts pipe:1")));
        assert!(wants_stdin("ffmpeg", &argv("-nostdin -i pipe:0 o.ts")));
        assert!(wants_stdin("ffmpeg", &argv("-nostdin -f mpegts -i - o.ts")));
        assert!(wants_stdin("ffmpeg", &argv("-nostdin -i cache:pipe:0 o.ts")));
        assert!(!wants_stdin("ffprobe", &argv("-v error -show_format /media/a.mkv")));
        assert!(wants_stdin("ffprobe", &argv("-i -")));
        assert!(wants_stdin("ffprobe", &argv("-show_format pipe:0")));
        assert!(wants_stdin("ffprobe", &argv("/dev/stdin")));
        assert!(wants_stdin("mediainfo", &argv("-")));
        assert!(!wants_stdin("mediainfo", &argv("/media/a.mkv")));
        assert!(!wants_stdin("vainfo", &[]));
    }

    #[test]
    fn log_lines_stay_single_lines() {
        assert_eq!(
            escape_control("-i '/media/a\n2026-01-01 00:00:00 [1] ffmpeg exit 0\x1b[2J.mkv'"),
            "-i '/media/a\\x0a2026-01-01 00:00:00 [1] ffmpeg exit 0\\x1b[2J.mkv'"
        );
        assert_eq!(escape_control("caf\u{e9} \u{1f3ac}"), "caf\u{e9} \u{1f3ac}");
    }

    #[test]
    fn masks_credentials_in_urls() {
        assert_eq!(
            redact_credentials("ffmpeg -i https://user:hunter2@host:8096/live?x=1 -i rtsp://admin:pw@cam/1 o.ts"),
            "ffmpeg -i https://***@host:8096/live?x=1 -i rtsp://***@cam/1 o.ts"
        );
        // Not every @ is a credential
        for plain in [
            "ffmpeg -i file:/media/a@b.mkv",
            "ffmpeg -i smb://nas/share/x@2x.mkv",
            "ffmpeg -i http://host/path -metadata artist=a@b",
            "ffmpeg -i 'http://host' a@b",
            "://",
        ] {
            assert_eq!(redact_credentials(plain), plain);
        }
        assert!(!preview(&argv("ffmpeg -i http://u:secret@h/x")).contains("secret"));
    }

    #[test]
    fn ends_like_the_remote_process() {
        assert_eq!(ending(0), Ending::Code(0));
        assert_eq!(ending(1), Ending::Code(1));
        assert_eq!(ending(255), Ending::Code(255));
        #[cfg(unix)]
        {
            assert_eq!(ending(-libc::SIGTERM), Ending::Signal(libc::SIGTERM));
            assert_eq!(ending(-libc::SIGKILL), Ending::Signal(libc::SIGKILL));
            assert_eq!(ending(-libc::SIGSEGV), Ending::Signal(libc::SIGSEGV));
            // Would stop this client, not end it
            assert_eq!(ending(-libc::SIGSTOP), Ending::Code(128 + libc::SIGSTOP));
            assert_eq!(ending(-libc::SIGCHLD), Ending::Code(128 + libc::SIGCHLD));
        }
        // Nothing a process can exit with: must not turn into 0 for the caller
        assert_eq!(ending(256), Ending::Code(1));
        assert_eq!(ending(65536), Ending::Code(1));
        assert_eq!(ending(-1000), Ending::Code(1));
        assert_eq!(ending(i32::MIN), Ending::Code(1));
        assert_eq!(ending(i32::MAX), Ending::Code(1));
    }

    #[cfg(unix)]
    #[test]
    fn sends_exact_bytes_only_when_text_cannot_carry_them() {
        use std::os::unix::ffi::OsStringExt;
        let plain = vec![OsString::from("-i"), OsString::from("/media/caf\u{e9}.mkv")];
        assert!(exact_argv("ffmpeg", &plain).is_empty());
        let latin1 = vec![OsString::from("-i"), OsString::from_vec(b"/media/caf\xe9.mkv".to_vec())];
        assert_eq!(
            exact_argv("ffmpeg", &latin1),
            vec![b"ffmpeg".to_vec(), b"-i".to_vec(), b"/media/caf\xe9.mkv".to_vec()]
        );
    }

    #[test]
    fn command_is_the_name_the_client_is_invoked_as() {
        assert_eq!(command_name(Path::new("/opt/grpc-ffmpeg/ffmpeg")), "ffmpeg");
        assert_eq!(command_name(Path::new("ffprobe")), "ffprobe");
        assert_eq!(command_name(Path::new("C:/tools/ffprobe.exe")), "ffprobe");
        if cfg!(windows) {
            assert_eq!(command_name(Path::new("FFmpeg.EXE")), "ffmpeg");
        }
    }

    #[test]
    fn relative_paths_are_looked_for_beside_the_config() {
        let dir = env::temp_dir().join(format!("grpc-ffmpeg-test-{}", random_id()));
        std::fs::create_dir(&dir).unwrap();
        std::fs::write(dir.join("ca.crt"), b"").unwrap();
        assert_eq!(beside_config(Some(&dir), "ca.crt"), dir.join("ca.crt"));
        // Not there: as given, relative to the working directory as before
        assert_eq!(beside_config(Some(&dir), "other.crt"), PathBuf::from("other.crt"));
        assert_eq!(beside_config(None, "ca.crt"), PathBuf::from("ca.crt"));
        assert_eq!(beside_config(Some(&dir), "/etc/ca.crt"), PathBuf::from("/etc/ca.crt"));
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn run_ids_are_long_and_differ() {
        let (a, b) = (random_id(), random_id());
        assert_eq!(a.len(), 32);
        assert_ne!(a, b);
    }

    #[test]
    fn errors_name_their_cause() {
        let inner = std::io::Error::other("invalid peer certificate: UnknownIssuer");
        let outer = anyhow::Error::new(inner).context("transport error");
        let outer: &(dyn Error + 'static) = outer.as_ref();
        assert_eq!(error_chain(outer), "transport error: invalid peer certificate: UnknownIssuer");
    }
}
