"""Loads the worker (src/server/grpc-ffmpeg.py) once for all tests: its
Prometheus metrics can only be registered once per process. Also holds what
the test modules share."""
import asyncio
import importlib.util
import os
import pathlib
import sys

SERVER_DIR = pathlib.Path(__file__).resolve().parent.parent / "src" / "server"


def load():
    if "worker" not in sys.modules:
        sys.path.insert(0, str(SERVER_DIR))
        spec = importlib.util.spec_from_file_location("worker", SERVER_DIR / "grpc-ffmpeg.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules["worker"] = module
    return sys.modules["worker"]


class Aborted(AssertionError):
    """The worker aborted the call. An assertion error, so that an abort no
    test expects fails that test."""

    def __init__(self, code, details):
        super().__init__(f"aborted: {code} {details}")
        self.code = code
        self.details = details


class FakeContext:
    """Stands in for the gRPC context of a call: carries the metadata the
    client sent and collects what the worker sends back.

    stall_after: let that many responses through and then never return from
    write(), like a client that has stopped reading."""

    def __init__(self, metadata=(), stall_after=None):
        self.metadata = tuple(metadata)
        self.stall_after = stall_after
        self.initial_metadata = None
        self.responses = []

    def invocation_metadata(self):
        return self.metadata

    def peer(self):
        return "test-client"

    async def send_initial_metadata(self, metadata):
        self.initial_metadata = tuple(metadata)

    async def write(self, response):
        if self.stall_after is not None and len(self.responses) >= self.stall_after:
            await asyncio.Event().wait()
        self.responses.append(response)

    async def abort(self, code, details):
        raise Aborted(code, details)

    def output(self, stream):
        """Everything received on "stdout" or "stderr"."""
        return b"".join(
            r.binary_output or r.output.encode() for r in self.responses if r.stream == stream
        )

    @property
    def exit_code(self):
        last = self.responses[-1]
        assert last.stream == "exit_code", last
        return last.exit_code


def executable(directory, name, script):
    """A shell script that plays ffmpeg, ffprobe, ... for a test."""
    path = os.path.join(directory, name)
    with open(path, "w") as f:
        f.write("#!/bin/sh\n" + script + "\n")
    os.chmod(path, 0o755)
    return path


async def wait_until(condition, task=None, timeout=10):
    """Waits for condition() to hold. Fails right away, with the task's own
    error, if the task under test ends first: a test must not wait forever
    for something a crashed call will never do."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if task is not None and task.done():
            task.result()
            raise AssertionError("the call ended before the expected state was reached")
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out waiting for the expected state")
        await asyncio.sleep(0.01)
