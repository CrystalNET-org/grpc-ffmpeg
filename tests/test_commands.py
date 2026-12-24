"""Tests for how the worker reads its configuration and the commands it gets.

Run from the repository root, with the gRPC stubs generated into gen/ (see
CONTRIBUTING.md):
    PYTHONPATH=gen python -m unittest discover tests
"""
import logging
import os
import tempfile
import unittest
from unittest import mock

import worker_module
from worker_module import executable

worker = worker_module.load()


class BinaryPathTest(unittest.TestCase):
    def setUp(self):
        worker.binary_path.cache_clear()
        self.addCleanup(worker.binary_path.cache_clear)

    def test_prefers_the_prefix_directory(self):
        with tempfile.TemporaryDirectory() as prefix, tempfile.TemporaryDirectory() as bin_dir:
            executable(bin_dir, "mediainfo", "exit 0")
            in_prefix = executable(prefix, "ffmpeg", "exit 0")
            with mock.patch.object(worker, "BINARY_PATH_PREFIX", prefix), \
                    mock.patch.dict(os.environ, {"PATH": bin_dir}):
                self.assertEqual(worker.binary_path("ffmpeg"), in_prefix)
                # Not part of jellyfin-ffmpeg: from PATH, like /usr/bin/mediainfo in the image
                self.assertEqual(worker.binary_path("mediainfo"), os.path.join(bin_dir, "mediainfo"))
                # Nowhere: the prefix path, so the error names where it was expected
                self.assertEqual(worker.binary_path("vainfo"), os.path.join(prefix, "vainfo"))


class NeedsSlotTest(unittest.TestCase):
    def test_transcodes_and_extractions(self):
        self.assertTrue(worker.needs_slot("ffmpeg", "ffmpeg -i a.mkv -c:v libx264 o.ts".split()))
        self.assertTrue(worker.needs_slot("ffmpeg", "ffmpeg -ss 10 -i a.mkv -frames:v 1 o.jpg".split()))

    def test_filter_graphs_with_their_own_sources(self):
        # No -i, but a full encode all the same
        tokens = ["ffmpeg", "-filter_complex", "testsrc2=d=600[v]", "-map", "[v]", "o.mkv"]
        self.assertTrue(worker.needs_slot("ffmpeg", tokens))
        self.assertTrue(worker.needs_slot("ffmpeg", ["ffmpeg", "-lavfi", "movie=a.mkv", "o.mkv"]))
        self.assertTrue(worker.needs_slot("ffmpeg", ["ffmpeg", "-/filter_complex", "g.txt", "o.mkv"]))
        self.assertTrue(worker.needs_slot("ffmpeg", ["ffmpeg", "-filter_complex:0", "testsrc2", "o.mkv"]))

    def test_queries_and_other_binaries(self):
        self.assertFalse(worker.needs_slot("ffmpeg", "ffmpeg -version".split()))
        self.assertFalse(worker.needs_slot("ffmpeg", "ffmpeg -hide_banner -encoders".split()))
        self.assertFalse(worker.needs_slot("ffmpeg", "ffmpeg -hide_banner -filters".split()))
        self.assertFalse(worker.needs_slot("ffmpeg", "ffmpeg -h filter=scale_cuda".split()))
        self.assertFalse(worker.needs_slot("ffprobe", "ffprobe -i a.mkv".split()))
        # A value is not an option
        self.assertFalse(worker.needs_slot("ffmpeg", ["ffmpeg", "-f", "lavfi", "-version"]))


class OptionNameTest(unittest.TestCase):
    def test_reads_option_names_like_ffmpeg(self):
        self.assertEqual(worker.option_name("-init_hw_device"), ("init_hw_device", False))
        self.assertEqual(worker.option_name("-init_hw_device:0"), ("init_hw_device", False))
        self.assertEqual(worker.option_name("-c:v:0"), ("c", False))
        self.assertEqual(worker.option_name("-/filter_complex"), ("filter_complex", True))
        self.assertEqual(worker.option_name("-/init_hw_device:x"), ("init_hw_device", True))

    def test_other_tokens_are_no_options(self):
        for token in ("", "-", "out.mkv", "init_hw_device", "/media/-i"):
            self.assertEqual(worker.option_name(token), (None, False), token)


class HardwareDriverTest(unittest.TestCase):
    def test_devices_as_jellyfin_writes_them(self):
        for device in (
            "cuda=cu:0",
            "vaapi=va:/dev/dri/renderD128",
            "vaapi=va:/dev/dri/renderD128,driver=iHD",
            "vaapi=va:,vendor_id=0x8086,driver=iHD",
            "vaapi=va:/dev/dri/renderD128,driver=i965,kernel_driver=i915",
            "qsv=qs@va",
            "vulkan=vk@cu",
            "opencl=ocl@va",
        ):
            self.assertIsNone(worker.unsafe_hw_driver(["ffmpeg", "-init_hw_device", device]), device)

    def test_driver_that_is_a_path(self):
        for option, device in (
            ("-init_hw_device", "vaapi=va:/dev/dri/renderD128,driver=../../../tmp/x"),
            ("-init_hw_device", "vaapi=va:,driver=/tmp/x"),
            ("-init_hw_device", "vaapi=va,driver=x/y"),
            ("-init_hw_device", "vaapi=va:/dev/dri/renderD128,kernel_driver=i915, driver = ../x"),
            ("-vaapi_device", "/dev/dri/renderD128,driver=../x"),
            ("-qsv_device", "/dev/dri/renderD128,driver=../x"),
            # ffmpeg unescapes and unquotes option names and values
            ("-init_hw_device", "vaapi=va:,dri\\ver=../x"),
            ("-init_hw_device", "vaapi=va:,'driver'=../x"),
            ("-init_hw_device", "vaapi=va:,driver="),
            # ffmpeg finds the key whatever its case
            ("-init_hw_device", "vaapi=va:/dev/dri/renderD128,DRIVER=../x"),
            ("-init_hw_device", "vaapi=va:/dev/dri/renderD128,Driver=../x"),
            # ... and the option under more than one spelling
            ("-init_hw_device:0", "vaapi=va:/dev/dri/renderD128,driver=../x"),
            ("-vaapi_device:x", "/dev/dri/renderD128,driver=../x"),
        ):
            reason = worker.unsafe_hw_driver(["ffmpeg", option, device, "-i", "a"])
            self.assertIsNotNone(reason, (option, device))

    def test_device_read_from_a_file(self):
        # What ffmpeg would read from the file cannot be checked: the file can change
        for option in ("-/init_hw_device", "-/vaapi_device", "-/qsv_device", "-/init_hw_device:0"):
            reason = worker.unsafe_hw_driver(["ffmpeg", option, "/tmp/device.txt", "-i", "a"])
            self.assertIn("file", reason, option)
        # Other options may come from a file
        self.assertIsNone(worker.unsafe_hw_driver(["ffmpeg", "-/filter_complex", "graph.txt"]))

    def test_plain_driver_names_in_any_spelling(self):
        for option, device in (
            ("-init_hw_device:0", "vaapi=va:,driver=iHD"),
            ("-init_hw_device", "vaapi=va:,DRIVER=iHD"),
            ("-vaapi_device", "/dev/dri/renderD128"),
        ):
            self.assertIsNone(worker.unsafe_hw_driver(["ffmpeg", option, device]), (option, device))

    def test_only_looks_at_device_options(self):
        tokens = ["ffmpeg", "-i", "/media/a,driver=../x.mkv", "-metadata", "title=x,driver=../y"]
        self.assertIsNone(worker.unsafe_hw_driver(tokens))
        self.assertIsNone(worker.unsafe_hw_driver(["ffmpeg", "-init_hw_device"]))


class ParseRequestTest(unittest.TestCase):
    def request(self, **fields):
        return worker.ffmpeg_pb2.CommandRequest(**fields)

    def test_prefers_exact_arguments(self):
        request = self.request(command="ffmpeg -i 'a b.mkv'", args=["ffmpeg", "-i", "a b.mkv", ""])
        self.assertEqual(worker.parse_request(request), ["ffmpeg", "-i", "a b.mkv", ""])

    def test_raw_arguments_keep_bytes_that_are_not_utf8(self):
        raw = [b"ffmpeg", b"-i", b"/media/Am\xe9lie.mkv"]
        request = self.request(args=["ffmpeg", "-i", "/media/Am\ufffdlie.mkv"], raw_args=raw)
        tokens = worker.parse_request(request)
        self.assertEqual([os.fsencode(token) for token in tokens], raw)
        # ... and the log line for them can be written
        self.assertIn("lie.mkv", worker.loggable(tokens))

    def test_nul_bytes_are_malformed(self):
        with self.assertRaises(ValueError):
            worker.parse_request(self.request(args=["ffmpeg", "-i", "a\x00b"]))
        with self.assertRaises(ValueError):
            worker.parse_request(self.request(raw_args=[b"ffmpeg", b"a\x00b"]))

    def test_legacy_command_string(self):
        self.assertEqual(
            worker.parse_request(self.request(command="ffprobe -v error -show_format")),
            ["ffprobe", "-v", "error", "-show_format"],
        )
        with self.assertRaises(ValueError):
            worker.parse_request(self.request(command="ffmpeg -i 'a.mkv"))
        self.assertEqual(worker.parse_request(self.request()), [])


class RejoinSplitInputPathsTest(unittest.TestCase):
    """Legacy clients sent "ffmpeg -i /media/My Movie.mkv ..." unquoted."""

    existing = {"/media/My Movie.mkv", "in.mkv", "/media/a b c.mkv"}

    def rejoin(self, command, existing=None):
        def is_file(candidate):
            return candidate.removeprefix("file:") in (existing or self.existing)

        return worker.rejoin_split_input_paths(command.split(), is_file)

    def test_rejoins_a_split_path(self):
        self.assertEqual(
            self.rejoin("ffmpeg -i /media/My Movie.mkv -c copy out.mp4"),
            ["ffmpeg", "-i", "/media/My Movie.mkv", "-c", "copy", "out.mp4"],
        )
        self.assertEqual(
            self.rejoin("ffmpeg -i file:/media/a b c.mkv -f null -"),
            ["ffmpeg", "-i", "file:/media/a b c.mkv", "-f", "null", "-"],
        )

    def test_keeps_an_output_that_follows_the_input(self):
        self.assertEqual(self.rejoin("ffmpeg -i in.mkv out.mp4"), ["ffmpeg", "-i", "in.mkv", "out.mp4"])
        self.assertEqual(
            self.rejoin("ffmpeg -i /media/My Movie.mkv out.mp4"),
            ["ffmpeg", "-i", "/media/My Movie.mkv", "out.mp4"],
        )
        self.assertEqual(
            self.rejoin("ffmpeg -i http://host/stream out.ts"),
            ["ffmpeg", "-i", "http://host/stream", "out.ts"],
        )

    def test_takes_the_longest_run_that_is_a_file(self):
        # "/media/a" and "/media/a b.mkv" both exist: the path was the longer one
        both = {"/media/a", "/media/a b.mkv"}
        self.assertEqual(
            self.rejoin("ffmpeg -i /media/a b.mkv out.mp4", both),
            ["ffmpeg", "-i", "/media/a b.mkv", "out.mp4"],
        )
        self.assertEqual(self.rejoin("ffmpeg -i /media/a out.mp4", both), ["ffmpeg", "-i", "/media/a", "out.mp4"])

    def test_a_directory_is_not_the_input(self):
        # "/media/Alien" next to "/media/Alien 3": the first word of a path in
        # the second folder names an existing directory
        with tempfile.TemporaryDirectory() as media:
            os.mkdir(os.path.join(media, "Alien"))
            os.mkdir(os.path.join(media, "Alien 3"))
            movie = os.path.join(media, "Alien 3", "Alien 3.mkv")
            open(movie, "w").close()
            command = ["ffmpeg", "-i", *movie.split(" "), "-c", "copy", "out.mp4"]
            self.assertEqual(
                worker.rejoin_split_input_paths(command),
                ["ffmpeg", "-i", movie, "-c", "copy", "out.mp4"],
            )
            # ... also with the output right behind it
            command = ["ffmpeg", "-i", *movie.split(" "), "out.mp4"]
            self.assertEqual(worker.rejoin_split_input_paths(command), ["ffmpeg", "-i", movie, "out.mp4"])

    def test_unknown_files_are_joined_up_to_the_next_flag(self):
        self.assertEqual(
            self.rejoin("ffmpeg -i /gone/Some Movie.mkv -c copy o.ts"),
            ["ffmpeg", "-i", "/gone/Some Movie.mkv", "-c", "copy", "o.ts"],
        )
        self.assertEqual(self.rejoin("ffprobe -i a.mkv"), ["ffprobe", "-i", "a.mkv"])
        self.assertEqual(self.rejoin("ffmpeg -i"), ["ffmpeg", "-i"])
        self.assertEqual(self.rejoin("ffmpeg -i -version"), ["ffmpeg", "-i", "-version"])

    def test_checks_the_file_system_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "in.mkv")
            open(path, "w").close()
            self.assertEqual(
                worker.rejoin_split_input_paths(["ffmpeg", "-i", path, "out.mp4"]),
                ["ffmpeg", "-i", path, "out.mp4"],
            )


class LoggableTest(unittest.TestCase):
    def test_masks_credentials_in_urls(self):
        line = worker.loggable(["ffmpeg", "-i", "https://user:hunter2@host/live?x=1", "o.ts"])
        self.assertNotIn("hunter2", line)
        self.assertIn("https://***@host/live", line)
        # Not everything with an @ is a credential
        self.assertIn("/media/a@b.mkv", worker.loggable(["ffmpeg", "-i", "file:/media/a@b.mkv"]))
        self.assertIn("smb://nas/share/x@2x.mkv", worker.loggable(["-i", "smb://nas/share/x@2x.mkv"]))

    def test_an_argument_cannot_forge_a_log_line(self):
        line = worker.loggable(["ffmpeg", "-i", "a\n2026-01-01 INFO grpc-ffmpeg: forged\x1b[2J"])
        self.assertNotIn("\n", line)
        self.assertNotIn("\x1b", line)
        self.assertIn("\\x0a", line)

    def test_a_command_that_is_refused_is_logged_the_same_way(self):
        request = worker.ffmpeg_pb2.CommandRequest
        url = "rtsp://admin:hunter2@cam/1"
        for malformed in (
            request(command=f"ffmpeg -i {url} 'a\x00b'", args=["ffmpeg", "-i", url, "a\x00b"]),
            request(raw_args=[b"ffmpeg", b"-i", url.encode(), b"a\x00b"]),
            request(command=f"ffmpeg -i {url} 'unbalanced\nnext line"),
        ):
            line = worker.loggable_request(malformed)
            self.assertNotIn("hunter2", line)
            self.assertNotIn("\n", line)
            self.assertNotIn("\x00", line)
            self.assertIn("rtsp://***@cam/1", line)

    def test_cuts_very_long_commands(self):
        line = worker.loggable(["ffmpeg", "-i", "a" * 200_000])
        self.assertLess(len(line), worker.MAX_LOGGED_COMMAND + 100)
        self.assertIn("characters)", line)


class SettingsTest(unittest.TestCase):
    def test_log_level(self):
        self.assertEqual(worker.log_level("debug"), (logging.DEBUG, None))
        self.assertEqual(worker.log_level(" Warning "), (logging.WARNING, None))
        self.assertEqual(worker.log_level("10"), (10, None))
        # Unset or empty (e.g. an empty value from a compose file): the default
        self.assertEqual(worker.log_level(None), (logging.INFO, None))
        self.assertEqual(worker.log_level(""), (logging.INFO, None))
        level, warning = worker.log_level("verbose")
        self.assertEqual(level, logging.INFO)
        self.assertIn("verbose", warning)

    def test_yes_no_settings(self):
        errors = []
        with mock.patch.object(worker, "config_errors", errors):
            for value in ("true", "TRUE", " true ", "1", "yes", "on"):
                with mock.patch.dict(os.environ, {"X_FLAG": value}):
                    self.assertIs(worker.env_bool("X_FLAG"), True, value)
            for value in ("false", "0", "no", "off", "False"):
                with mock.patch.dict(os.environ, {"X_FLAG": value}):
                    self.assertIs(worker.env_bool("X_FLAG", True), False, value)
            with mock.patch.dict(os.environ, {"X_FLAG": ""}):
                self.assertIs(worker.env_bool("X_FLAG", True), True)
            self.assertEqual(errors, [])
            # Not a guess, and not silently "no" either
            with mock.patch.dict(os.environ, {"X_FLAG": "maybe"}):
                worker.env_bool("X_FLAG")
            self.assertEqual(len(errors), 1)
            self.assertIn("X_FLAG", errors[0])

    def test_refuses_to_start_without_a_token(self):
        with mock.patch.object(worker, "config_errors", []), \
                mock.patch.object(worker, "VALID_TOKEN", ""):
            with mock.patch.object(worker, "ALLOW_UNAUTHENTICATED", False):
                self.assertIn("VALID_TOKEN", " ".join(worker.startup_errors()))
            with mock.patch.object(worker, "ALLOW_UNAUTHENTICATED", True):
                self.assertEqual(worker.startup_errors(), [])

    def test_refuses_settings_it_cannot_use(self):
        with mock.patch.object(worker, "config_errors", []):
            with mock.patch.object(worker, "VALID_TOKEN", "secret"):
                self.assertEqual(worker.startup_errors(), [])
            # No client could send these in a header
            for token in ("sécret", "a\tb"):
                with mock.patch.object(worker, "VALID_TOKEN", token):
                    self.assertEqual(len(worker.startup_errors()), 1, token)
        with mock.patch.object(worker, "config_errors", ["USE_SSL='maybe' is not ..."]), \
                mock.patch.object(worker, "VALID_TOKEN", "secret"):
            self.assertEqual(len(worker.startup_errors()), 1)

    def test_commands_do_not_get_the_token(self):
        with mock.patch.dict(os.environ, {"VALID_TOKEN": "secret", "LIBVA_DRIVER_NAME": "iHD"}):
            env = worker.child_environment()
            self.assertNotIn("VALID_TOKEN", env)
            self.assertEqual(env["LIBVA_DRIVER_NAME"], "iHD")
            self.assertEqual(worker.child_environment("1")["CUDA_VISIBLE_DEVICES"], "1")


class IdentityTest(unittest.TestCase):
    @unittest.skipIf(os.geteuid() == 0, "root may open every device")
    def test_names_the_gpu_devices_the_worker_may_not_open(self):
        with tempfile.TemporaryDirectory() as dri:
            for name, mode in (("renderD128", 0o000), ("renderD129", 0o600), ("card0", 0o000)):
                path = os.path.join(dri, name)
                open(path, "w").close()
                os.chmod(path, mode)
            self.assertEqual(worker.unusable_render_nodes(dri), [os.path.join(dri, "renderD128")])

    def test_no_gpu_devices(self):
        with tempfile.TemporaryDirectory() as empty:
            self.assertEqual(worker.unusable_render_nodes(empty), [])
        self.assertEqual(worker.unusable_render_nodes("/no/such/directory"), [])


class ListenHostTest(unittest.TestCase):
    def test_ipv4_only_hosts(self):
        with mock.patch.object(worker.socket, "has_ipv6", False):
            self.assertEqual(worker.listen_host(), "0.0.0.0")
        with mock.patch.object(worker.socket, "socket", side_effect=OSError(97, "Address family not supported")):
            self.assertEqual(worker.listen_host(), "0.0.0.0")

    def test_ipv6_hosts(self):
        probe = mock.MagicMock()
        with mock.patch.object(worker.socket, "has_ipv6", True), \
                mock.patch.object(worker.socket, "socket", return_value=probe):
            self.assertEqual(worker.listen_host(), "[::]")


if __name__ == "__main__":
    unittest.main()
