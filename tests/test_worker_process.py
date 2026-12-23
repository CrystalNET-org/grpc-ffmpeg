"""Tests against the worker as it really runs: its own process, a gRPC
connection, the HTTP endpoint, signals.

Run from the repository root, with the gRPC stubs generated into gen/ (see
CONTRIBUTING.md):
    PYTHONPATH=gen python -m unittest discover tests
"""
import http.client
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

import grpc

import worker_module
from worker_module import SERVER_DIR, executable

worker = worker_module.load()
pb = worker.ffmpeg_pb2
pb_grpc = worker.ffmpeg_pb2_grpc

TOKEN = (("authorization", "Bearer secret"),)
WORKER_SETTINGS = {
    "VALID_TOKEN", "ALLOW_UNAUTHENTICATED", "USE_SSL", "SSL_CERT_PATH", "SSL_KEY_PATH",
    "LOG_LEVEL", "MAX_FFMPEG_WORKERS", "FFMPEG_QUEUE_TIMEOUT", "SHUTDOWN_GRACE_PERIOD",
    "CUDA_DEVICES", "HEALTHCHECK_INTERVAL", "HEALTHCHECK_TIMEOUT", "HEALTHCHECK_FILE",
}


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def has_ipv6_loopback():
    try:
        with socket.socket(socket.AF_INET6) as probe:
            probe.bind(("::1", 0))
        return True
    except OSError:
        return False


class Worker:
    """A worker process with shell scripts as its binaries."""

    def __init__(self, **settings):
        self.directory = tempfile.TemporaryDirectory()
        self.prefix = os.path.join(self.directory.name, "bin")
        os.mkdir(self.prefix)
        self.grpc_port, self.http_port = free_port(), free_port()
        env = {
            # Not whatever worker settings the developer's shell happens to have
            **{name: value for name, value in os.environ.items() if name not in WORKER_SETTINGS},
            "GRPC_PORT": str(self.grpc_port),
            "HTTP_PORT": str(self.http_port),
            "BINARY_PATH_PREFIX": self.prefix,
            "VALID_TOKEN": "secret",
            # No sample file: the health check then stops before it would run
            # the scripts that play ffmpeg here
            "HEALTHCHECK_FILE": os.path.join(self.directory.name, "no-sample.mkv"),
            "HEALTHCHECK_INTERVAL": "3600",
            "TMPDIR": self.directory.name,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        env.update(settings)
        self.env = {name: value for name, value in env.items() if value is not None}
        self.process = None

    def script(self, name, body):
        return executable(self.prefix, name, body)

    def path(self, name):
        return os.path.join(self.directory.name, name)

    def start(self):
        self.process = subprocess.Popen(
            [sys.executable, str(SERVER_DIR / "grpc-ffmpeg.py")],
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        return self

    def wait_until_serving(self, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise AssertionError(f"the worker exited: {self.process.stderr.read()}")
            try:
                socket.create_connection(("127.0.0.1", self.grpc_port), timeout=0.2).close()
                socket.create_connection(("127.0.0.1", self.http_port), timeout=0.2).close()
                return self
            except OSError:
                time.sleep(0.05)
        raise AssertionError("the worker did not start listening")

    def channel(self):
        return grpc.insecure_channel(f"127.0.0.1:{self.grpc_port}")

    def stop(self):
        """Stops the worker and returns what it logged."""
        log = ""
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
            try:
                log = self.process.communicate(timeout=30)[1]
            except subprocess.TimeoutExpired:
                self.process.kill()
                log = self.process.communicate()[1]
        self.directory.cleanup()
        return log


def wait_for_file(path, timeout=10):
    deadline = time.monotonic() + timeout
    while not os.path.exists(path):
        if time.monotonic() > deadline:
            raise AssertionError(f"{path} did not appear")
        time.sleep(0.02)


class StartupTest(unittest.TestCase):
    def outcome(self, **settings):
        worker_process = Worker(**settings).start()
        try:
            code = worker_process.process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            code = None
        return code, worker_process.stop()

    def test_refuses_to_start_without_a_token(self):
        code, log = self.outcome(VALID_TOKEN=None)
        self.assertEqual(code, 1)
        self.assertIn("VALID_TOKEN is not set", log)
        code, log = self.outcome(VALID_TOKEN="")
        self.assertEqual(code, 1)

    def test_starts_without_a_token_only_when_told_to(self):
        worker_process = Worker(VALID_TOKEN=None, ALLOW_UNAUTHENTICATED="true").start()
        try:
            worker_process.wait_until_serving()
        finally:
            log = worker_process.stop()
        self.assertIn("anyone who can reach port", log)

    def test_refuses_a_setting_that_may_or_may_not_mean_tls(self):
        code, log = self.outcome(USE_SSL="enabled")
        self.assertEqual(code, 1)
        self.assertIn("USE_SSL", log)

    def test_a_typo_in_the_log_level_does_not_stop_it(self):
        worker_process = Worker(LOG_LEVEL="verbose").start()
        try:
            worker_process.wait_until_serving()
        finally:
            log = worker_process.stop()
        self.assertIn("Unknown LOG_LEVEL", log)


class ServingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.worker = Worker()
        cls.worker.script("ffprobe", 'echo "args: $*"; echo problem >&2; exit 4')
        cls.worker.script("ffmpeg", "exec cat")
        cls.worker.start().wait_until_serving()
        cls.channel = cls.worker.channel()
        cls.stub = pb_grpc.FFmpegServiceStub(cls.channel)

    @classmethod
    def tearDownClass(cls):
        cls.channel.close()
        cls.worker.stop()

    def test_calls_need_the_token(self):
        request = pb.CommandRequest(args=["ffprobe", "-version"])
        for metadata in ((), (("authorization", "Bearer wrong"),)):
            with self.assertRaises(grpc.RpcError) as raised:
                list(self.stub.ExecuteCommand(request, metadata=metadata, timeout=10))
            self.assertEqual(raised.exception.code(), grpc.StatusCode.UNAUTHENTICATED)
            with self.assertRaises(grpc.RpcError) as raised:
                list(self.stub.Execute(iter([pb.ExecuteRequest(request=request)]), metadata=metadata, timeout=10))
            self.assertEqual(raised.exception.code(), grpc.StatusCode.UNAUTHENTICATED)
            with self.assertRaises(grpc.RpcError) as raised:
                self.stub.Signal(pb.SignalRequest(id="x", signal=15), metadata=metadata, timeout=10)
            self.assertEqual(raised.exception.code(), grpc.StatusCode.UNAUTHENTICATED)

    def test_runs_a_command(self):
        request = pb.CommandRequest(args=["ffprobe", "a b", "c"], raw_stderr=True)
        call = self.stub.ExecuteCommand(request, metadata=TOKEN, timeout=10)
        responses = list(call)
        self.assertEqual(dict(call.initial_metadata())[worker.FEATURES_HEADER], "started,signal")
        self.assertEqual(responses[0].stream, "started")
        self.assertEqual(
            b"".join(r.binary_output for r in responses if r.stream == "stdout"), b"args: a b c\n"
        )
        self.assertEqual(
            b"".join(r.binary_output for r in responses if r.stream == "stderr"), b"problem\n"
        )
        self.assertEqual((responses[-1].stream, responses[-1].exit_code), ("exit_code", 4))

    def test_forwards_stdin(self):
        messages = [
            pb.ExecuteRequest(request=pb.CommandRequest(args=["ffmpeg"], raw_stderr=True)),
            pb.ExecuteRequest(stdin=b"through "),
            pb.ExecuteRequest(stdin=b"the worker"),
        ]
        responses = list(self.stub.Execute(iter(messages), metadata=TOKEN, timeout=10))
        self.assertEqual(
            b"".join(r.binary_output for r in responses if r.stream == "stdout"), b"through the worker"
        )
        self.assertEqual(responses[-1].exit_code, 0)

    def test_the_first_message_must_be_the_request(self):
        with self.assertRaises(grpc.RpcError) as raised:
            list(self.stub.Execute(iter([pb.ExecuteRequest(stdin=b"x")]), metadata=TOKEN, timeout=10))
        self.assertEqual(raised.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)

    def get(self, host, path):
        connection = http.client.HTTPConnection(host, self.worker.http_port, timeout=10)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def test_health_and_metrics_over_ipv4(self):
        # The health check itself needs real binaries: 200 or 500 both show the endpoint
        self.assertIn(self.get("127.0.0.1", "/health")[0], (200, 500))
        status, body = self.get("127.0.0.1", "/metrics")
        self.assertEqual(status, 200)
        self.assertIn(b"ffmpeg_max_workers", body)

    @unittest.skipUnless(has_ipv6_loopback(), "no IPv6 on this host")
    def test_health_over_ipv6(self):
        # The readiness probe of a pod with an IPv6 address
        self.assertIn(self.get("::1", "/health")[0], (200, 500))


class ShutdownTest(unittest.TestCase):
    def test_a_running_command_gets_to_finish_after_sigterm(self):
        # ffmpeg finalizes its output on SIGTERM. On shutdown the worker
        # passes the signal on and has to give the process its time, as it
        # does when a client cancels.
        worker_process = Worker(SHUTDOWN_GRACE_PERIOD="1")
        ready, final = worker_process.path("ready"), worker_process.path("final")
        worker_process.script(
            "ffmpeg",
            f"trap 'sleep 1; echo done > {final}; exit 0' TERM; echo > {ready}; while :; do sleep 0.05; done",
        )
        worker_process.start().wait_until_serving()
        try:
            with worker_process.channel() as channel:
                stub = pb_grpc.FFmpegServiceStub(channel)
                call = stub.ExecuteCommand(pb.CommandRequest(args=["ffmpeg", "-i", "a.mkv"]), metadata=TOKEN)
                wait_for_file(ready)
                worker_process.process.send_signal(signal.SIGTERM)
                self.assertEqual(worker_process.process.wait(timeout=30), 0)
                self.assertTrue(os.path.exists(final), "the command was killed before it finished")
                call.cancel()
        finally:
            worker_process.stop()


if __name__ == "__main__":
    unittest.main()
