from __future__ import annotations

import argparse
import os
import queue
import random
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import BinaryIO, Callable, Optional

from kp2p_ws_client import (
    AudioFrame,
    Endpoint,
    Kp2pClient,
    Kp2pError,
    Kp2pStreamOpenError,
    PROC_FRAME_TYPE_IFRAME,
    VideoFrame,
    connect_via_uid,
    is_placeholder_video_frame,
)

# Seconds to wait for a subprocess to exit after SIGTERM before escalating to SIGKILL.
_PROCESS_STOP_TIMEOUT_SECS = 5
# Seconds to wait for mediamtx to bind its RTSP port before giving up.
_MEDIAMTX_STARTUP_TIMEOUT_SECS = 5.0
# Fallback FPS to use when the source stream does not report a valid FPS.
_DEFAULT_INPUT_FPS = 15.0
_MIN_VALID_FPS = 1
_MAX_VALID_FPS = 60
_DEFAULT_AUDIO_SAMPLE_RATE = 8000
_DEFAULT_AUDIO_CHANNELS = 1
_AUDIO_QUEUE_MAXSIZE = 64
_AVAILABILITY_REPORT_INTERVAL = timedelta(days=1)

# NALU types that carry codec initialisation parameters (must precede every IDR).
_HEVC_PS_NALU_TYPES = frozenset((32, 33, 34))  # VPS, SPS, PPS
_H264_PS_NALU_TYPES = frozenset((7, 8))         # SPS, PPS


def _local_now() -> datetime:
    return datetime.now().astimezone()


def _format_timestamp(value: datetime) -> str:
    return value.astimezone().isoformat(timespec="seconds")


def log_event(message: str) -> None:
    print(f"{_format_timestamp(_local_now())} {message}", flush=True)


def _start_stream_logger(
    stream: BinaryIO | None,
    format_message: Callable[[str], str],
) -> Optional[threading.Thread]:
    if stream is None:
        return None

    def drain() -> None:
        try:
            while True:
                raw_line = stream.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if line:
                    log_event(format_message(line))
        finally:
            stream.close()

    thread = threading.Thread(target=drain, name="subprocess-log-drain", daemon=True)
    thread.start()
    return thread


def _extract_parameter_sets(payload: bytes, is_hevc: bool) -> bytes:
    """Return all parameter-set NAL units found in an Annex B bitstream.

    For HEVC the function collects VPS (type 32), SPS (type 33) and PPS (type 34).
    For H.264 it collects SPS (type 7) and PPS (type 8).
    Start codes are preserved in the returned bytes.
    Returns b"" when no matching NAL units are found.
    """
    ps_types = _HEVC_PS_NALU_TYPES if is_hevc else _H264_PS_NALU_TYPES
    n = len(payload)
    # Collect (start_code_position, start_code_length) for every Annex B start code.
    sc_list: list[tuple[int, int]] = []
    i = 0
    while i < n:
        # Fast path: start codes always begin with 0x00.
        if payload[i] != 0:
            i += 1
            continue
        if i + 4 <= n and payload[i : i + 4] == b"\x00\x00\x00\x01":
            sc_list.append((i, 4))
            i += 4
        elif i + 3 <= n and payload[i : i + 3] == b"\x00\x00\x01":
            sc_list.append((i, 3))
            i += 3
        else:
            i += 1
    result = bytearray()
    for k, (sc_pos, sc_len) in enumerate(sc_list):
        nalu_hdr = sc_pos + sc_len
        if nalu_hdr >= n:
            continue
        nalu_byte = payload[nalu_hdr]
        nalu_type = (nalu_byte >> 1) & 0x3F if is_hevc else nalu_byte & 0x1F
        if nalu_type not in ps_types:
            continue
        nalu_end = sc_list[k + 1][0] if k + 1 < len(sc_list) else n
        result.extend(payload[sc_pos:nalu_end])
    return bytes(result)


@dataclass
class BridgeConfig:
    endpoint: Endpoint
    username: str
    password: str
    channel: int
    stream_id: int
    timeout: float


class DailyAvailabilityTracker:
    def __init__(
        self,
        stream_num: int,
        now_func: Callable[[], datetime] | None = None,
        log_func: Callable[[str], None] = log_event,
    ) -> None:
        self.stream_num = stream_num
        self._now_func = now_func or _local_now
        self._log_func = log_func
        self._period_started_at = self._now_func()
        self._period_available_seconds = 0.0
        self._available_started_at: Optional[datetime] = None

    def observe(self) -> None:
        self._roll_periods(self._now_func())

    def mark_available(self) -> None:
        now = self._now_func()
        self._roll_periods(now)
        if self._available_started_at is None:
            self._available_started_at = now

    def mark_unavailable(self) -> None:
        now = self._now_func()
        self._roll_periods(now)
        self._close_available_window(now)

    def _close_available_window(self, ended_at: datetime) -> None:
        if self._available_started_at is None:
            return
        self._period_available_seconds += max(0.0, (ended_at - self._available_started_at).total_seconds())
        self._available_started_at = None

    def _roll_periods(self, now: datetime) -> None:
        while now - self._period_started_at >= _AVAILABILITY_REPORT_INTERVAL:
            period_ended_at = self._period_started_at + _AVAILABILITY_REPORT_INTERVAL
            available_seconds = self._period_available_seconds
            if self._available_started_at is not None:
                available_seconds += max(0.0, (period_ended_at - self._available_started_at).total_seconds())
            total_seconds = max(1.0, (period_ended_at - self._period_started_at).total_seconds())
            availability_pct = (available_seconds / total_seconds) * 100.0
            self._log_func(
                f"stream={self.stream_num} availability_daily={availability_pct:.2f}% "
                f"available_seconds={available_seconds:.0f} total_seconds={total_seconds:.0f} "
                f"period_start={_format_timestamp(self._period_started_at)} "
                f"period_end={_format_timestamp(period_ended_at)}"
            )
            self._period_started_at = period_ended_at
            self._period_available_seconds = 0.0
            if self._available_started_at is not None:
                self._available_started_at = period_ended_at


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Restream a Jooan/Juanvision kp2p camera as local RTSP. "
            "Run one bridge process per camera."
        )
    )
    parser.add_argument("--host", default="192.168.1.10", help="Direct device host for local ws://host:port mode.")
    parser.add_argument("--port", type=int, default=10000, help="Direct device websocket port.")
    parser.add_argument("--uid", default="", help="Optional cloud UID. When set, use the vendor TURN path.")
    parser.add_argument("--username", default="admin")
    parser.add_argument("--password", required=True)
    parser.add_argument("--channel", type=int, required=True, help="Zero-based channel index. Channel 2 means cam 3.")
    parser.add_argument("--stream-id", type=int, default=0, help="0=main stream, 1=substream.")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--ffmpeg-bin", default="ffmpeg", help="ffmpeg executable path.")
    parser.add_argument("--mediamtx-bin", default="mediamtx", help="mediamtx executable path.")
    parser.add_argument("--mediamtx-host", default="127.0.0.1", help="Host of the RTSP relay to publish to.")
    parser.add_argument("--shared-mediamtx", action="store_true", help="Publish to a shared mediamtx server instead of managing one locally.")
    parser.add_argument("--ffmpeg-loglevel", default="warning")
    parser.add_argument(
        "--enable-audio",
        action="store_true",
        help="Also restream camera audio (G.711 A-law) alongside video.",
    )
    parser.add_argument(
        "--audio-codec",
        default="copy",
        choices=["copy", "aac"],
        help="Audio output codec when --enable-audio is enabled (default: copy).",
    )
    parser.add_argument("--rtsp-listen-host", default="0.0.0.0", help="Host ffmpeg should bind the RTSP server to.")
    parser.add_argument("--rtsp-port", type=int, default=8554)
    parser.add_argument("--rtsp-path", default="cam3", help="RTSP path name, for example cam3.")
    parser.add_argument(
        "--client-host",
        "--frigate-host",
        dest="client_host",
        default="127.0.0.1",
        help="Hostname or IP clients should use to reach this bridge. Only affects printed output.",
    )
    parser.add_argument(
        "--camera-name",
        default="cam3",
        help="Camera name to use when printing an example client snippet.",
    )
    parser.add_argument(
        "--reconnect-delay",
        type=float,
        default=3.0,
        help="Seconds to wait before reconnecting after a source error.",
    )
    parser.add_argument(
        "--unavailable-stream-reconnect-delay",
        type=float,
        default=60.0,
        help="Seconds to wait before retrying channels that report stream unavailable.",
    )
    parser.add_argument(
        "--print-example-config",
        "--print-frigate-config",
        dest="print_example_config",
        action="store_true",
        help="Print a minimal example config snippet for this RTSP URL.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the resolved RTSP URL and ffmpeg command, then exit without connecting.",
    )
    return parser


def make_direct_endpoint(host: str, port: int) -> Endpoint:
    ws_key = random.randint(1, 10000)
    return Endpoint(host, port, ws_key, ws_key, 0, "")


def resolve_bridge_config(args: argparse.Namespace) -> BridgeConfig:
    endpoint = connect_via_uid(args.uid, args.timeout) if args.uid else make_direct_endpoint(args.host, args.port)
    return BridgeConfig(
        endpoint=endpoint,
        username=args.username,
        password=args.password,
        channel=args.channel,
        stream_id=args.stream_id,
        timeout=args.timeout,
    )


def rtsp_listen_url(args: argparse.Namespace) -> str:
    return f"rtsp://{args.rtsp_listen_host}:{args.rtsp_port}/{args.rtsp_path.lstrip('/')}"


def client_rtsp_url(args: argparse.Namespace) -> str:
    return f"rtsp://{args.client_host}:{args.rtsp_port}/{args.rtsp_path.lstrip('/')}"


def print_example_config(args: argparse.Namespace) -> None:
    url = client_rtsp_url(args)
    print("example_rtsp_url:")
    print(f"  {url}")
    print("example_frigate_yaml:")
    print(f"  cameras:")
    print(f"    {args.camera_name}:")
    print(f"      ffmpeg:")
    print(f"        inputs:")
    print(f"          - path: {url}")
    print("            roles:")
    print("              - detect")
    print("              - record")


def resolve_input_fps(frame_fps: int) -> float:
    if _MIN_VALID_FPS <= frame_fps <= _MAX_VALID_FPS:
        return float(frame_fps)
    return _DEFAULT_INPUT_FPS


def build_stream_profile(frame: VideoFrame) -> tuple[str, int, int]:
    return (frame.codec.upper(), frame.width, frame.height)


def build_packet_timestamp_bsf(frame_fps: int) -> str:
    input_fps = resolve_input_fps(frame_fps)
    return (
        f"setts=time_base=1/90000:"
        f"pts=N/({input_fps:g}*TB_OUT):"
        f"dts=N/({input_fps:g}*TB_OUT):"
        f"duration=1/({input_fps:g}*TB_OUT)"
    )


def build_ffmpeg_command(
    args: argparse.Namespace,
    codec: str,
    frame_fps: int,
    *,
    audio_fd: Optional[int] = None,
    audio_sample_rate: int = _DEFAULT_AUDIO_SAMPLE_RATE,
    audio_channels: int = _DEFAULT_AUDIO_CHANNELS,
) -> list[str]:
    fmt = "hevc" if codec.upper() == "H265" else "h264"
    input_fps = resolve_input_fps(frame_fps)
    # Push to the local mediamtx relay on loopback.  mediamtx then serves
    # RTSP pull connections to clients on the same port.
    push_url = f"rtsp://{args.mediamtx_host}:{args.rtsp_port}/{args.rtsp_path.lstrip('/')}"
    command = [
        args.ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        args.ffmpeg_loglevel,
        "-fflags",
        "+genpts+nobuffer",
        "-flags",
        "low_delay",
        "-err_detect",
        "ignore_err",
        "-r",
        f"{input_fps:g}",
        "-f",
        fmt,
        "-i",
        "pipe:0",
    ]
    if audio_fd is not None:
        audio_codec = getattr(args, "audio_codec", "copy") or "copy"
        audio_output_args = ["-c:a", "aac", "-b:a", "32k"] if audio_codec == "aac" else ["-c:a", "copy"]
        command.extend(
            [
                "-thread_queue_size",
                "256",
                "-f",
                "alaw",
                "-ar",
                str(audio_sample_rate),
                "-ac",
                str(audio_channels),
                "-i",
                f"pipe:{audio_fd}",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "copy",
                "-bsf:v",
                build_packet_timestamp_bsf(frame_fps),
                *audio_output_args,
            ]
        )
    else:
        command.extend(
            [
                "-an",
                "-c:v",
                "copy",
                "-bsf:v",
                build_packet_timestamp_bsf(frame_fps),
            ]
        )
    command.extend(
        [
            "-f",
            "rtsp",
            "-rtsp_transport",
            "tcp",
            push_url,
        ]
    )
    return command


class FfmpegRtspPublisher:
    def __init__(self, args: argparse.Namespace, availability: DailyAvailabilityTracker) -> None:
        self.args = args
        self.availability = availability
        self.codec: Optional[str] = None
        self.input_fps: Optional[float] = None
        self.process: Optional[subprocess.Popen[bytes]] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self._audio_queue: Optional[queue.Queue[Optional[bytes]]] = None
        self._audio_writer_thread: Optional[threading.Thread] = None
        self._audio_sample_rate: int = _DEFAULT_AUDIO_SAMPLE_RATE
        self._audio_channels: int = _DEFAULT_AUDIO_CHANNELS
        self.needs_keyframe: bool = True
        # Cached parameter-set NAL units (VPS/SPS/PPS for HEVC, SPS/PPS for H.264).
        # Kept across ffmpeg restarts so that IDR frames arriving without inline
        # parameter sets can still be decoded after a publisher reset.
        self._parameter_sets: bytes = b""
        self._parameter_sets_codec: Optional[str] = None
        # Counts how many ffmpeg sessions have been started for this publisher.
        # Used to distinguish the initial session from restarts (retransmissions).
        self._session_count: int = 0
        # Becomes True after the first payload write in the current ffmpeg session.
        self._has_written: bool = False
        self._waiting_for_parameter_sets_logged: bool = False

    @property
    def stream_num(self) -> int:
        """1-based camera/stream number derived from the zero-based channel index."""
        return self.args.channel + 1

    @property
    def audio_enabled(self) -> bool:
        return bool(getattr(self.args, "enable_audio", False))

    def needs_restart(self, codec: str, frame_fps: int) -> bool:
        codec = codec.upper()
        input_fps = resolve_input_fps(frame_fps)
        return (
            self.process is None
            or self.process.poll() is not None
            or self.codec != codec
            or self.input_fps != input_fps
        )

    def _reset_parameter_sets(self) -> None:
        self._parameter_sets = b""
        self._parameter_sets_codec = None

    def _update_parameter_sets(self, codec: str, payload: bytes) -> bytes:
        codec = codec.upper()
        if self._parameter_sets_codec not in (None, codec):
            self._reset_parameter_sets()
        ps = _extract_parameter_sets(payload, codec == "H265")
        if ps:
            self._parameter_sets = ps
            self._parameter_sets_codec = codec
        return ps

    def can_publish_keyframe(self, frame: VideoFrame) -> bool:
        if frame.frame_type != PROC_FRAME_TYPE_IFRAME:
            return False
        codec = frame.codec.upper()
        if self._update_parameter_sets(codec, frame.payload):
            self._waiting_for_parameter_sets_logged = False
            return True
        if self._parameter_sets and self._parameter_sets_codec == codec:
            self._waiting_for_parameter_sets_logged = False
            return True
        if not self._waiting_for_parameter_sets_logged:
            log_event(
                f"stream={self.stream_num} source_keyframe_waiting codec={codec} "
                "reason=missing_parameter_sets"
            )
            self._waiting_for_parameter_sets_logged = True
        return False

    def _start_audio_writer(self, audio_write_fd: int) -> None:
        audio_queue: queue.Queue[Optional[bytes]] = queue.Queue(maxsize=_AUDIO_QUEUE_MAXSIZE)
        self._audio_queue = audio_queue

        def writer() -> None:
            try:
                while True:
                    chunk = audio_queue.get()
                    if chunk is None:
                        break
                    view = memoryview(chunk)
                    while view:
                        written = os.write(audio_write_fd, view)
                        if written <= 0:
                            return
                        view = view[written:]
            except OSError:
                pass
            finally:
                try:
                    os.close(audio_write_fd)
                except OSError:
                    pass

        thread = threading.Thread(target=writer, name="ffmpeg-audio-writer", daemon=True)
        thread.start()
        self._audio_writer_thread = thread

    def _stop_audio_writer(self) -> None:
        audio_queue = self._audio_queue
        thread = self._audio_writer_thread
        self._audio_queue = None
        self._audio_writer_thread = None
        if audio_queue is not None:
            while True:
                try:
                    audio_queue.put_nowait(None)
                    break
                except queue.Full:
                    try:
                        audio_queue.get_nowait()
                    except queue.Empty:
                        break
        if thread is not None:
            thread.join(timeout=1.0)

    def ensure_started(self, codec: str, frame_fps: int) -> None:
        codec = codec.upper()
        input_fps = resolve_input_fps(frame_fps)
        if not self.needs_restart(codec, frame_fps):
            return
        self.stop()
        audio_read_fd: Optional[int] = None
        audio_write_fd: Optional[int] = None
        pass_fds: tuple[int, ...] = ()
        if self.audio_enabled:
            audio_read_fd, audio_write_fd = os.pipe()
            pass_fds = (audio_read_fd,)
        command = build_ffmpeg_command(
            self.args,
            codec,
            frame_fps,
            audio_fd=audio_read_fd,
            audio_sample_rate=self._audio_sample_rate,
            audio_channels=self._audio_channels,
        )
        try:
            self.process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                bufsize=0,
                pass_fds=pass_fds,
            )
        except Exception:
            if audio_read_fd is not None:
                os.close(audio_read_fd)
            if audio_write_fd is not None:
                os.close(audio_write_fd)
            raise
        if audio_read_fd is not None:
            os.close(audio_read_fd)
        if audio_write_fd is not None:
            self._start_audio_writer(audio_write_fd)
        self._stderr_thread = _start_stream_logger(
            self.process.stderr,
            lambda line: f"stream={self.stream_num} ffmpeg_stderr={line}",
        )
        self.codec = codec
        self.input_fps = input_fps
        self.needs_keyframe = True
        self._session_count += 1
        self._has_written = False
        self._waiting_for_parameter_sets_logged = False
        audio_info = (
            f" audio=on audio_codec={getattr(self.args, 'audio_codec', 'copy')}"
            if self.audio_enabled
            else ""
        )
        log_event(
            f"stream={self.stream_num} ffmpeg_started codec={codec} input_fps={input_fps:g}{audio_info} "
            f"rtsp_url={rtsp_listen_url(self.args)}"
        )

    def write_audio_frame(self, frame: AudioFrame) -> None:
        if not self.audio_enabled or not frame.payload:
            return
        if self.process is None:
            if 8000 <= frame.sample_rate <= 48000:
                self._audio_sample_rate = frame.sample_rate
            if 1 <= frame.channels <= 2:
                self._audio_channels = frame.channels
            return
        if self.needs_keyframe or self.process.poll() is not None:
            return
        audio_queue = self._audio_queue
        if audio_queue is None:
            return
        try:
            audio_queue.put_nowait(frame.payload)
        except queue.Full:
            try:
                audio_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                audio_queue.put_nowait(frame.payload)
            except queue.Full:
                pass

    def write(self, payload: bytes) -> None:
        if self.process is None or self.process.stdin is None:
            raise Kp2pError(f"stream={self.stream_num} ffmpeg publisher is not started")
        if self.process.poll() is not None:
            raise Kp2pError(f"stream={self.stream_num} ffmpeg exited with code {self.process.returncode}")
        try:
            self.process.stdin.write(payload)
            self.process.stdin.flush()
        except BrokenPipeError as exc:
            raise Kp2pError(f"stream={self.stream_num} ffmpeg stdin broken pipe: {exc}") from exc
        if not self._has_written:
            self._has_written = True
            if self._session_count == 1:
                log_event(
                    f"stream={self.stream_num} jooan_to_rtsp=first_data_ok "
                    f"rtsp_url={rtsp_listen_url(self.args)}"
                )
            else:
                log_event(
                    f"stream={self.stream_num} jooan_to_rtsp=retransmission_ok "
                    f"session={self._session_count} rtsp_url={rtsp_listen_url(self.args)}"
                )
            self.availability.mark_available()

    def write_video_frame(self, frame: VideoFrame) -> None:
        """Write a video frame to ffmpeg, injecting parameter sets when necessary.

        Many cameras only embed VPS/SPS/PPS (HEVC) or SPS/PPS (H.264) in the
        very first IDR frame of a stream.  If ffmpeg is restarted mid-stream the
        next IDR frame arriving from the camera will lack those parameter sets and
        ffmpeg cannot initialise its decoder, causing the
        "PPS id out of range" / "Skipping invalid undecodable NALU" errors.

        This method caches the parameter sets whenever they are seen and
        transparently prepends them to any IDR frame that arrives without them.
        """
        payload = frame.payload
        if frame.frame_type == PROC_FRAME_TYPE_IFRAME:
            ps = self._update_parameter_sets(frame.codec, payload)
            if not ps and self._parameter_sets and self._parameter_sets_codec == frame.codec.upper():
                # IDR arrived without parameter sets; prepend the cached copy.
                payload = self._parameter_sets + payload
        self.write(payload)

    def stop(self) -> None:
        self._stop_audio_writer()
        self.needs_keyframe = True
        if self.process is None:
            return
        self.availability.mark_unavailable()
        if self.process.stdin is not None:
            try:
                self.process.stdin.close()
            except OSError:
                pass
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=_PROCESS_STOP_TIMEOUT_SECS)
            except subprocess.TimeoutExpired:
                self.process.kill()
                try:
                    self.process.wait(timeout=_PROCESS_STOP_TIMEOUT_SECS)
                except subprocess.TimeoutExpired:
                    pass  # SIGKILL was sent; the OS will reap the process.
        self.process = None
        self._stderr_thread = None
        self.codec = None
        self.input_fps = None
        self._waiting_for_parameter_sets_logged = False


def _terminate_process(process: subprocess.Popen) -> None:  # type: ignore[type-arg]
    """Terminate a process gracefully, killing it if it does not stop in time."""
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=_PROCESS_STOP_TIMEOUT_SECS)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=_PROCESS_STOP_TIMEOUT_SECS)
        except subprocess.TimeoutExpired:
            pass  # SIGKILL was sent; the OS will reap the process.


def generate_mediamtx_config(args: argparse.Namespace) -> str:
    """Return a minimal mediamtx YAML configuration for this camera's RTSP port.

    All non-RTSP protocols (RTMP, HLS, WebRTC, SRT) are explicitly disabled so
    that multiple per-camera mediamtx instances can run side-by-side without
    fighting over shared default ports (1935, 8888, 8889, 8890, …).  A single
    port-binding failure on any of those protocols causes mediamtx to exit,
    which would prevent cameras 2–N from ever publishing their streams.
    """
    rtsp_path = args.rtsp_path.lstrip("/")
    return (
        "logLevel: warn\n"
        "logDestinations: [stdout]\n"
        "api: no\n"
        "metrics: no\n"
        "pprof: no\n"
        "readTimeout: 30s\n"
        "writeTimeout: 30s\n"
        # RTSP is the only protocol we need; everything else must be disabled
        # to avoid port conflicts when several instances start concurrently.
        "rtsp: yes\n"
        f"rtspAddress: :{args.rtsp_port}\n"
        "protocols: [tcp]\n"
        "rtmp: no\n"
        "hls: no\n"
        "webrtc: no\n"
        "srt: no\n"
        "paths:\n"
        f"  {rtsp_path}:\n"
        "    source: publisher\n"
    )


def start_mediamtx_process(args: argparse.Namespace) -> subprocess.Popen[bytes]:
    """Write a per-camera mediamtx config and start the process.

    mediamtx acts as the RTSP relay: ffmpeg pushes the encoded stream to it via
    RTSP ANNOUNCE/RECORD, and RTSP clients (Frigate, go2rtc, VLC, …) pull from
    it via the standard DESCRIBE/SETUP/PLAY flow.  This replaces ffmpeg's own
    ``-rtsp_flags listen`` server mode, which fails with "Connection refused" on
    Alpine Linux builds.
    """
    config_path = Path(f"/tmp/mediamtx_{args.rtsp_port}.yml")
    config_path.write_text(generate_mediamtx_config(args))
    process: subprocess.Popen[bytes] = subprocess.Popen(
        [args.mediamtx_bin, str(config_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    _start_stream_logger(
        process.stdout,
        lambda line: f"stream={args.channel + 1} mediamtx_log={line}",
    )
    # Poll until mediamtx binds to the RTSP port (or fail fast if it exits).
    deadline = time.monotonic() + _MEDIAMTX_STARTUP_TIMEOUT_SECS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise Kp2pError(f"mediamtx exited unexpectedly with code {process.returncode}")
        try:
            with socket.create_connection(("127.0.0.1", args.rtsp_port), timeout=0.1):
                break  # Port is accepting connections.
        except OSError:
            time.sleep(0.05)
    else:
        _terminate_process(process)
        raise Kp2pError(
            f"mediamtx did not bind to port {args.rtsp_port} within "
            f"{_MEDIAMTX_STARTUP_TIMEOUT_SECS:.0f}s"
        )
    return process


def check_runtime_requirements(args: argparse.Namespace) -> None:
    if shutil.which(args.ffmpeg_bin) is None and not Path(args.ffmpeg_bin).exists():
        raise Kp2pError(f"ffmpeg executable not found: {args.ffmpeg_bin}")
    if not args.shared_mediamtx and (shutil.which(args.mediamtx_bin) is None and not Path(args.mediamtx_bin).exists()):
        raise Kp2pError(f"mediamtx executable not found: {args.mediamtx_bin}")


def reconnect_delay_for_error(base_delay: float, unavailable_delay: float, exc: Exception) -> float:
    if isinstance(exc, Kp2pStreamOpenError) and not exc.retryable:
        return max(base_delay, unavailable_delay)
    return base_delay


def run_source_session(
    config: BridgeConfig,
    publisher: FfmpegRtspPublisher,
    availability: DailyAvailabilityTracker,
) -> None:
    stream_num = publisher.stream_num
    expected_profile: tuple[str, int, int] | None = None
    locked_fps: int | None = None
    last_dropped_profile: tuple[str, int, int] | None = None
    placeholder_logged = False
    client = Kp2pClient(config.endpoint, timeout=config.timeout)
    try:
        client.connect()
        log_event(f"stream={stream_num} source_transport_open=ok")
        client.login(config.username, config.password)
        log_event(f"stream={stream_num} source_login=ok")
        cam_desc = client.open_stream(config.channel, config.stream_id)
        log_event(f"stream={stream_num} source_stream_open=ok channel={config.channel} stream={config.stream_id} cam_desc={cam_desc!r}")
        while True:
            availability.observe()
            frame = client.recv_media()
            if isinstance(frame, AudioFrame):
                if frame.channel == config.channel and getattr(publisher, "audio_enabled", False):
                    publisher.write_audio_frame(frame)
                continue
            if not isinstance(frame, VideoFrame):
                continue
            if frame.channel != config.channel:
                continue
            if is_placeholder_video_frame(frame):
                if not placeholder_logged:
                    log_event(
                        f"stream={stream_num} source_frame_dropped reason=nvr_placeholder "
                        f"codec={frame.codec} width={frame.width} height={frame.height} fps={frame.fps}"
                    )
                    placeholder_logged = True
                continue
            placeholder_logged = False
            frame_profile = build_stream_profile(frame)
            if expected_profile is not None and frame_profile != expected_profile:
                if last_dropped_profile != frame_profile:
                    expected_codec, expected_width, expected_height = expected_profile
                    got_codec, got_width, got_height = frame_profile
                    log_event(
                        f"stream={stream_num} source_frame_dropped reason=profile_mismatch "
                        f"expected_codec={expected_codec} expected_width={expected_width} expected_height={expected_height} "
                        f"got_codec={got_codec} got_width={got_width} got_height={got_height}"
                    )
                    last_dropped_profile = frame_profile
                continue
            last_dropped_profile = None
            target_fps = locked_fps if locked_fps is not None else frame.fps
            needs_restart_fn = getattr(publisher, "needs_restart", None)
            needs_keyframe = publisher.needs_keyframe or (
                needs_restart_fn is not None and needs_restart_fn(frame.codec, target_fps)
            )
            if needs_keyframe:
                if not publisher.can_publish_keyframe(frame):
                    continue
                if expected_profile is None:
                    expected_profile = frame_profile
                    locked_fps = frame.fps
                    target_fps = frame.fps
                publisher.ensure_started(frame.codec, target_fps)
                publisher.needs_keyframe = False
                log_event(
                    f"stream={stream_num} source_keyframe=ok codec={frame.codec} width={frame.width} "
                    f"height={frame.height} fps={frame.fps}"
                )
            else:
                publisher.ensure_started(frame.codec, target_fps)
            publisher.write_video_frame(frame)
    finally:
        try:
            client.close_stream(config.channel, config.stream_id)
        except Exception:
            pass
        client.close()


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    stream_num = args.channel + 1
    log_event(f"stream={stream_num} rtsp_listen_url={rtsp_listen_url(args)}")
    log_event(f"stream={stream_num} client_rtsp_url={client_rtsp_url(args)}")
    if args.print_example_config:
        print_example_config(args)

    if args.dry_run:
        if shutil.which(args.ffmpeg_bin) is None and not Path(args.ffmpeg_bin).exists():
            log_event(f"stream={stream_num} ffmpeg_status=missing path={args.ffmpeg_bin}")
        else:
            log_event(f"stream={stream_num} ffmpeg_status=found path={args.ffmpeg_bin}")
        if args.shared_mediamtx:
            log_event(f"stream={stream_num} mediamtx_status=shared host={args.mediamtx_host}")
        elif shutil.which(args.mediamtx_bin) is None and not Path(args.mediamtx_bin).exists():
            log_event(f"stream={stream_num} mediamtx_status=missing path={args.mediamtx_bin}")
        else:
            log_event(f"stream={stream_num} mediamtx_status=found path={args.mediamtx_bin}")
        log_event(
            f"stream={stream_num} ffmpeg_command="
            + subprocess.list2cmdline(
                build_ffmpeg_command(
                    args,
                    "H265",
                    int(_DEFAULT_INPUT_FPS),
                    audio_fd=3 if args.enable_audio else None,
                )
            )
        )
        return 0

    try:
        check_runtime_requirements(args)
    except Exception as exc:
        log_event(f"stream={stream_num} error={exc}")
        return 1

    mediamtx_process: Optional[subprocess.Popen[bytes]] = None
    availability = DailyAvailabilityTracker(stream_num)
    publisher = FfmpegRtspPublisher(args, availability)
    try:
        while True:
            try:
                availability.observe()
                # Start or restart mediamtx if the relay process is not running.
                if args.shared_mediamtx:
                    pass
                elif mediamtx_process is None:
                    mediamtx_process = start_mediamtx_process(args)
                    log_event(f"stream={stream_num} mediamtx_started rtsp_url={rtsp_listen_url(args)}")
                elif mediamtx_process.poll() is not None:
                    log_event(f"stream={stream_num} mediamtx_exited code={mediamtx_process.returncode}, restarting")
                    publisher.stop()
                    mediamtx_process = start_mediamtx_process(args)
                    log_event(f"stream={stream_num} mediamtx_restarted rtsp_url={rtsp_listen_url(args)}")
                config = resolve_bridge_config(args)
                if args.uid:
                    log_event(
                        f"stream={stream_num} source_mode=uid turn_host={config.endpoint.host} "
                        f"turn_port={config.endpoint.port} sid={config.endpoint.sid}"
                    )
                else:
                    log_event(
                        f"stream={stream_num} source_mode=direct host={config.endpoint.host} "
                        f"port={config.endpoint.port} sid={config.endpoint.sid}"
                    )
                run_source_session(config, publisher, availability)
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                publisher.stop()
                availability.mark_unavailable()
                delay = reconnect_delay_for_error(
                    args.reconnect_delay,
                    args.unavailable_stream_reconnect_delay,
                    exc,
                )
                log_event(f"stream={stream_num} source_error={exc}")
                log_event(f"stream={stream_num} source_retry_in={delay:g}s")
                time.sleep(delay)
    except KeyboardInterrupt:
        availability.mark_unavailable()
        log_event(f"stream={stream_num} bridge_stopped=keyboard_interrupt")
        return 0
    finally:
        publisher.stop()
        if mediamtx_process is not None:
            _terminate_process(mediamtx_process)


if __name__ == "__main__":
    raise SystemExit(main())
