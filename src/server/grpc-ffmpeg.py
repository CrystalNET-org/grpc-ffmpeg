#!/usr/bin/env python3
import asyncio
import codecs
import hmac
import logging
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from functools import lru_cache

import grpc
from aiohttp import web
from prometheus_client import Gauge, Counter, generate_latest, CONTENT_TYPE_LATEST

# Required for the MediaInfo based health check
from pymediainfo import MediaInfo

import ffmpeg_pb2
import ffmpeg_pb2_grpc


def log_level(value):
    """The logging level for LOG_LEVEL, and a warning if it is not one: a
    typo there must not keep the worker from starting."""
    name = (value or "").strip().upper()
    if not name:
        return logging.INFO, None
    if name.isdigit():
        return int(name), None
    level = logging.getLevelName(name)
    if isinstance(level, int):
        return level, None
    return logging.INFO, f"Unknown LOG_LEVEL {value!r}, using INFO"


_level, _level_warning = log_level(os.getenv("LOG_LEVEL"))
logging.basicConfig(
    level=_level,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("grpc-ffmpeg")
if _level_warning:
    logger.warning(_level_warning)

# Settings that could not be understood and have no safe default. The worker
# refuses to start with any of them (see startup_errors).
config_errors = []


def env_int(name, default):
    value = os.getenv(name)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except ValueError:
        logger.warning(f"Invalid integer for {name}={value!r}, using {default}")
        return default


def env_bool(name, default=False):
    """A yes/no setting. Anything but a clear yes or no is an error, not the
    default: USE_SSL=1 silently meaning "no TLS" would be a trap."""
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    word = value.strip().lower()
    if word in ("true", "1", "yes", "on"):
        return True
    if word in ("false", "0", "no", "off"):
        return False
    config_errors.append(f"{name}={value!r} is not a yes/no value, use true or false")
    return default


# Configuration
# Clients may send either "<token>" or "Bearer <token>" in the "authorization"
# metadata. Surrounding whitespace is dropped: a token read from a file tends
# to end in a newline, which no client could send.
VALID_TOKEN = os.getenv("VALID_TOKEN", "").strip()
# Whoever can call this worker can run ffmpeg with any arguments, which
# amounts to running code as the worker's user (see SECURITY.md). Doing
# without a token therefore has to be asked for.
ALLOW_UNAUTHENTICATED = env_bool("ALLOW_UNAUTHENTICATED")
ALLOWED_BINARIES = [
    "ffmpeg",
    "ffprobe",
    "mediainfo",
    "vainfo",
]
# Directory of the allowed binaries; those not in it (e.g. mediainfo, which is
# not part of jellyfin-ffmpeg) are looked up in PATH
BINARY_PATH_PREFIX = os.getenv("BINARY_PATH_PREFIX", "/usr/lib/jellyfin-ffmpeg/")
SSL_KEY_PATH = os.getenv("SSL_KEY_PATH", "server.key")
SSL_CERT_PATH = os.getenv("SSL_CERT_PATH", "server.crt")
USE_SSL = env_bool("USE_SSL")
GRPC_PORT = env_int("GRPC_PORT", 50051)
HTTP_PORT = env_int("HTTP_PORT", 8080)
# Max concurrent ffmpeg processes with an input (transcodes, extractions;
# ffprobe and queries such as -version or -encoders are not limited); further
# ones wait for a free slot. 0 disables the limit. This spreads the load of a
# well-behaved client; it is not a defence against a hostile one.
MAX_FFMPEG_WORKERS = env_int("MAX_FFMPEG_WORKERS", 10)
# Seconds an ffmpeg call may wait for a slot before it is rejected with
# RESOURCE_EXHAUSTED (clients then retry, possibly on another worker).
# 0 waits indefinitely.
FFMPEG_QUEUE_TIMEOUT = env_int("FFMPEG_QUEUE_TIMEOUT", 0)
# How long to wait for in-flight commands on shutdown before cancelling them
SHUTDOWN_GRACE_PERIOD = env_int("SHUTDOWN_GRACE_PERIOD", 5)
# How long a process gets to exit after SIGTERM before it is SIGKILLed
PROCESS_TERM_TIMEOUT = 3
# Read size for subprocess pipes; also the max payload of a streamed message
STREAM_CHUNK_SIZE = 64 * 1024
# Max number of pending output messages per call before we stop reading the pipes
STREAM_QUEUE_SIZE = 64

# GPUs for commands that use CUDA, as indexes or UUIDs ("0,1"), or "auto" for
# all GPUs nvidia-smi lists. Jellyfin always uses CUDA device 0
# ("-init_hw_device cuda=cu:0"), so on a worker with several GPUs every
# transcode would run on the first one. With CUDA_DEVICES, each such command
# gets the GPU running the fewest of them, through CUDA_VISIBLE_DEVICES: device
# 0 inside that process is the chosen GPU. Empty: commands run unchanged.
CUDA_DEVICES = os.getenv("CUDA_DEVICES", "").strip()

# Health check variables
HEALTHCHECK_INTERVAL = env_int("HEALTHCHECK_INTERVAL", 60)
HEALTHCHECK_TIMEOUT = env_int("HEALTHCHECK_TIMEOUT", 60)
HEALTHCHECK_FILE = os.getenv(
    "HEALTHCHECK_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "healthcheck.mkv"),
)

# Detect dead clients so their ffmpeg processes get cleaned up, keep idle
# streams alive through NAT/load balancers, and allow client keepalive pings.
GRPC_SERVER_OPTIONS = [
    ("grpc.keepalive_time_ms", 30_000),
    ("grpc.keepalive_timeout_ms", 10_000),
    # gRPC waits this long for the answer to a ping, a minute by default,
    # whatever keepalive_timeout_ms says: without it a client that hangs
    # without closing its connection is only noticed after 90 seconds
    ("grpc.http2.ping_timeout_ms", 10_000),
    ("grpc.keepalive_permit_without_calls", 1),
    ("grpc.http2.max_pings_without_data", 0),
    ("grpc.http2.min_recv_ping_interval_without_data_ms", 10_000),
    ("grpc.http2.max_ping_strikes", 0),
]

# Response header sent as soon as a call is accepted: what this worker supports
# beyond the first version of the protocol (see ffmpeg.proto)
FEATURES_HEADER = "x-grpc-ffmpeg-features"
SERVER_FEATURES = "started,signal"
# Signals a client may have delivered to its own process (the Signal method)
FORWARDED_SIGNALS = (signal.SIGINT, signal.SIGTERM)

# Variable to store health status
health_status = {"healthy": False}

# Background process cleanups that must outlive a cancelled RPC
_cleanup_tasks = set()
# Calls that have (or are about to have) a process: on shutdown they are given
# the time to stop it properly
_active_calls = set()

ffmpeg_slots = asyncio.Semaphore(MAX_FFMPEG_WORKERS) if MAX_FFMPEG_WORKERS > 0 else None

# Prometheus metrics
binary_counters = {
    binary: Counter(f"{binary}_commands", f"Number of {binary} commands executed")
    for binary in ALLOWED_BINARIES
}
ffmpeg_process_gauge = Gauge(
    "ffmpeg_process_count", "Number of running ffmpeg processes"
)
ffmpeg_max_workers_gauge = Gauge(
    "ffmpeg_max_workers",
    "Maximum number of concurrent ffmpeg processes (0 = unlimited)",
)
ffmpeg_queued_gauge = Gauge(
    "ffmpeg_queued_count", "Number of ffmpeg commands waiting for a free worker slot"
)
ffmpeg_rejected_counter = Counter(
    "ffmpeg_rejected_commands",
    "Number of ffmpeg commands rejected after waiting FFMPEG_QUEUE_TIMEOUT for a slot",
)


healthy_gauge = Gauge(
    "worker_healthy", "1 while the periodic self-test passes (as /health), 0 otherwise"
)
gpu_process_gauge = Gauge(
    "ffmpeg_gpu_process_count",
    "Number of running CUDA commands per GPU (with CUDA_DEVICES)",
    ["device"],
)


@lru_cache(maxsize=None)
def binary_path(binary):
    """Path of an allowed binary: in BINARY_PATH_PREFIX, else from PATH."""
    path = os.path.join(BINARY_PATH_PREFIX, binary)
    if not os.path.exists(path):
        found = shutil.which(binary)
        if found:
            return found
    return path


def option_name(token):
    """The name of an ffmpeg option the way ffmpeg itself reads it, and whether
    its value is to be loaded from a file. ffmpeg accepts "-name",
    "-name:specifier" and "-/name file": "-init_hw_device",
    "-init_hw_device:0" and "-/init_hw_device" all name init_hw_device."""
    if len(token) < 2 or not token.startswith("-"):
        return None, False
    name = token[1:]
    from_file = name.startswith("/")
    if from_file:
        name = name[1:]
    return name.partition(":")[0], from_file


# Options that give ffmpeg something to work on besides "-i": a filter graph,
# which can bring its own sources ("-filter_complex testsrc=...")
_FILTER_GRAPH_OPTIONS = frozenset(("filter_complex", "lavfi", "filter_complex_script"))


def needs_slot(binary, tokens):
    """Whether a command takes an ffmpeg slot: ffmpeg with an input or a
    filter graph. Queries like -version or -hwaccels finish right away, and
    making them wait behind running transcodes would e.g. delay Jellyfin's
    startup checks."""
    return binary == "ffmpeg" and any(
        token == "-i" or option_name(token)[0] in _FILTER_GRAPH_OPTIONS for token in tokens
    )


# Options whose value describes a hardware device, with its options after the
# first comma: "vaapi=va:/dev/dri/renderD128,driver=iHD"
_HW_DEVICE_OPTIONS = frozenset(("init_hw_device", "vaapi_device", "qsv_device"))
_PLAIN_DRIVER_NAME = re.compile(r"[A-Za-z0-9_-]+")


def unsafe_hw_driver(tokens):
    """Why a hardware device argument of the command is refused, if one is:
    it names a driver that is not a plain name, or it cannot be checked for
    one.

    libva loads "<driver directory>/<driver>_drv_video.so", so a driver called
    "../../tmp/x" makes ffmpeg load a library from wherever its caller can
    write. The arguments are read the way ffmpeg reads them: an option name
    may carry a specifier, the key is found whatever its case, and a value
    that ffmpeg would load from a file is refused, as the file can change
    after it was looked at. This closes that one path. It does not make it
    safe to accept commands from someone who should not run code here: see
    SECURITY.md."""
    for option, value in zip(tokens, tokens[1:]):
        name, from_file = option_name(option)
        if name not in _HW_DEVICE_OPTIONS:
            continue
        if from_file:
            return "a hardware device cannot be read from a file"
        _, has_options, options = value.partition(",")
        if not has_options:
            continue
        # ffmpeg unquotes and unescapes these ("dri\ver=..."); no device needs that
        if "\\" in options or "'" in options:
            return "the options of a hardware device must not be quoted or escaped"
        for item in options.split(","):
            key, _, driver = item.partition("=")
            if key.strip().lower() == "driver" and not _PLAIN_DRIVER_NAME.fullmatch(driver.strip()):
                return "the driver of a hardware device must be a plain name"
    return None


_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")
_URL_CREDENTIALS = re.compile(r"(?<=://)[^/@\s'\"]+(?=@)")
MAX_LOGGED_COMMAND = 8192


def loggable_text(text):
    """Text that came from a client, for the log: credentials in URLs masked,
    control characters escaped so that it cannot forge log lines, and cut to a
    sane length."""
    text = _URL_CREDENTIALS.sub("***", text)
    text = _CONTROL_CHARACTERS.sub(lambda match: f"\\x{ord(match.group()):02x}", text)
    if len(text) > MAX_LOGGED_COMMAND:
        text = f"{text[:MAX_LOGGED_COMMAND]}… ({len(text)} characters)"
    return text


def loggable(tokens):
    """A command line for the log."""
    return loggable_text(shlex.join(tokens))


def loggable_request(request):
    """The command of a request that could not be made sense of, for the log."""
    if request.raw_args:
        return loggable([os.fsdecode(arg) for arg in request.raw_args])
    if request.args:
        return loggable(list(request.args))
    return loggable_text(request.command)


def child_environment(gpu=None):
    """The environment for a command: the worker's own, without its token."""
    env = {name: value for name, value in os.environ.items() if name != "VALID_TOKEN"}
    if gpu is not None:
        env["CUDA_VISIBLE_DEVICES"] = gpu
    return env


# Paths that clients name (their working directory, the inputs of a legacy
# command string) can be on a network mount, and a mount that has stopped
# answering blocks whoever asks about it. Checks of such paths get this many
# seconds, and at most this many of them are under way at a time.
PATH_CHECK_TIMEOUT = 5
MAX_PATH_CHECKS = 8
_path_checks = 0


async def check_path(function, *args):
    """function(*args), which looks at a path a client named: its result, or
    None if there is no answer in time.

    The check runs in a thread of its own, which is left behind if it hangs:
    not on the event loop, where it would stop every call, and not in
    asyncio's pool of threads, which is small and which the health check needs
    too. While MAX_PATH_CHECKS of them hang, no further ones are started, so a
    dead mount costs the calls that follow nothing."""
    global _path_checks
    if _path_checks >= MAX_PATH_CHECKS:
        return None
    loop = asyncio.get_running_loop()
    answer = loop.create_future()
    # An error that arrives after nobody waits for it any more is not "never retrieved"
    answer.add_done_callback(lambda done: done.cancelled() or done.exception())

    def deliver(result, error):
        global _path_checks
        _path_checks -= 1
        if answer.done():
            return
        if error is not None:
            answer.set_exception(error)
        else:
            answer.set_result(result)

    def check():
        result = error = None
        try:
            result = function(*args)
        except Exception as e:
            error = e
        try:
            loop.call_soon_threadsafe(deliver, result, error)
        except RuntimeError:
            pass  # the event loop is closed: the worker is shutting down

    try:
        threading.Thread(target=check, name="path-check", daemon=True).start()
    except RuntimeError:
        return None  # no more threads to be had
    _path_checks += 1
    try:
        return await asyncio.wait_for(asyncio.shield(answer), PATH_CHECK_TIMEOUT)
    except asyncio.TimeoutError:
        logger.warning(
            f"A check of a path named by a client did not finish in {PATH_CHECK_TIMEOUT}s, "
            "going on without it. Is a network mount hanging?"
        )
        return None


def _can_enter(path):
    """Whether path is a directory this process may change into. That it
    exists is not enough: /root exists in the image, for the worker's user to
    look at but not to enter."""
    return os.path.isdir(path) and os.access(path, os.X_OK)


async def usable_cwd(raw):
    """The client's working directory, if a command can run in it here."""
    if not raw:
        return None
    path = os.fsdecode(raw)
    if "\x00" in path or not os.path.isabs(path):
        return None
    if path == "/":
        return path
    return path if await check_path(_can_enter, path) else None


def uses_cuda(tokens):
    """Whether the command sets up a CUDA device or decodes with CUDA."""
    for option, value in zip(tokens, tokens[1:]):
        name, _ = option_name(option)
        if name == "init_hw_device" and value.startswith("cuda"):
            return True
        if name == "hwaccel" and value in ("cuda", "nvdec"):
            return True
    return False


def detect_cuda_devices(setting):
    """Parses CUDA_DEVICES; "auto" asks nvidia-smi for the GPU indexes."""
    if setting.lower() != "auto":
        return [device.strip() for device in setting.split(",") if device.strip()]
    try:
        output = subprocess.run(
            ["nvidia-smi", "--query-gpu=index", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning(f"CUDA_DEVICES=auto: could not list the GPUs with nvidia-smi: {e}")
        return []
    return [line.strip() for line in output.splitlines() if line.strip()]


class GpuAssigner:
    """Spreads CUDA commands over the GPUs: each gets the GPU with the fewest
    running commands, taking turns between equally busy ones. Only used from
    the event loop, so no locking is needed."""

    def __init__(self, devices):
        self.devices = list(devices)
        self.active = {device: 0 for device in self.devices}
        self._next = 0

    def acquire(self):
        if not self.devices:
            return None
        count = len(self.devices)
        order = [(self._next + i) % count for i in range(count)]
        index = min(order, key=lambda i: self.active[self.devices[i]])
        self._next = (index + 1) % count
        device = self.devices[index]
        self.active[device] += 1
        gpu_process_gauge.labels(device=device).inc()
        return device

    def release(self, device):
        if device is not None:
            self.active[device] -= 1
            gpu_process_gauge.labels(device=device).dec()


gpu_assigner = GpuAssigner([])


def is_authorized(context):
    if not VALID_TOKEN:
        return True
    for key, value in context.invocation_metadata() or ():
        if key != "authorization":
            continue
        if value.startswith("Bearer "):
            value = value[len("Bearer "):]
        if hmac.compare_digest(value.encode(), VALID_TOKEN.encode()):
            return True
        logger.warning(f"Rejected call from {context.peer()}: wrong token")
        return False
    logger.warning(f"Rejected call from {context.peer()}: no token sent")
    return False


def _is_existing_file(path):
    """Whether a token (sequence) after -i names a file ffmpeg could read. A
    directory is none: with "/media/Alien" and "/media/Alien 3" side by side,
    the first word of a path in the second is an existing directory."""
    path = path.removeprefix("file:")
    return os.path.exists(path) and not os.path.isdir(path)


def _is_complete_input(token):
    """Inputs that are one token whatever follows: a URL, a pipe."""
    return token == "-" or "://" in token or token.startswith("pipe:")


def rejoin_split_input_paths(tokens, is_file=_is_existing_file):
    """Heuristic for legacy clients that sent unquoted paths: rejoin the tokens
    following -i. The input is the longest run of them that names an existing
    file, so that "-i in.mkv out.mp4" keeps its output; if none does,
    everything up to the next flag."""
    new_tokens = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        new_tokens.append(token)
        i += 1
        if token != "-i":
            continue
        end = i
        while end < len(tokens) and (not tokens[end].startswith("-") or tokens[end] == "-"):
            end += 1
        if end == i:
            continue
        take = end
        if _is_complete_input(tokens[i]):
            take = i + 1
        else:
            for stop in range(end, i, -1):
                if is_file(" ".join(tokens[i:stop])):
                    take = stop
                    break
        new_tokens.append(" ".join(tokens[i:take]))
        i = take
    return new_tokens


def parse_request(request, is_file=_is_existing_file):
    """Return the argv for a request. Raises ValueError on malformed input.
    is_file is what the heuristic for legacy command strings asks whether a
    path exists."""
    if request.raw_args:
        # The exact bytes, for arguments that are not valid UTF-8
        tokens = [os.fsdecode(arg) for arg in request.raw_args]
    elif request.args:
        tokens = list(request.args)
    else:
        # Legacy clients only send a single command string
        tokens = rejoin_split_input_paths(shlex.split(request.command), is_file)
    if any("\x00" in token for token in tokens):
        raise ValueError("an argument contains a NUL byte")
    return tokens


async def discard_stream(stream):
    """Read a pipe to its end and throw the data away."""
    try:
        while await stream.read(STREAM_CHUNK_SIZE):
            pass
    except Exception:
        pass


async def stop_process(process, readers=()):
    """Terminate a process, escalating to SIGKILL if it does not exit in time.

    readers are the tasks still reading its pipes. They are stopped, and the
    pipes are then read to their end here. Someone has to: a process whose
    output nobody reads blocks on the full pipe and cannot act on SIGTERM
    (ffmpeg restarts the interrupted write), and asyncio only reports the
    process as gone once it has seen the end of every pipe. Without this, a
    command stopped while its output was backed up kept its slot forever."""
    for reader in readers:
        reader.cancel()
    await asyncio.gather(*readers, return_exceptions=True)
    if process.returncode is not None:
        return
    drains = [
        asyncio.ensure_future(discard_stream(stream))
        for stream in (process.stdout, process.stderr)
        if stream is not None
    ]
    try:
        try:
            process.terminate()
            await asyncio.wait_for(process.wait(), PROCESS_TERM_TIMEOUT)
        except ProcessLookupError:
            pass
        except asyncio.TimeoutError:
            logger.warning(f"Process {process.pid} ignored SIGTERM, killing it")
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
    finally:
        for drain in drains:
            drain.cancel()


def stop_process_detached(process, readers=()):
    """Schedule stop_process so it completes even if the caller is cancelled."""
    task = asyncio.ensure_future(stop_process(process, readers))
    _cleanup_tasks.add(task)
    task.add_done_callback(_cleanup_tasks.discard)
    return task


async def pump_stream(stream, stream_name, queue, raw):
    """Forward a subprocess pipe to the response queue in chunks.

    Raw streams are forwarded byte for byte in binary_output. Otherwise (stderr
    for clients that only understand text) the output is decoded incrementally
    so multi-byte characters split across reads are not mangled.
    """
    decoder = None
    if not raw:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    # Checked once: formatting every chunk for a log line that is then dropped
    # costs more than relaying it
    debug = logger.isEnabledFor(logging.DEBUG)
    try:
        while True:
            chunk = await stream.read(STREAM_CHUNK_SIZE)
            if decoder is None:
                if not chunk:
                    break
                if debug:
                    logger.debug("%s: %r", stream_name, chunk)
                await queue.put(
                    ffmpeg_pb2.CommandResponse(binary_output=chunk, stream=stream_name)
                )
                continue
            text = decoder.decode(chunk, final=not chunk)
            if text:
                if debug:
                    logger.debug("%s: %s", stream_name, text.rstrip())
                await queue.put(ffmpeg_pb2.CommandResponse(output=text, stream=stream_name))
            if not chunk:
                break
    except Exception:
        logger.exception(f"Error while reading {stream_name}")
    # Signal end of this stream
    await queue.put(None)


async def forward_stdin(messages, stdin):
    """Write the stdin data of the remaining request messages to the process,
    closing its stdin once the client half-closes."""
    try:
        async for message in messages:
            if message.stdin:
                stdin.write(message.stdin)
                await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        # The process closed its stdin or exited; nothing left to deliver
        return
    except Exception as e:
        # The call failed or was cancelled; the main handler cleans up
        logger.debug(f"Stopped forwarding stdin: {e!r}")
        return
    try:
        stdin.close()
    except (BrokenPipeError, ConnectionResetError):
        pass


async def acquire_ffmpeg_slot(context):
    if ffmpeg_slots is None:
        return False
    if ffmpeg_slots.locked():
        logger.info(f"All {MAX_FFMPEG_WORKERS} ffmpeg slots busy, queueing command")
    ffmpeg_queued_gauge.inc()
    try:
        if FFMPEG_QUEUE_TIMEOUT > 0:
            await asyncio.wait_for(ffmpeg_slots.acquire(), FFMPEG_QUEUE_TIMEOUT)
        else:
            await ffmpeg_slots.acquire()
    except asyncio.TimeoutError:
        ffmpeg_rejected_counter.inc()
        logger.warning(f"No ffmpeg slot free after {FFMPEG_QUEUE_TIMEOUT}s, rejecting command")
        await context.abort(
            grpc.StatusCode.RESOURCE_EXHAUSTED,
            f"All {MAX_FFMPEG_WORKERS} ffmpeg workers are busy",
        )
    finally:
        ffmpeg_queued_gauge.dec()
    return True


class FFmpegService(ffmpeg_pb2_grpc.FFmpegServiceServicer):
    def __init__(self):
        # Running processes by the id their client gave the request, for Signal
        self.processes = {}

    async def ExecuteCommand(self, request, context):
        if not is_authorized(context):
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "Invalid token")
        await self.run(request, context, None)

    async def Execute(self, request_iterator, context):
        if not is_authorized(context):
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "Invalid token")
        messages = request_iterator.__aiter__()
        first = await anext(messages, None)
        if first is None or not first.HasField("request"):
            await context.abort(
                grpc.StatusCode.INVALID_ARGUMENT, "The first message must contain the request"
            )
        await self.run(first.request, context, messages)

    async def Signal(self, request, context):
        if not is_authorized(context):
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "Invalid token")
        process = self.processes.get(request.id)
        if (
            process is None
            or process.returncode is not None
            or request.signal not in FORWARDED_SIGNALS
        ):
            return ffmpeg_pb2.SignalResponse(delivered=False)
        try:
            process.send_signal(request.signal)
        except ProcessLookupError:
            return ffmpeg_pb2.SignalResponse(delivered=False)
        logger.info(
            f"Sent {signal.Signals(request.signal).name} to pid {process.pid} for its client"
        )
        return ffmpeg_pb2.SignalResponse(delivered=True)

    @staticmethod
    async def reject(context, message, exit_code=1):
        """Answer a command that is not run the way the command itself would
        report an error."""
        await context.write(
            ffmpeg_pb2.CommandResponse(output=f"Error: {message}\n", stream="stderr")
        )
        await context.write(ffmpeg_pb2.CommandResponse(exit_code=exit_code, stream="exit_code"))

    async def run(self, request, context, stdin_messages):
        """Run a request. stdin_messages is an async iterator of ExecuteRequest
        whose stdin data is forwarded to the process, or None for no stdin."""
        # Before anything that can take time, such as the wait for a slot: the
        # client learns that this worker answers, and what it supports
        await context.send_initial_metadata(((FEATURES_HEADER, SERVER_FEATURES),))
        try:
            if request.raw_args or request.args:
                tokens = parse_request(request)
            else:
                # The heuristic for legacy command strings looks at the file
                # system. Without an answer from it: the plain heuristic.
                tokens = await check_path(parse_request, request)
                if tokens is None:
                    tokens = parse_request(request, is_file=lambda path: False)
        except ValueError as e:
            logger.warning(f"Rejecting malformed command {loggable_request(request)}: {e}")
            await self.reject(context, f"Malformed command: {e}")
            return

        # Check if the command is allowed
        if not tokens or tokens[0] not in ALLOWED_BINARIES:
            logger.warning(f"Rejecting disallowed command: {loggable(tokens)}")
            await self.reject(context, "Command not allowed")
            return
        refused = unsafe_hw_driver(tokens)
        if refused is not None:
            logger.warning(f"Rejecting a command ({refused}): {loggable(tokens)}")
            await self.reject(context, f"Command not allowed: {refused}")
            return

        binary = tokens[0]
        tokens[0] = binary_path(binary)
        logger.info(f"Received command: {loggable(tokens)}")
        cwd = await usable_cwd(request.cwd)

        is_ffmpeg = binary == "ffmpeg"
        holds_slot = needs_slot(binary, tokens) and await acquire_ffmpeg_slot(context)
        # From here to the try block nothing may await: a cancellation in
        # between would lose the slot
        binary_counters[binary].inc()
        if is_ffmpeg:
            ffmpeg_process_gauge.inc()
        gpu = gpu_assigner.acquire() if uses_cuda(tokens) else None
        process = None
        pumps = []
        stdin_forwarder = None
        call = asyncio.current_task()
        _active_calls.add(call)

        def start(directory):
            return asyncio.create_subprocess_exec(
                *tokens,
                stdin=(
                    asyncio.subprocess.DEVNULL
                    if stdin_messages is None
                    else asyncio.subprocess.PIPE
                ),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=child_environment(gpu),
                cwd=directory,
            )

        try:
            try:
                try:
                    process = await start(cwd)
                except OSError as e:
                    # The client's directory looked usable and is not (it is
                    # gone again, or entering it takes more than the permission
                    # bits say). Then as for a directory that is not here at
                    # all: the worker's own.
                    if cwd is None or e.filename != cwd:
                        raise
                    logger.info(
                        f"Cannot run in {loggable_text(cwd)} ({e.strerror}), "
                        "using the worker's own directory"
                    )
                    process = await start(None)
                if gpu is not None:
                    logger.info(f"{binary} (pid {process.pid}) runs on GPU {gpu}")
            except OSError as e:
                logger.error(f"Failed to start {tokens[0]}: {e}")
                await self.reject(context, f"Failed to start {binary}: {e}", exit_code=127)
                return
            if request.id and request.id not in self.processes:
                self.processes[request.id] = process

            # Tells the client the command runs here, before any output: from now
            # on it must not run the command again elsewhere (older clients
            # ignore this message, as they do any without output or exit code)
            await context.write(ffmpeg_pb2.CommandResponse(stream="started"))

            # Read stdout and stderr concurrently: reading them one after the
            # other deadlocks once the unread pipe fills up, and would delay
            # ffmpeg's progress output (stderr) until stdout is closed.
            queue = asyncio.Queue(maxsize=STREAM_QUEUE_SIZE)
            pumps = [
                asyncio.create_task(pump_stream(process.stdout, "stdout", queue, True)),
                asyncio.create_task(
                    pump_stream(process.stderr, "stderr", queue, request.raw_stderr)
                ),
            ]
            if stdin_messages is not None:
                stdin_forwarder = asyncio.create_task(
                    forward_stdin(stdin_messages, process.stdin)
                )
            open_streams = len(pumps)
            while open_streams:
                response = await queue.get()
                if response is None:
                    open_streams -= 1
                    continue
                await context.write(response)

            exit_code = await process.wait()
            logger.info(f"{binary} (pid {process.pid}) exited with code {exit_code}")
            await context.write(
                ffmpeg_pb2.CommandResponse(exit_code=exit_code, stream="exit_code")
            )
        except asyncio.CancelledError:
            logger.info(f"Call cancelled, stopping {binary} (pid {process.pid if process else '-'})")
            raise
        except Exception as e:
            # Typically a write to a client that is gone
            logger.info(
                f"Call failed ({type(e).__name__}), stopping {binary} "
                f"(pid {process.pid if process else '-'})"
            )
            raise
        finally:
            if process is not None and self.processes.get(request.id) is process:
                del self.processes[request.id]
            if stdin_forwarder is not None:
                stdin_forwarder.cancel()

            def release(_=None):
                if is_ffmpeg:
                    ffmpeg_process_gauge.dec()
                gpu_assigner.release(gpu)
                if holds_slot:
                    ffmpeg_slots.release()

            try:
                if process is not None and process.returncode is None:
                    # Shield the cleanup so a repeated cancellation cannot leave
                    # an orphaned ffmpeg process behind. The slot and the GPU are
                    # freed when the process is gone, also if a second cancellation
                    # ends this await early: otherwise they would leak, and once
                    # all slots leaked every further command would queue forever.
                    cleanup = stop_process_detached(process, pumps)
                    cleanup.add_done_callback(release)
                    await asyncio.shield(cleanup)
                else:
                    for pump in pumps:
                        pump.cancel()
                    release()
            finally:
                _active_calls.discard(call)


class HealthChecker:
    def __init__(self):
        # Where the test conversion is written: a directory of this worker's
        # own (mode 0700), not a guessable name in a shared temp directory
        self.workdir = None

    async def run(self):
        logger.info("Running initial health check...")
        try:
            while True:
                try:
                    healthy = await asyncio.wait_for(self.check(), HEALTHCHECK_TIMEOUT)
                except asyncio.TimeoutError:
                    logger.error(f"Health check timed out after {HEALTHCHECK_TIMEOUT}s")
                    healthy = False
                except Exception:
                    logger.exception("Health check crashed")
                    healthy = False
                if healthy != health_status["healthy"]:
                    logger.info(
                        f"Health status changed to {'healthy' if healthy else 'unhealthy'}"
                    )
                health_status["healthy"] = healthy
                healthy_gauge.set(1 if healthy else 0)
                await asyncio.sleep(HEALTHCHECK_INTERVAL)
        finally:
            if self.workdir is not None:
                shutil.rmtree(self.workdir, ignore_errors=True)

    async def check(self):
        if self.workdir is None:
            self.workdir = tempfile.mkdtemp(prefix="grpc-ffmpeg-health-")
        output = os.path.join(self.workdir, "out.mp4")

        # Run mediainfo on health check file
        returncode, media_info = await self.run_command(
            [binary_path("mediainfo"), HEALTHCHECK_FILE]
        )
        if returncode != 0 or "Video" not in media_info:
            logger.error(f"MediaInfo failed for {HEALTHCHECK_FILE}")
            return False

        try:
            os.remove(output)
        except FileNotFoundError:
            pass

        # Run ffmpeg conversion test
        returncode, _ = await self.run_command(
            [
                binary_path("ffmpeg"),
                "-nostdin",
                "-hide_banner",
                "-loglevel", "error",
                "-y",
                "-i", HEALTHCHECK_FILE,
                output,
            ]
        )
        if returncode != 0:
            logger.error("FFmpeg conversion test failed")
            return False

        # Check if output file is valid
        if not await asyncio.to_thread(self.is_file_valid, output):
            logger.error("Output file is not valid")
            return False

        logger.debug("Health check passed successfully")
        return True

    async def run_command(self, args):
        process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await process.communicate()
        finally:
            # Only reached with a live process if the check timed out
            if process.returncode is None:
                await asyncio.shield(stop_process_detached(process))

        if process.returncode != 0:
            error = stderr.decode("utf-8", errors="replace").strip()
            logger.error(f"Command '{shlex.join(args)}' failed with error: {error}")
        return process.returncode, stdout.decode("utf-8", errors="replace")

    @staticmethod
    def is_file_valid(filename):
        try:
            media_info = MediaInfo.parse(filename)
        except Exception as e:
            logger.error(f"Error checking file {filename}: {e}")
            return False
        return any(track.track_type == "Video" for track in media_info.tracks)


def listen_host():
    """Address to listen on: IPv6 and IPv4 ("[::]") where the host has IPv6,
    otherwise IPv4 only ("0.0.0.0"), as on most Kubernetes clusters."""
    if not socket.has_ipv6:
        return "0.0.0.0"
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::", 0))
    except OSError:
        return "0.0.0.0"
    return "[::]"


async def start_grpc_server():
    server = grpc.aio.server(options=GRPC_SERVER_OPTIONS)
    ffmpeg_pb2_grpc.add_FFmpegServiceServicer_to_server(FFmpegService(), server)

    ffmpeg_max_workers_gauge.set(MAX_FFMPEG_WORKERS)

    listen_addr = f"{listen_host()}:{GRPC_PORT}"
    if USE_SSL:
        with open(SSL_CERT_PATH, "rb") as f:
            certificate_chain = f.read()
        with open(SSL_KEY_PATH, "rb") as f:
            private_key = f.read()
        server_creds = grpc.ssl_server_credentials(((private_key, certificate_chain),))
        server.add_secure_port(listen_addr, server_creds)
        logger.info(f"Server started with SSL on {listen_addr}")
    else:
        server.add_insecure_port(listen_addr)
        logger.info(f"Server started without SSL on {listen_addr}")

    if VALID_TOKEN:
        logger.info("Token authentication enabled")
    else:
        logger.warning(
            f"ALLOW_UNAUTHENTICATED is set and VALID_TOKEN is not: anyone who can reach port "
            f"{GRPC_PORT} can run commands, and with them code, as this worker's user."
        )

    await server.start()
    return server


async def start_http_server():
    async def health_check(request):
        if health_status["healthy"]:
            return web.Response(text="OK")
        return web.Response(text="Health check failed", status=500)

    async def metrics(request):
        return web.Response(
            body=generate_latest(), headers={"Content-Type": CONTENT_TYPE_LATEST}
        )

    app = web.Application()
    app.router.add_get("/health", health_check)
    app.router.add_get("/metrics", metrics)  # Prometheus metrics endpoint

    # No access log: probes and scrapes would write a line every few seconds
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    # No host: all addresses, IPv4 and IPv6 where the host has it, like the
    # gRPC port. Probes of an IPv6-only pod would otherwise never succeed.
    site = web.TCPSite(runner, None, HTTP_PORT)
    await site.start()
    logger.info(
        f"http endpoint server started on http://localhost:{HTTP_PORT} /health and /metrics"
    )
    return runner


def unusable_render_nodes(directory="/dev/dri"):
    """The GPU render nodes that were handed to the worker and that it may not
    open."""
    try:
        names = sorted(name for name in os.listdir(directory) if name.startswith("renderD"))
    except OSError:
        return []
    nodes = [os.path.join(directory, name) for name in names]
    return [node for node in nodes if not os.access(node, os.R_OK | os.W_OK)]


def log_identity():
    """Says who the worker runs as, and what that user cannot do that the
    worker is probably meant to. /health does not show the latter: the health
    check converts in software, into a directory of its own."""
    if not hasattr(os, "geteuid"):
        return
    user, group = os.geteuid(), os.getegid()
    others = sorted(set(os.getgroups()) - {group})
    logger.info(
        f"Running as user {user}, group {group}"
        + (f", further groups {', '.join(map(str, others))}" if others else "")
    )
    if user == 0:
        logger.warning(
            "Running as root: so do the commands clients send. Run the worker as an "
            "unprivileged user (see the README)."
        )
        return
    locked = unusable_render_nodes()
    if locked:
        logger.warning(
            f"User {user} may not open {', '.join(locked)}: VAAPI and QSV commands that use it "
            "will fail. Give the worker the group that owns the device (--group-add, "
            "supplementalGroups) or the user it is meant to run as (--user, runAsUser)."
        )


def startup_errors():
    """Why the worker must not start as it is configured, if it must not."""
    errors = list(config_errors)
    if not VALID_TOKEN and not ALLOW_UNAUTHENTICATED:
        errors.append(
            "VALID_TOKEN is not set. Whoever can call this worker can run commands, and with "
            "them code, as its user, so clients must send a token. Set VALID_TOKEN, or set "
            "ALLOW_UNAUTHENTICATED=true to do without on a network you trust completely."
        )
    elif not (VALID_TOKEN.isascii() and VALID_TOKEN.isprintable()):
        errors.append(
            "VALID_TOKEN contains characters that cannot be sent in a gRPC header; "
            "use printable ASCII characters only."
        )
    return errors


async def main():
    global gpu_assigner
    log_identity()
    gpu_assigner = GpuAssigner(detect_cuda_devices(CUDA_DEVICES))
    if gpu_assigner.devices:
        logger.info(f"Spreading CUDA commands over GPUs {', '.join(gpu_assigner.devices)}")

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    grpc_server = await start_grpc_server()
    http_runner = await start_http_server()
    health_task = asyncio.create_task(HealthChecker().run())

    await stop_event.wait()
    logger.info("Received shutdown signal, shutting down...")

    health_task.cancel()
    # Stop accepting new calls; in-flight calls get a grace period, after
    # which they are cancelled and their processes terminated.
    await grpc_server.stop(SHUTDOWN_GRACE_PERIOD)
    # stop() returns once the remaining calls are cancelled, before they have
    # stopped their processes. Wait for that, or the processes would be killed
    # as the event loop closes, without their time to finish after SIGTERM.
    stopping = _active_calls | _cleanup_tasks
    if stopping:
        await asyncio.wait(stopping, timeout=PROCESS_TERM_TIMEOUT + 1)
    await http_runner.cleanup()
    await asyncio.gather(health_task, return_exceptions=True)
    logger.info("Shutdown complete.")


if __name__ == "__main__":
    errors = startup_errors()
    for error in errors:
        logger.error(error)
    if errors:
        sys.exit(1)
    try:
        asyncio.run(main())
    except Exception:
        logger.exception("Unhandled exception")
        sys.exit(1)
