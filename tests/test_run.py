"""Tests for how the worker runs, relays and stops commands.

Run from the repository root, with the gRPC stubs generated into gen/ (see
CONTRIBUTING.md):
    PYTHONPATH=gen python -m unittest discover tests
"""
import asyncio
import os
import signal
import tempfile
import threading
import time
import unittest
from unittest import mock

import grpc
from prometheus_client import REGISTRY

import worker_module
from worker_module import Aborted, FakeContext, executable, wait_until

worker = worker_module.load()
pb = worker.ffmpeg_pb2


class RunTestCase(unittest.TestCase):
    """Runs commands against shell scripts that play the binaries."""

    def setUp(self):
        worker.binary_path.cache_clear()
        self.addCleanup(worker.binary_path.cache_clear)
        self.prefix = tempfile.TemporaryDirectory()
        self.addCleanup(self.prefix.cleanup)
        patcher = mock.patch.object(worker, "BINARY_PATH_PREFIX", self.prefix.name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def script(self, name, body):
        return executable(self.prefix.name, name, body)

    def run_command(self, args, stdin=None, **fields):
        context = FakeContext()
        request = pb.CommandRequest(args=args, raw_stderr=True, **fields)
        asyncio.run(worker.FFmpegService().run(request, context, stdin))
        return context


class RunTest(RunTestCase):
    def test_reports_start_before_any_output(self):
        self.script("ffprobe", "echo out; echo err >&2; exit 3")
        context = self.run_command(["ffprobe", "-version"])
        responses = context.responses
        self.assertEqual(responses[0].stream, "started")
        self.assertFalse(responses[0].binary_output or responses[0].output)
        self.assertEqual(context.output("stdout"), b"out\n")
        self.assertEqual(context.output("stderr"), b"err\n")
        self.assertEqual(context.exit_code, 3)

    def test_says_what_it_supports_before_the_command_starts(self):
        self.script("ffprobe", "exit 0")
        context = self.run_command(["ffprobe"])
        self.assertEqual(dict(context.initial_metadata), {worker.FEATURES_HEADER: "started,signal"})

    def test_no_start_for_a_missing_binary(self):
        with tempfile.TemporaryDirectory() as empty, mock.patch.dict(os.environ, {"PATH": empty}):
            context = self.run_command(["ffprobe", "-version"])
        self.assertNotIn("started", [r.stream for r in context.responses])
        self.assertEqual(context.exit_code, 127)

    def test_rejects_other_binaries_and_malformed_arguments(self):
        for args in (["sh", "-c", "id"], ["/bin/sh"], ["./ffmpeg"], ["ffmpeg "], ["FFMPEG"], [""]):
            context = self.run_command(args)
            self.assertEqual(context.exit_code, 1, args)
            self.assertIn(b"not allowed", context.output("stderr"))
        self.script("ffmpeg", "echo ran")
        context = self.run_command(["ffmpeg", "-i", "a\x00b"])
        self.assertEqual((context.exit_code, context.output("stdout")), (1, b""))
        self.assertIn(b"Malformed", context.output("stderr"))

    def test_rejects_a_hardware_driver_that_is_a_path(self):
        self.script("ffmpeg", "echo ran")
        device = "vaapi=va:/dev/dri/renderD128,driver=../../../../tmp/x"
        context = self.run_command(["ffmpeg", "-init_hw_device", device, "-i", "a.mkv", "o.ts"])
        self.assertEqual((context.exit_code, context.output("stdout")), (1, b""))
        self.assertIn(b"driver", context.output("stderr"))
        context = self.run_command(["ffmpeg", "-init_hw_device", "vaapi=va:,driver=iHD", "-version"])
        self.assertEqual((context.exit_code, context.output("stdout")), (0, b"ran\n"))
        # The same under the other spellings ffmpeg accepts
        for arguments in (
            ["-init_hw_device", "vaapi=va:/dev/dri/renderD128,DRIVER=../../x"],
            ["-init_hw_device:0", device],
            ["-/init_hw_device", "/tmp/device.txt"],
        ):
            context = self.run_command(["ffmpeg", *arguments, "-i", "a.mkv", "o.ts"])
            self.assertEqual((context.exit_code, context.output("stdout")), (1, b""), arguments)

    def test_a_refused_command_does_not_put_credentials_into_the_log(self):
        self.script("ffmpeg", "echo ran")
        with self.assertLogs(worker.logger, "WARNING") as logs:
            self.run_command(["ffmpeg", "-i", "rtsp://admin:hunter2@cam/1", "a\x00b"])
        self.assertNotIn("hunter2", "".join(logs.output))
        self.assertIn("rtsp://***@cam/1", "".join(logs.output))

    def test_exact_bytes_of_arguments_reach_the_binary(self):
        self.script("ffprobe", 'printf "%s" "$1"')
        name = b"/media/Am\xe9lie \xff.mkv"
        context = self.run_command(["ffprobe", "lossy"], raw_args=[b"ffprobe", name])
        self.assertEqual(context.output("stdout"), name)

    def test_runs_in_the_clients_working_directory_if_it_exists_here(self):
        self.script("ffprobe", "pwd")
        with tempfile.TemporaryDirectory() as directory:
            directory = os.path.realpath(directory)
            context = self.run_command(["ffprobe"], cwd=os.fsencode(directory))
            self.assertEqual(context.output("stdout"), os.fsencode(directory) + b"\n")
        here = os.fsencode(os.getcwd()) + b"\n"
        for missing in (os.fsencode(directory), b"relative/path", b"C:\\Users\\jellyfin", b""):
            context = self.run_command(["ffprobe"], cwd=missing)
            self.assertEqual(context.output("stdout"), here, missing)

    @unittest.skipIf(os.geteuid() == 0, "root may enter every directory")
    def test_a_directory_the_worker_may_not_enter_is_not_used(self):
        # /root exists in the image, and the worker's user may not enter it: a
        # command started from a root shell there must run all the same
        self.script("ffprobe", "pwd")
        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o000)
            try:
                context = self.run_command(["ffprobe"], cwd=os.fsencode(directory))
            finally:
                os.chmod(directory, 0o700)
        self.assertEqual(context.exit_code, 0)
        self.assertEqual(context.output("stdout"), os.fsencode(os.getcwd()) + b"\n")

    def test_a_directory_that_cannot_be_used_after_all_is_not_used(self):
        # It passed the check and the process still cannot start in it
        self.script("ffprobe", "pwd")

        async def gone(raw):
            return "/it/was/here/a/moment/ago"

        with mock.patch.object(worker, "usable_cwd", gone), self.assertNoLogs(worker.logger, "ERROR"):
            context = self.run_command(["ffprobe"], cwd=b"/it/was/here/a/moment/ago")
        self.assertEqual(context.exit_code, 0)
        self.assertEqual(context.output("stdout"), os.fsencode(os.getcwd()) + b"\n")

    def test_commands_do_not_see_the_token(self):
        self.script("ffprobe", 'echo "token=[$VALID_TOKEN] other=[$OTHER_SETTING]"')
        with mock.patch.dict(os.environ, {"VALID_TOKEN": "secret", "OTHER_SETTING": "kept"}):
            context = self.run_command(["ffprobe"])
        self.assertEqual(context.output("stdout"), b"token=[] other=[kept]\n")

    def test_queries_do_not_wait_for_a_slot(self):
        self.script("ffmpeg", "echo ffmpeg version 8")
        slots = asyncio.Semaphore(0)
        with mock.patch.object(worker, "ffmpeg_slots", slots):
            # No slot is free, and none is needed
            self.assertEqual(self.run_command(["ffmpeg", "-version"]).exit_code, 0)
        acquire = mock.AsyncMock(return_value=False)
        with mock.patch.object(worker, "acquire_ffmpeg_slot", acquire):
            self.run_command(["ffmpeg", "-version"])
            acquire.assert_not_called()
            # A transcode does wait for one
            self.run_command(["ffmpeg", "-i", "a.mkv", "o.ts"])
            acquire.assert_called_once()

    def test_counts_commands_once_they_run(self):
        self.script("ffmpeg", "exit 0")
        def count():
            return REGISTRY.get_sample_value("ffmpeg_commands_total")

        before = count()
        self.run_command(["ffmpeg", "-version"])
        self.assertEqual(count(), before + 1)

        async def rejected():
            slots = asyncio.Semaphore(1)
            await slots.acquire()
            with mock.patch.object(worker, "ffmpeg_slots", slots), \
                    mock.patch.object(worker, "FFMPEG_QUEUE_TIMEOUT", 0.05):
                request = pb.CommandRequest(args=["ffmpeg", "-i", "a.mkv", "o.ts"])
                with self.assertRaises(Aborted) as raised:
                    await worker.FFmpegService().run(request, FakeContext(), None)
                self.assertEqual(raised.exception.code, grpc.StatusCode.RESOURCE_EXHAUSTED)

        asyncio.run(rejected())
        # A command that never got a slot did not run
        self.assertEqual(count(), before + 1)


class StdinTest(RunTestCase):
    def test_forwards_stdin_and_closes_it_at_the_end(self):
        self.script("ffmpeg", "exec cat")

        async def messages():
            yield pb.ExecuteRequest(stdin=b"hello ")
            yield pb.ExecuteRequest()
            yield pb.ExecuteRequest(stdin=b"world")

        context = self.run_command(["ffmpeg"], stdin=messages())
        self.assertEqual(context.output("stdout"), b"hello world")
        self.assertEqual(context.exit_code, 0)

    def test_a_command_that_exits_does_not_wait_for_stdin(self):
        self.script("ffmpeg", "echo done")

        async def never_ends():
            await asyncio.Event().wait()
            yield pb.ExecuteRequest()

        context = self.run_command(["ffmpeg"], stdin=never_ends())
        self.assertEqual((context.output("stdout"), context.exit_code), (b"done\n", 0))


class SignalTest(RunTestCase):
    def test_signal_reaches_the_process_and_the_call_ends_with_its_exit_code(self):
        self.script("ffmpeg", "trap 'echo finishing; exit 7' TERM; echo ready; while :; do sleep 0.02; done")

        async def scenario():
            service = worker.FFmpegService()
            context = FakeContext()
            request = pb.CommandRequest(args=["ffmpeg", "-version"], id="run-1", raw_stderr=True)
            task = asyncio.create_task(service.run(request, context, None))
            await wait_until(lambda: context.output("stdout") == b"ready\n", task)

            async def send(run, number):
                response = await service.Signal(pb.SignalRequest(id=run, signal=number), FakeContext())
                return response.delivered

            # Only the signals a client can meaningfully pass on, only to its own run
            self.assertFalse(await send("run-1", signal.SIGKILL))
            self.assertFalse(await send("run-1", 0))
            self.assertFalse(await send("another-run", signal.SIGTERM))
            self.assertFalse(await send("", signal.SIGTERM))
            self.assertTrue(await send("run-1", signal.SIGTERM))
            await asyncio.wait_for(task, 10)
            self.assertEqual(context.output("stdout"), b"ready\nfinishing\n")
            self.assertEqual(context.exit_code, 7)
            # The run is over
            self.assertFalse(await send("run-1", signal.SIGTERM))
            self.assertEqual(service.processes, {})

        asyncio.run(scenario())

    def test_signal_needs_the_token(self):
        async def scenario():
            with mock.patch.object(worker, "VALID_TOKEN", "secret"):
                with self.assertRaises(Aborted) as raised:
                    await worker.FFmpegService().Signal(pb.SignalRequest(id="x", signal=15), FakeContext())
                self.assertEqual(raised.exception.code, grpc.StatusCode.UNAUTHENTICATED)

        asyncio.run(scenario())


class StopTest(RunTestCase):
    """Cancelled calls: the process is stopped and everything it held is freed."""

    def start(self, context, args=("ffmpeg", "-i", "a.mkv", "-f", "nut", "-")):
        request = pb.CommandRequest(args=list(args), raw_stderr=True)
        return asyncio.create_task(worker.FFmpegService().run(request, context, None))

    def test_a_second_cancel_still_frees_the_slot(self):
        # An ffmpeg stuck on a network drive ignores SIGTERM; while the worker
        # waits to kill it, gRPC may cancel the call again
        self.script("ffmpeg", "trap '' TERM; exec sleep 30")

        async def scenario():
            slots = asyncio.Semaphore(1)
            with mock.patch.object(worker, "ffmpeg_slots", slots), \
                    mock.patch.object(worker, "PROCESS_TERM_TIMEOUT", 0.5):
                context = FakeContext()
                task = self.start(context)
                await wait_until(lambda: context.responses, task)
                task.cancel()
                await asyncio.sleep(0.1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                await asyncio.wait_for(slots.acquire(), 5)

        asyncio.run(scenario())

    def test_unread_output_does_not_keep_the_slot(self):
        # The client stopped reading, so the output backs up and the process
        # blocks on its full pipe. Like ffmpeg, it does not die from SIGTERM
        # in that state. Once nobody read the pipes while it was stopped: the
        # worker then never saw the process end, and the slot was gone for good.
        self.script("ffmpeg", "trap '' TERM; exec head -c 4000000000 /dev/zero")

        async def scenario():
            slots = asyncio.Semaphore(1)
            with mock.patch.object(worker, "ffmpeg_slots", slots), \
                    mock.patch.object(worker, "PROCESS_TERM_TIMEOUT", 0.5):
                context = FakeContext(stall_after=2)  # "started" and one chunk
                task = self.start(context)
                await wait_until(lambda: len(context.responses) == 2, task)
                await asyncio.sleep(0.3)  # until queue and pipe are full
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 20)
                await asyncio.wait_for(slots.acquire(), 5)
                self.assertEqual(worker._cleanup_tasks, set())

        asyncio.run(scenario())

    def test_unread_output_does_not_delay_the_stop(self):
        # The same with a process that does end on SIGTERM: that has to be
        # noticed at once, not after the time it would be given before SIGKILL
        self.script("ffmpeg", "exec head -c 4000000000 /dev/zero")

        async def scenario():
            slots = asyncio.Semaphore(1)
            with mock.patch.object(worker, "ffmpeg_slots", slots), \
                    mock.patch.object(worker, "PROCESS_TERM_TIMEOUT", 30), \
                    self.assertNoLogs(worker.logger, "WARNING"):
                context = FakeContext(stall_after=2)
                task = self.start(context)
                await wait_until(lambda: len(context.responses) == 2, task)
                await asyncio.sleep(0.3)
                started = time.monotonic()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 20)
                await asyncio.wait_for(slots.acquire(), 5)
                self.assertLess(time.monotonic() - started, 5)

        asyncio.run(scenario())

    def test_a_failed_write_stops_the_process(self):
        # A client that disappears mid-write surfaces as an error, not a cancellation
        self.script("ffmpeg", "echo one; exec sleep 30")

        class GoneContext(FakeContext):
            async def write(self, response):
                if len(self.responses) >= 1:
                    raise ConnectionError("client is gone")
                await super().write(response)

        async def scenario():
            slots = asyncio.Semaphore(1)
            with mock.patch.object(worker, "ffmpeg_slots", slots):
                with self.assertRaises(ConnectionError):
                    await asyncio.wait_for(self.start(GoneContext()), 10)
                await asyncio.wait_for(slots.acquire(), 5)

        asyncio.run(scenario())


class PathCheckTest(unittest.TestCase):
    """Looking at paths that clients name must not hold up the worker."""

    def test_answers_with_what_the_check_says(self):
        async def scenario():
            self.assertTrue(await worker.check_path(os.path.isdir, tempfile.gettempdir()))
            self.assertFalse(await worker.check_path(os.path.isdir, "/no/such/directory"))
            with self.assertRaises(ValueError):
                await worker.check_path(int, "not a number")
            self.assertEqual(worker._path_checks, 0)

        asyncio.run(scenario())

    def test_a_check_that_hangs_is_left_behind(self):
        async def scenario():
            release = threading.Event()
            with mock.patch.object(worker, "PATH_CHECK_TIMEOUT", 0.1), \
                    mock.patch.object(worker, "MAX_PATH_CHECKS", 2), \
                    self.assertLogs(worker.logger, "WARNING"):
                started = time.monotonic()
                # Like a stat() on a mount that has stopped answering
                self.assertIsNone(await worker.check_path(release.wait))
                self.assertIsNone(await worker.check_path(release.wait))
                self.assertLess(time.monotonic() - started, 2)
                # Two hang: further checks are not even tried, and cost nothing
                started = time.monotonic()
                self.assertIsNone(await worker.check_path(os.path.isdir, tempfile.gettempdir()))
                self.assertLess(time.monotonic() - started, 0.05)
                self.assertEqual(worker._path_checks, 2)
                # The mount is back
                release.set()
                await wait_until(lambda: worker._path_checks == 0)
                self.assertTrue(await worker.check_path(os.path.isdir, tempfile.gettempdir()))

        asyncio.run(scenario())

    def test_the_working_directory_is_given_up_when_it_cannot_be_checked(self):
        async def scenario():
            with mock.patch.object(worker, "MAX_PATH_CHECKS", 0):
                self.assertIsNone(await worker.usable_cwd(os.fsencode(tempfile.gettempdir())))
                # Nothing needs to be asked about the root directory
                self.assertEqual(await worker.usable_cwd(b"/"), "/")
            self.assertEqual(await worker.usable_cwd(os.fsencode(tempfile.gettempdir())), tempfile.gettempdir())

        asyncio.run(scenario())

    def test_a_legacy_command_is_read_without_the_file_system_then(self):
        self.addCleanup(worker.binary_path.cache_clear)
        with tempfile.TemporaryDirectory() as prefix, mock.patch.object(worker, "BINARY_PATH_PREFIX", prefix):
            worker.binary_path.cache_clear()
            executable(prefix, "ffmpeg", 'for a in "$@"; do printf "[%s]" "$a"; done')
            existing = os.path.join(prefix, "ffmpeg")  # a file that exists

            def run(command):
                context = FakeContext()
                asyncio.run(worker.FFmpegService().run(pb.CommandRequest(command=command), context, None))
                return context.output("stdout").decode()

            self.assertEqual(run(f"ffmpeg -i {existing} out.mp4"), f"[-i][{existing}][out.mp4]")
            with mock.patch.object(worker, "MAX_PATH_CHECKS", 0):
                # As before there was a look at the file system
                self.assertEqual(run(f"ffmpeg -i {existing} out.mp4"), f"[-i][{existing} out.mp4]")


class QueueTest(unittest.TestCase):
    def test_waits_for_a_slot_up_to_the_timeout(self):
        async def scenario():
            slots = asyncio.Semaphore(1)
            await slots.acquire()
            with mock.patch.object(worker, "ffmpeg_slots", slots), \
                    mock.patch.object(worker, "FFMPEG_QUEUE_TIMEOUT", 0.05):
                with self.assertRaises(Aborted) as raised:
                    await worker.acquire_ffmpeg_slot(FakeContext())
                self.assertEqual(raised.exception.code, grpc.StatusCode.RESOURCE_EXHAUSTED)
                slots.release()
                self.assertTrue(await worker.acquire_ffmpeg_slot(FakeContext()))
                self.assertTrue(slots.locked())

        asyncio.run(scenario())

    def test_a_call_cancelled_while_queued_takes_no_slot(self):
        async def scenario():
            slots = asyncio.Semaphore(1)
            await slots.acquire()
            with mock.patch.object(worker, "ffmpeg_slots", slots), \
                    mock.patch.object(worker, "FFMPEG_QUEUE_TIMEOUT", 0):
                waiting = asyncio.create_task(worker.acquire_ffmpeg_slot(FakeContext()))
                await asyncio.sleep(0.05)
                waiting.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiting
                slots.release()
                await asyncio.wait_for(slots.acquire(), 1)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
