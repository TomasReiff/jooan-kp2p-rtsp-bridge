from __future__ import annotations

import io
import struct
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "jooan_kp2p_rtsp_bridge" / "app"
sys.path.insert(0, str(APP_DIR))

from kp2p_ws_client import (  # noqa: E402
    AudioFrame,
    Endpoint,
    IOT_LINK_CMD_DATA,
    IOT_LINK_CMD_PING,
    IOT_LINK_CMD_PONG,
    Kp2pClient,
    Kp2pStreamOpenError,
    P2P_FRAME_TYPE_LIVE,
    PROC_FRAME_MAGIC,
    PROC_FRAME_TYPE_IFRAME,
    PROC_FRAME_TYPE_PFRAME,
    VideoFrame,
    build_iot_header,
    convert_length_prefixed_to_annexb,
    detect_codec_from_annexb,
    find_annexb_start,
    is_placeholder_video_frame,
    iter_annexb_nal_units,
    normalize_video_payload,
    parse_api_header,
    parse_iot_header,
    parse_video_frame,
    slice_declared_frame_payload,
)
from rtsp_bridge import (  # noqa: E402
    _DEFAULT_INPUT_FPS,
    _start_stream_logger,
    BridgeConfig,
    DailyAvailabilityTracker,
    FfmpegRtspPublisher,
    build_stream_profile,
    build_packet_timestamp_bsf,
    build_ffmpeg_command,
    build_parser,
    generate_mediamtx_config,
    reconnect_delay_for_error,
    resolve_input_fps,
    run_source_session,
)


class StreamFailureTests(unittest.TestCase):
    def build_video_payload(
        self,
        codec: bytes,
        stream_payload: bytes,
        *,
        extra_prefix: bytes = b"",
        declared_length: int | None = None,
    ) -> bytes:
        frame_head = bytearray(24)
        frame_head[0:4] = struct.pack("<I", PROC_FRAME_MAGIC)
        header_overhead = 24 + 8 + 24 + len(extra_prefix)
        actual_declared_length = declared_length if declared_length is not None else header_overhead + len(stream_payload)
        frame_head[4:8] = struct.pack("<I", actual_declared_length)
        frame_head[8:12] = struct.pack("<I", P2P_FRAME_TYPE_LIVE)
        frame_head[16:24] = struct.pack("<Q", 1234)

        frame_meta = struct.pack("<I", PROC_FRAME_TYPE_IFRAME) + struct.pack("<I", 0)

        params = bytearray(24)
        params[0 : len(codec)] = codec
        params[8:12] = struct.pack("<I", 15)
        params[12:16] = struct.pack("<I", 2304)
        params[16:20] = struct.pack("<I", 1296)
        return bytes(frame_head) + frame_meta + bytes(params) + extra_prefix + stream_payload

    def test_parse_api_header_uses_signed_result(self) -> None:
        payload = (
            struct.pack("<I", 0x4B503250)
            + struct.pack("<I", 1)
            + struct.pack("<I", 7)
            + struct.pack("<I", 31)
            + struct.pack("<i", -40)
            + struct.pack("<I", 0)
        )

        header = parse_api_header(payload)

        self.assertEqual(header.result, -40)

    def test_channel_unavailable_errors_back_off_longer(self) -> None:
        exc = Kp2pStreamOpenError(channel=1, stream_id=0, result=-40)

        self.assertFalse(exc.retryable)
        self.assertEqual(reconnect_delay_for_error(3.0, 60.0, exc), 60.0)

    def test_channel_unavailable_errors_use_configured_delay(self) -> None:
        exc = Kp2pStreamOpenError(channel=1, stream_id=0, result=-40)

        self.assertEqual(reconnect_delay_for_error(3.0, 90.0, exc), 90.0)

    def test_ffmpeg_command_generates_timestamps(self) -> None:
        args = build_parser().parse_args(["--password", "secret", "--channel", "0"])

        command = build_ffmpeg_command(args, "H264", 15)

        self.assertIn("+genpts+nobuffer", command)
        self.assertNotIn("-use_wallclock_as_timestamps", command)
        self.assertIn("-r", command)
        self.assertIn("15", command)
        self.assertIn("-an", command)
        self.assertIn("-bsf:v", command)
        self.assertIn("setts=time_base=1/90000:pts=N/(15*TB_OUT):dts=N/(15*TB_OUT):duration=1/(15*TB_OUT)", command)

    def test_ffmpeg_command_with_audio_copy_and_aac(self) -> None:
        copy_args = build_parser().parse_args(["--password", "secret", "--channel", "0", "--enable-audio"])
        copy_cmd = build_ffmpeg_command(copy_args, "H265", 15, audio_fd=7, audio_sample_rate=8000, audio_channels=1)

        self.assertNotIn("-an", copy_cmd)
        self.assertIn("pipe:7", copy_cmd)
        self.assertIn("alaw", copy_cmd)
        self.assertIn("8000", copy_cmd)
        self.assertIn("-c:a", copy_cmd)
        self.assertEqual(copy_cmd[copy_cmd.index("-c:a") + 1], "copy")

        aac_args = build_parser().parse_args(
            ["--password", "secret", "--channel", "0", "--enable-audio", "--audio-codec", "aac"]
        )
        aac_cmd = build_ffmpeg_command(aac_args, "H265", 15, audio_fd=9)
        self.assertEqual(aac_cmd[aac_cmd.index("-c:a") + 1], "aac")
        self.assertIn("32k", aac_cmd)

    def test_packet_timestamp_bsf_uses_default_fps_when_source_is_missing(self) -> None:
        self.assertEqual(
            build_packet_timestamp_bsf(0),
            "setts=time_base=1/90000:pts=N/(15*TB_OUT):dts=N/(15*TB_OUT):duration=1/(15*TB_OUT)",
        )

    def test_mediamtx_config_allows_longer_stream_gaps(self) -> None:
        args = build_parser().parse_args(["--password", "secret", "--channel", "0"])

        config = generate_mediamtx_config(args)

        self.assertIn("readTimeout: 30s", config)
        self.assertIn("writeTimeout: 30s", config)

    def test_source_timeout_default_is_longer(self) -> None:
        args = build_parser().parse_args(["--password", "secret", "--channel", "0"])

        self.assertEqual(args.timeout, 30.0)

    def test_missing_source_fps_uses_default(self) -> None:
        self.assertEqual(resolve_input_fps(0), _DEFAULT_INPUT_FPS)

    def test_out_of_range_source_fps_uses_default(self) -> None:
        self.assertEqual(resolve_input_fps(-5), _DEFAULT_INPUT_FPS)
        self.assertEqual(resolve_input_fps(8000), _DEFAULT_INPUT_FPS)
        self.assertEqual(resolve_input_fps(15), 15.0)
        self.assertEqual(resolve_input_fps(60), 60.0)

    def test_is_placeholder_video_frame_identifies_nvr_x264_frame(self) -> None:
        placeholder = VideoFrame(
            codec="H264",
            frame_type=PROC_FRAME_TYPE_IFRAME,
            channel=5,
            width=704,
            height=480,
            fps=8000,
            timestamp_ms=0,
            payload=b"\x00\x00\x00\x01\x67\x42\x00\x00\x00\x01\x06x264 - core 144 r2525",
        )
        real_h264 = VideoFrame(
            codec="H264",
            frame_type=PROC_FRAME_TYPE_IFRAME,
            channel=5,
            width=704,
            height=480,
            fps=15,
            timestamp_ms=1234,
            payload=b"\x00\x00\x00\x01\x67\x64\x00\x1f\x00\x00\x00\x01\x65\x88",
        )
        real_h265 = VideoFrame(
            codec="H265",
            frame_type=PROC_FRAME_TYPE_IFRAME,
            channel=5,
            width=640,
            height=360,
            fps=15,
            timestamp_ms=1234,
            payload=b"\x00\x00\x00\x01\x40\x01\x0c\x01",
        )

        self.assertTrue(is_placeholder_video_frame(placeholder))
        self.assertFalse(is_placeholder_video_frame(real_h264))
        self.assertFalse(is_placeholder_video_frame(real_h265))

    def test_build_stream_profile_normalizes_codec_case(self) -> None:
        frame = VideoFrame("h265", PROC_FRAME_TYPE_IFRAME, 0, 640, 360, 5, 1234, b"")

        self.assertEqual(build_stream_profile(frame), ("H265", 640, 360))

    def test_hevc_keyframe_without_parameter_sets_waits_for_publishable_frame(self) -> None:
        args = build_parser().parse_args(["--password", "secret", "--channel", "0"])
        publisher = FfmpegRtspPublisher(args, DailyAvailabilityTracker(1))
        frame = VideoFrame(
            codec="H265",
            frame_type=PROC_FRAME_TYPE_IFRAME,
            channel=0,
            width=640,
            height=360,
            fps=5,
            timestamp_ms=1234,
            payload=b"\x00\x00\x00\x01\x26\x01\x02\x03",
        )

        self.assertFalse(publisher.can_publish_keyframe(frame))

    def test_hevc_cached_parameter_sets_survive_restart(self) -> None:
        args = build_parser().parse_args(["--password", "secret", "--channel", "0"])
        publisher = FfmpegRtspPublisher(args, DailyAvailabilityTracker(1))
        seeded = VideoFrame(
            codec="H265",
            frame_type=PROC_FRAME_TYPE_IFRAME,
            channel=0,
            width=640,
            height=360,
            fps=5,
            timestamp_ms=1234,
            payload=b"\x00\x00\x00\x01\x40\x01\x0c\x01\xff\x00\x00\x00\x01\x42\x01\x01\x00\x00\x00\x01\x44\x01\xc0\x00\x00\x00\x01\x26\x01\x02\x03",
        )
        missing_ps = VideoFrame(
            codec="H265",
            frame_type=PROC_FRAME_TYPE_IFRAME,
            channel=0,
            width=640,
            height=360,
            fps=5,
            timestamp_ms=2234,
            payload=b"\x00\x00\x00\x01\x26\x01\x02\x03",
        )

        self.assertTrue(publisher.can_publish_keyframe(seeded))
        publisher.stop()

        self.assertTrue(publisher.needs_keyframe)
        self.assertTrue(publisher.can_publish_keyframe(missing_ps))

    def test_publisher_stop_always_requires_keyframe(self) -> None:
        args = build_parser().parse_args(["--password", "secret", "--channel", "0"])
        publisher = FfmpegRtspPublisher(args, DailyAvailabilityTracker(1))
        publisher.needs_keyframe = False

        publisher.stop()

        self.assertTrue(publisher.needs_keyframe)

    def test_recv_iot_packet_replies_to_ping_with_pong(self) -> None:
        ping_payload = b"device-ping-payload".ljust(96, b"\x00")
        data_payload = b"hello"
        incoming = iter(
            [
                (0x2, build_iot_header(IOT_LINK_CMD_PING, 42, 777, ping_payload)),
                (0x2, build_iot_header(IOT_LINK_CMD_DATA, 0, 777, data_payload)),
            ]
        )
        sent_packets: list[bytes] = []

        class FakeWebSocket:
            def recv(self) -> tuple[int, bytes]:
                return next(incoming)

            def send_binary(self, payload: bytes) -> None:
                sent_packets.append(payload)

        client = Kp2pClient(Endpoint("127.0.0.1", 10000, 777, 777), timeout=5.0)
        client.ws = FakeWebSocket()  # type: ignore[assignment]
        client.link_open = True
        client.last_ping = 1e18  # suppress client-initiated ping for this assertion

        # recv_media() answers PING with PONG and returns None so callers stay responsive.
        self.assertIsNone(client.recv_media())
        self.assertEqual(len(sent_packets), 2)  # transport header + PONG IOT packet
        pong_cmd, pong_ticket, pong_sid, _, pong_inner = parse_iot_header(sent_packets[1])
        self.assertEqual(pong_cmd, IOT_LINK_CMD_PONG)
        self.assertEqual(pong_ticket, 42)
        self.assertEqual(pong_sid, 777)
        self.assertEqual(pong_inner, ping_payload)

        # Subsequent DATA packet is still returned cleanly via _recv_inner_payload().
        self.assertEqual(client._recv_inner_payload(), data_payload)

    def test_run_source_session_drops_nvr_placeholder_and_locks_real_stream(self) -> None:
        placeholder_payload = b"\x00\x00\x00\x01\x67\x42\x00\x00\x00\x01\x06x264 - core 144 r2525"
        frames = [
            VideoFrame("H264", PROC_FRAME_TYPE_IFRAME, 0, 704, 480, 8000, 0, placeholder_payload),
            VideoFrame("H264", PROC_FRAME_TYPE_IFRAME, 0, 704, 480, 0, 0, placeholder_payload),
            VideoFrame("H265", PROC_FRAME_TYPE_IFRAME, 0, 640, 360, 15, 2000, b"\x00\x00\x00\x01\x40\x01\x0c\x01"),
            VideoFrame("H264", PROC_FRAME_TYPE_IFRAME, 0, 704, 480, 15, 2000, placeholder_payload),
            VideoFrame("H265", PROC_FRAME_TYPE_PFRAME, 0, 640, 360, 15, 2100, b"\x00\x00\x00\x01\x02\x01"),
        ]

        class FakeClient:
            def __init__(self, endpoint: Endpoint, timeout: float = 10.0) -> None:
                self._frames = iter(frames)

            def connect(self) -> None:
                pass

            def login(self, username: str, password: str) -> None:
                pass

            def open_stream(self, channel: int, stream_id: int) -> str:
                return ""

            def recv_media(self) -> VideoFrame:
                try:
                    return next(self._frames)
                except StopIteration as exc:
                    raise EOFError("done") from exc

            def close_stream(self, channel: int, stream_id: int) -> None:
                pass

            def close(self) -> None:
                pass

        class FakePublisher:
            def __init__(self) -> None:
                self.stream_num = 1
                self.needs_keyframe = True
                self.started_with: list[tuple[str, int]] = []
                self.frames_written: list[VideoFrame] = []

            def can_publish_keyframe(self, frame: VideoFrame) -> bool:
                return frame.frame_type == PROC_FRAME_TYPE_IFRAME

            def ensure_started(self, codec: str, frame_fps: int) -> None:
                self.started_with.append((codec, frame_fps))

            def write_video_frame(self, frame: VideoFrame) -> None:
                self.frames_written.append(frame)

        original_client = sys.modules["rtsp_bridge"].Kp2pClient
        sys.modules["rtsp_bridge"].Kp2pClient = FakeClient
        publisher = FakePublisher()
        config = BridgeConfig(Endpoint("127.0.0.1", 10000, 1, 1), "admin", "secret", 0, 1, 30.0)
        try:
            with self.assertRaises(EOFError):
                run_source_session(config, publisher, DailyAvailabilityTracker(1))
        finally:
            sys.modules["rtsp_bridge"].Kp2pClient = original_client

        self.assertEqual(publisher.started_with, [("H265", 15), ("H265", 15)])
        self.assertEqual([f.codec for f in publisher.frames_written], ["H265", "H265"])

    def test_run_source_session_waits_for_keyframe_when_publisher_needs_restart(self) -> None:
        frames = [
            VideoFrame("H265", PROC_FRAME_TYPE_PFRAME, 0, 640, 360, 15, 1000, b"\x00\x00\x00\x01\x02\x01"),
            VideoFrame("H265", PROC_FRAME_TYPE_IFRAME, 0, 640, 360, 15, 2000, b"\x00\x00\x00\x01\x40\x01\x0c\x01"),
            VideoFrame("H265", PROC_FRAME_TYPE_PFRAME, 0, 640, 360, 15, 2100, b"\x00\x00\x00\x01\x02\x01"),
        ]

        class FakeClient:
            def __init__(self, endpoint: Endpoint, timeout: float = 10.0) -> None:
                self._frames = iter(frames)

            def connect(self) -> None:
                pass

            def login(self, username: str, password: str) -> None:
                pass

            def open_stream(self, channel: int, stream_id: int) -> str:
                return ""

            def recv_media(self) -> VideoFrame:
                try:
                    return next(self._frames)
                except StopIteration as exc:
                    raise EOFError("done") from exc

            def close_stream(self, channel: int, stream_id: int) -> None:
                pass

            def close(self) -> None:
                pass

        class FakePublisher:
            def __init__(self) -> None:
                self.stream_num = 1
                self.needs_keyframe = False  # Simulate stale state after FFmpeg exited
                self.running = False
                self.frames_written: list[VideoFrame] = []

            def needs_restart(self, codec: str, frame_fps: int) -> bool:
                return not self.running

            def can_publish_keyframe(self, frame: VideoFrame) -> bool:
                return frame.frame_type == PROC_FRAME_TYPE_IFRAME

            def ensure_started(self, codec: str, frame_fps: int) -> None:
                self.running = True
                self.needs_keyframe = True

            def write_video_frame(self, frame: VideoFrame) -> None:
                self.frames_written.append(frame)

        original_client = sys.modules["rtsp_bridge"].Kp2pClient
        sys.modules["rtsp_bridge"].Kp2pClient = FakeClient
        publisher = FakePublisher()
        config = BridgeConfig(Endpoint("127.0.0.1", 10000, 1, 1), "admin", "secret", 0, 1, 30.0)
        try:
            with self.assertRaises(EOFError):
                run_source_session(config, publisher, DailyAvailabilityTracker(1))
        finally:
            sys.modules["rtsp_bridge"].Kp2pClient = original_client

        # The leading P-frame must be dropped; writing must start with the IDR frame.
        self.assertEqual([f.frame_type for f in publisher.frames_written], [PROC_FRAME_TYPE_IFRAME, PROC_FRAME_TYPE_PFRAME])

    def test_run_source_session_forwards_audio_only_when_enabled(self) -> None:
        frames = [
            AudioFrame("G711A1", 0, 0, 8000, 8, 1, 1000, b"\xd5" * 320),
            AudioFrame("G711A1", 0, 1, 8000, 8, 1, 1040, b"\x55" * 320),
        ]

        class FakeClient:
            def __init__(self, endpoint: Endpoint, timeout: float = 10.0) -> None:
                self._frames = iter(frames)

            def connect(self) -> None:
                pass

            def login(self, username: str, password: str) -> None:
                pass

            def open_stream(self, channel: int, stream_id: int) -> str:
                return ""

            def recv_media(self) -> AudioFrame:
                try:
                    return next(self._frames)
                except StopIteration as exc:
                    raise EOFError("done") from exc

            def close_stream(self, channel: int, stream_id: int) -> None:
                pass

            def close(self) -> None:
                pass

        class FakePublisher:
            def __init__(self, audio_enabled: bool) -> None:
                self.stream_num = 1
                self.audio_enabled = audio_enabled
                self.needs_keyframe = True
                self.audio_written: list[AudioFrame] = []

            def write_audio_frame(self, frame: AudioFrame) -> None:
                self.audio_written.append(frame)

        original_client = sys.modules["rtsp_bridge"].Kp2pClient
        sys.modules["rtsp_bridge"].Kp2pClient = FakeClient
        config = BridgeConfig(Endpoint("127.0.0.1", 10000, 1, 1), "admin", "secret", 0, 1, 30.0)
        try:
            pub_off = FakePublisher(audio_enabled=False)
            with self.assertRaises(EOFError):
                run_source_session(config, pub_off, DailyAvailabilityTracker(1))
            self.assertEqual(pub_off.audio_written, [])

            pub_on = FakePublisher(audio_enabled=True)
            with self.assertRaises(EOFError):
                run_source_session(config, pub_on, DailyAvailabilityTracker(1))
            self.assertEqual(len(pub_on.audio_written), 1)
            self.assertEqual(pub_on.audio_written[0].channel, 0)
        finally:
            sys.modules["rtsp_bridge"].Kp2pClient = original_client

    def test_run_source_session_drops_mismatched_profile_frames(self) -> None:
        frames = [
            VideoFrame("H264", PROC_FRAME_TYPE_IFRAME, 0, 704, 480, 5, 1000, b"\x00\x00\x00\x01\x67\x64\x00\x1f"),
            VideoFrame("H265", PROC_FRAME_TYPE_IFRAME, 0, 640, 360, 5, 2000, b"\x00\x00\x00\x01\x40\x01\x0c\x01"),
            VideoFrame("H264", PROC_FRAME_TYPE_PFRAME, 0, 704, 480, 0, 3000, b"\x00\x00\x00\x01\x41\x9a"),
        ]

        class FakeClient:
            def __init__(self, endpoint: Endpoint, timeout: float = 10.0) -> None:
                self.endpoint = endpoint
                self.timeout = timeout
                self._frames = iter(frames)

            def connect(self) -> None:
                pass

            def login(self, username: str, password: str) -> None:
                pass

            def open_stream(self, channel: int, stream_id: int) -> str:
                return ""

            def recv_media(self) -> VideoFrame:
                try:
                    return next(self._frames)
                except StopIteration as exc:
                    raise EOFError("done") from exc

            def close_stream(self, channel: int, stream_id: int) -> None:
                pass

            def close(self) -> None:
                pass

        class FakePublisher:
            def __init__(self) -> None:
                self.stream_num = 1
                self.needs_keyframe = True
                self.started_with: list[tuple[str, int]] = []
                self.frames_written: list[VideoFrame] = []

            def can_publish_keyframe(self, frame: VideoFrame) -> bool:
                return frame.frame_type == PROC_FRAME_TYPE_IFRAME

            def ensure_started(self, codec: str, frame_fps: int) -> None:
                self.started_with.append((codec, frame_fps))

            def write_video_frame(self, frame: VideoFrame) -> None:
                self.frames_written.append(frame)

        original_client = sys.modules["rtsp_bridge"].Kp2pClient
        sys.modules["rtsp_bridge"].Kp2pClient = FakeClient
        publisher = FakePublisher()
        config = BridgeConfig(Endpoint("127.0.0.1", 10000, 1, 1), "admin", "secret", 0, 1, 30.0)
        try:
            with self.assertRaises(EOFError):
                run_source_session(config, publisher, DailyAvailabilityTracker(1))
        finally:
            sys.modules["rtsp_bridge"].Kp2pClient = original_client

        self.assertEqual(publisher.started_with, [("H264", 5), ("H264", 5)])
        self.assertEqual([frame.codec for frame in publisher.frames_written], ["H264", "H264"])

    def test_daily_availability_reports_percentage_and_resets(self) -> None:
        start = datetime(2026, 4, 19, 0, 0, tzinfo=timezone.utc)
        timeline = iter(
            [
                start,
                start,
                start + timedelta(hours=12),
                start + timedelta(days=1),
                start + timedelta(days=1),
                start + timedelta(days=1, hours=12),
                start + timedelta(days=2),
            ]
        )
        messages: list[str] = []
        tracker = DailyAvailabilityTracker(3, now_func=lambda: next(timeline), log_func=messages.append)

        tracker.mark_available()
        tracker.mark_unavailable()
        tracker.observe()
        tracker.mark_available()
        tracker.mark_unavailable()
        tracker.observe()

        self.assertEqual(len(messages), 2)
        self.assertIn("stream=3 availability_daily=50.00%", messages[0])
        self.assertIn("available_seconds=43200 total_seconds=86400", messages[0])
        self.assertIn("period_start=", messages[0])
        self.assertIn("period_end=", messages[0])
        self.assertIn("stream=3 availability_daily=50.00%", messages[1])
        self.assertIn("available_seconds=43200 total_seconds=86400", messages[1])
        self.assertIn("period_start=", messages[1])
        self.assertIn("period_end=", messages[1])

    def test_daily_availability_carries_active_window_into_next_period(self) -> None:
        start = datetime(2026, 4, 19, 0, 0, tzinfo=timezone.utc)
        timeline = iter(
            [
                start,
                start,
                start + timedelta(days=1, hours=6),
                start + timedelta(days=1, hours=6),
                start + timedelta(days=2),
            ]
        )
        messages: list[str] = []
        tracker = DailyAvailabilityTracker(7, now_func=lambda: next(timeline), log_func=messages.append)

        tracker.mark_available()
        tracker.observe()
        tracker.mark_unavailable()
        tracker.observe()

        self.assertEqual(len(messages), 2)
        self.assertIn("stream=7 availability_daily=100.00%", messages[0])
        self.assertIn("stream=7 availability_daily=25.00%", messages[1])

    def test_subprocess_stream_logger_re_emits_lines(self) -> None:
        messages: list[str] = []
        original_log_event = sys.modules["rtsp_bridge"].log_event
        sys.modules["rtsp_bridge"].log_event = messages.append
        try:
            thread = _start_stream_logger(
                io.BytesIO(b"first line\n\nsecond line\r\n"),
                lambda line: f"ffmpeg_stderr={line}",
            )
            self.assertIsNotNone(thread)
            assert thread is not None
            thread.join(timeout=1)
        finally:
            sys.modules["rtsp_bridge"].log_event = original_log_event

        self.assertEqual(messages, ["ffmpeg_stderr=first line", "ffmpeg_stderr=second line"])

    def test_find_annexb_start_accepts_immediate_start_code(self) -> None:
        payload = b"\x00\x00\x00\x01\x26\x01"
        self.assertEqual(find_annexb_start(payload, 0), 0)

    def test_convert_length_prefixed_to_annexb(self) -> None:
        payload = b"\x00\x00\x00\x04\x26\x01\x02\x03\x00\x00\x00\x03\x44\x55\x66"
        expected = b"\x00\x00\x00\x01\x26\x01\x02\x03\x00\x00\x00\x01\x44\x55\x66"

        self.assertEqual(convert_length_prefixed_to_annexb(payload), expected)

    def test_iter_annexb_nal_units_returns_units(self) -> None:
        payload = b"\x00\x00\x00\x01\x67\x01\x02\x00\x00\x00\x01\x68\x03"

        self.assertEqual(iter_annexb_nal_units(payload), [b"\x67\x01\x02", b"\x68\x03"])

    def test_detect_codec_from_annexb_detects_h264(self) -> None:
        payload = b"\x00\x00\x00\x01\x67\x64\x00\x1f\x00\x00\x00\x01\x68\xee"

        self.assertEqual(detect_codec_from_annexb(payload), "H264")

    def test_detect_codec_from_annexb_detects_h265(self) -> None:
        payload = b"\x00\x00\x00\x01\x40\x01\x0c\x01\xff\x00\x00\x00\x01\x42\x01\x01"

        self.assertEqual(detect_codec_from_annexb(payload), "H265")

    def test_slice_declared_frame_payload_accepts_total_declared_length(self) -> None:
        payload = b"\x11" * 56 + b"\xaa\xbb\xcc\xdd" + b"\xee\xff"

        sliced = slice_declared_frame_payload(payload, 0, 56, 60)

        self.assertEqual(sliced, b"\xaa\xbb\xcc\xdd")

    def test_slice_declared_frame_payload_accepts_data_only_declared_length(self) -> None:
        payload = b"\x11" * 56 + b"\xaa\xbb\xcc\xdd" + b"\xee\xff"

        sliced = slice_declared_frame_payload(payload, 0, 56, 4)

        self.assertEqual(sliced, b"\xaa\xbb\xcc\xdd")

    def test_normalize_video_payload_accepts_length_prefixed_with_prefix_bytes(self) -> None:
        payload = b"\x99" * 8 + b"\x00\x00\x00\x04\x26\x01\x02\x03"

        normalized = normalize_video_payload(payload, 0)

        self.assertEqual(normalized, b"\x00\x00\x00\x01\x26\x01\x02\x03")

    def test_parse_video_frame_accepts_payload_without_extra_8_bytes(self) -> None:
        stream_payload = b"\x00\x00\x00\x01\x26\x01\x02\x03"
        frame = parse_video_frame(self.build_video_payload(b"H265", stream_payload), 0)

        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.payload, stream_payload)

    def test_parse_video_frame_accepts_payload_with_extra_8_bytes(self) -> None:
        stream_payload = b"\x00\x00\x00\x01\x26\x01\x02\x03"
        frame = parse_video_frame(self.build_video_payload(b"H265", stream_payload, extra_prefix=b"\x99" * 8), 0)

        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.payload, stream_payload)

    def test_parse_video_frame_preserves_tail_with_extra_8_bytes_and_data_only_length(self) -> None:
        stream_payload = b"\x00\x00\x00\x01\x26\x01\x02\x03\x04\x05\x06\x07\x08\x09\x0a\x0b"
        frame = parse_video_frame(
            self.build_video_payload(
                b"H265",
                stream_payload,
                extra_prefix=b"\x00" * 8,
                declared_length=len(stream_payload),
            ),
            0,
        )

        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.payload, stream_payload)

    def test_parse_video_frame_accepts_length_prefixed_payload(self) -> None:
        stream_payload = b"\x00\x00\x00\x04\x26\x01\x02\x03"
        frame = parse_video_frame(self.build_video_payload(b"H265", stream_payload), 0)

        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.payload, b"\x00\x00\x00\x01\x26\x01\x02\x03")

    def test_parse_video_frame_overrides_wrong_codec_metadata(self) -> None:
        stream_payload = b"\x00\x00\x00\x01\x67\x64\x00\x1f"
        frame = parse_video_frame(self.build_video_payload(b"H265", stream_payload), 0)

        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.codec, "H264")

    def test_parse_video_frame_uses_declared_length_to_drop_trailing_bytes(self) -> None:
        stream_payload = b"\x00\x00\x00\x01\x67\x64\x00\x1f"
        frame = parse_video_frame(
            self.build_video_payload(
                b"H264",
                stream_payload + b"\x99\x88\x77\x66",
                declared_length=56 + len(stream_payload),
            ),
            0,
        )

        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.payload, stream_payload)


if __name__ == "__main__":
    unittest.main()
