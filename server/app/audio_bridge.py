"""Duplex 16 kHz mono PCM audio bridge and WebRTC softphone manager (Phase 2B).

Backends
--------
* ``disabled``    — No audio hardware opened; call signaling, logs & DTMF
                    validation remain functional.
* ``loopback``    — Pure-Python self-test bridge. Buffers inbound browser mic
                    frames in a ~100 ms ring buffer and echoes them back to the
                    browser, mixing/injecting 140 ms ITU-T Q.23 dual-tone DTMF
                    PCM on ``inject_dtmf(digit)``.
* ``sounddevice`` — Host sound card / Bluetooth HFP / USB Audio dongle via
                    ``sounddevice`` (PortAudio). Imported lazily with
                    ``(ImportError, OSError)`` caught so headless Linux / WSL2
                    without ``libportaudio2`` still runs cleanly in
                    ``disabled`` or ``loopback`` mode.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import queue
import shutil
import subprocess
import sys
import threading
import time
from fractions import Fraction
from typing import Any, Optional

import numpy as np

log = logging.getLogger("asgw.audio")

SAMPLE_RATE = 16_000
CHANNELS = 1
FRAME_MS = 20
FRAME_SAMPLES = (SAMPLE_RATE * FRAME_MS) // 1000  # 320 samples @ 16 kHz
FRAME_BYTES = FRAME_SAMPLES * 2  # int16 mono = 640 bytes/frame
SILENCE_FRAME = b"\x00" * FRAME_BYTES

AUDIO_BACKENDS = ("disabled", "loopback", "sounddevice")

#: ITU-T Q.23 dual-tone frequencies (low_hz, high_hz).
DTMF_FREQS: dict[str, tuple[int, int]] = {
    "1": (697, 1209),
    "2": (697, 1336),
    "3": (697, 1477),
    "A": (697, 1633),
    "4": (770, 1209),
    "5": (770, 1336),
    "6": (770, 1477),
    "B": (770, 1633),
    "7": (852, 1209),
    "8": (852, 1336),
    "9": (852, 1477),
    "C": (852, 1633),
    "*": (941, 1209),
    "0": (941, 1336),
    "#": (941, 1477),
    "D": (941, 1633),
}

#: Ring buffer target depth for loopback self-test (~360 ms at 20 ms/frame, clear audible echo).
LOOPBACK_DELAY_FRAMES = 18
#: Bounded queue depth (~400 ms) so PortAudio callbacks never block asyncio.
AUDIO_QUEUE_MAXSIZE = 20


class AudioBridgeError(RuntimeError):
    """Raised when the configured audio backend or WebRTC stack cannot start."""


def _import_sounddevice():
    """Safely import ``sounddevice`` (catches missing PortAudio shared library)."""
    try:
        import sounddevice as sd  # type: ignore[import-not-found]

        return sd, None
    except (ImportError, OSError) as exc:
        return None, str(exc)


def _import_aiortc():
    """Safely import ``aiortc`` and ``av``."""
    try:
        import av  # type: ignore[import-not-found]
        from aiortc import (  # type: ignore[import-not-found]
            MediaStreamTrack,
            RTCPeerConnection,
            RTCSessionDescription,
        )

        return av, MediaStreamTrack, RTCPeerConnection, RTCSessionDescription, None
    except (ImportError, OSError) as exc:
        return None, None, None, None, str(exc)


def is_aiortc_available() -> bool:
    _, _, _, _, err = _import_aiortc()
    return err is None


def is_sounddevice_available() -> bool:
    sd, _ = _import_sounddevice()
    return sd is not None


def probe_pipewire_telephony() -> bool:
    """Best-effort Linux probe for ``org.pipewire.Telephony`` over D-Bus.

    Always returns ``False`` on non-Linux hosts or when D-Bus / PipeWire
    Telephony is unavailable; callers seamlessly fall back to in-band DTMF PCM.
    """
    if not sys.platform.startswith("linux"):
        return False
    busctl = shutil.which("busctl")
    if busctl:
        try:
            proc = subprocess.run(
                [busctl, "--user", "status", "org.pipewire.Telephony"],
                capture_output=True,
                text=True,
                timeout=0.3,
                check=False,
            )
            return proc.returncode == 0
        except Exception:
            return False
    gdbus = shutil.which("gdbus")
    if gdbus:
        try:
            proc = subprocess.run(
                [
                    gdbus,
                    "call",
                    "--session",
                    "--dest",
                    "org.freedesktop.DBus",
                    "--object-path",
                    "/org/freedesktop/DBus",
                    "--method",
                    "org.freedesktop.DBus.NameHasOwner",
                    "org.pipewire.Telephony",
                ],
                capture_output=True,
                text=True,
                timeout=0.3,
                check=False,
            )
            return proc.returncode == 0 and "true" in (proc.stdout or "").lower()
        except Exception:
            return False
    return False


def generate_dtmf_pcm(
    digit: str,
    *,
    duration_ms: int = 140,
    sample_rate: int = SAMPLE_RATE,
) -> bytes:
    """Synthesize clean ITU-T Q.23 dual-tone int16 mono PCM for ``[0-9*#A-D]``."""
    key = (digit or "").strip().upper()
    if len(key) != 1 or key not in DTMF_FREQS:
        raise ValueError(f"Unsupported DTMF digit: {digit!r}")
    if duration_ms <= 0:
        raise ValueError("duration_ms must be positive")
    f_low, f_high = DTMF_FREQS[key]
    total_samples = max(1, int(round(sample_rate * duration_ms / 1000.0)))
    t = np.arange(total_samples, dtype=np.float64) / float(sample_rate)
    tone = 0.5 * (np.sin(2.0 * np.pi * f_low * t) + np.sin(2.0 * np.pi * f_high * t))

    # Apply a smooth 5 ms raised-cosine ramp at both ends to prevent clicks.
    ramp = min(total_samples // 4, max(1, int(sample_rate * 0.005)))
    if ramp > 1:
        win = 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, ramp)))
        tone[:ramp] *= win
        tone[-ramp:] *= win[::-1]

    pcm = np.clip(np.round(tone * (0.35 * 32767.0)), -32768, 32767).astype("<i2")
    return pcm.tobytes()


def _chunk_pcm_frames(pcm_bytes: bytes) -> list[bytes]:
    """Slice arbitrary int16 PCM bytes into exact 20 ms (640-byte) frames."""
    if not pcm_bytes:
        return []
    frames: list[bytes] = []
    for offset in range(0, len(pcm_bytes), FRAME_BYTES):
        chunk = pcm_bytes[offset : offset + FRAME_BYTES]
        if len(chunk) < FRAME_BYTES:
            chunk = chunk + b"\x00" * (FRAME_BYTES - len(chunk))
        frames.append(chunk)
    return frames


def _resample_int16_mono(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Fast real-time mono int16 linear resampler for 20 ms PortAudio frames."""
    if src_rate == dst_rate or samples.size == 0:
        return samples.astype("<i2", copy=False)
    dst_len = max(1, int(round(samples.size * float(dst_rate) / float(src_rate))))
    src_x = np.linspace(0.0, float(samples.size - 1), num=samples.size, dtype=np.float64)
    dst_x = np.linspace(0.0, float(samples.size - 1), num=dst_len, dtype=np.float64)
    out = np.interp(dst_x, src_x, samples.astype(np.float64))
    return np.clip(np.round(out), -32768, 32767).astype("<i2")


def _select_sd_format(sd: Any, device: Any, *, kind: str) -> tuple[int, int]:
    """Choose ``(samplerate, channels)`` accepted by the PortAudio device.

    Prefers native 16 kHz mono; falls back to the device's default sample rate
    (e.g. 48 kHz on Windows WASAPI) and 1→2 channels when required.
    """
    info = sd.query_devices(device, kind=kind)
    default_sr = int(round(float(info.get("default_samplerate") or SAMPLE_RATE)))
    max_ch = int(info.get("max_input_channels" if kind == "input" else "max_output_channels") or 1)
    checker = sd.check_input_settings if kind == "input" else sd.check_output_settings
    candidates = [
        (SAMPLE_RATE, 1),
        (default_sr, 1),
        (48_000, 1),
        (44_100, 1),
    ]
    if max_ch >= 2:
        candidates.extend([(SAMPLE_RATE, 2), (default_sr, 2), (48_000, 2), (44_100, 2)])
    seen: set[tuple[int, int]] = set()
    for sr, ch in candidates:
        if sr <= 0 or ch > max_ch or (sr, ch) in seen:
            continue
        seen.add((sr, ch))
        try:
            checker(device=device, samplerate=sr, channels=ch, dtype="int16")
            return sr, ch
        except Exception:
            continue
    return default_sr or SAMPLE_RATE, min(1, max_ch) or 1


def list_devices() -> dict[str, Any]:
    """Enumerate host PortAudio capture/playback devices safely."""
    pw_tel = probe_pipewire_telephony()
    sd, err = _import_sounddevice()
    if sd is None:
        return {
            "available": False,
            "error": err or "sounddevice unavailable",
            "inputs": [],
            "outputs": [],
            "pipewire_telephony_available": pw_tel,
        }
    try:
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
        default_in, default_out = sd.default.device
    except Exception as exc:
        return {
            "available": False,
            "error": f"{type(exc).__name__}: {exc}",
            "inputs": [],
            "outputs": [],
            "pipewire_telephony_available": pw_tel,
        }

    inputs: list[dict[str, Any]] = []
    outputs: list[dict[str, Any]] = []
    for idx, dev in enumerate(devices):
        api_idx = dev.get("hostapi")
        api_name = (
            hostapis[api_idx].get("name")
            if isinstance(api_idx, int) and 0 <= api_idx < len(hostapis)
            else None
        )
        # Skip raw Windows WDM-KS kernel endpoints (noisy duplicates, often exclusive-locked).
        if api_name and "WDM-KS" in str(api_name):
            continue
        dev_name = str(dev.get("name") or f"Device {idx}")
        spec_id = f"{api_name}::{dev_name}" if api_name else dev_name
        base = {
            "index": idx,
            "id": spec_id,
            "name": dev_name,
            "hostapi": api_name,
            "default_samplerate": dev.get("default_samplerate"),
        }
        if int(dev.get("max_input_channels") or 0) > 0:
            inputs.append({
                **base,
                "channels": int(dev["max_input_channels"]),
                "is_default": idx == default_in,
            })
        if int(dev.get("max_output_channels") or 0) > 0:
            outputs.append({
                **base,
                "channels": int(dev["max_output_channels"]),
                "is_default": idx == default_out,
            })

    return {
        "available": True,
        "error": None,
        "inputs": inputs,
        "outputs": outputs,
        "pipewire_telephony_available": pw_tel,
    }


def _resolve_sd_device(sd: Any, spec: Optional[str], *, kind: str) -> Any:
    """Resolve a user-selected device name, ``hostapi::name``, or index for ``sounddevice``."""
    if spec is None or not str(spec).strip():
        return None
    text = str(spec).strip()
    if text.isdigit():
        return int(text)
    devices = sd.query_devices()
    hostapis = sd.query_hostapis()
    cap_key = "max_input_channels" if kind == "input" else "max_output_channels"

    want_api: Optional[str] = None
    want_name = text
    if "::" in text:
        want_api, want_name = text.split("::", 1)
        want_api = want_api.strip().lower()
        want_name = want_name.strip()

    def _api_of(dev: dict[str, Any]) -> str:
        api_idx = dev.get("hostapi")
        if isinstance(api_idx, int) and 0 <= api_idx < len(hostapis):
            return str(hostapis[api_idx].get("name") or "")
        return ""

    # 1. Exact hostapi + exact name match
    if want_api:
        for idx, dev in enumerate(devices):
            if (
                int(dev.get(cap_key) or 0) > 0
                and _api_of(dev).lower() == want_api
                and str(dev.get("name") or "") == want_name
            ):
                return idx
        # Exact hostapi + substring match
        low_name = want_name.lower()
        for idx, dev in enumerate(devices):
            if (
                int(dev.get(cap_key) or 0) > 0
                and _api_of(dev).lower() == want_api
                and low_name in str(dev.get("name") or "").lower()
            ):
                return idx

    # 2. Exact name match (preferring DirectSound/WASAPI over truncated MME/WDM-KS)
    for idx, dev in enumerate(devices):
        if int(dev.get(cap_key) or 0) > 0 and str(dev.get("name") or "") == want_name:
            return idx
    # 3. Case-insensitive substring match
    lowered = want_name.lower()
    for idx, dev in enumerate(devices):
        if int(dev.get(cap_key) or 0) > 0 and lowered in str(dev.get("name") or "").lower():
            return idx
    raise AudioBridgeError(f"未找到{('输入' if kind == 'input' else '输出')}音频设备: {text}")


def _queue_put_drop_oldest(q: queue.Queue[bytes], item: bytes) -> None:
    """Non-blocking bounded queue push: drop oldest frame if full."""
    while True:
        try:
            q.put_nowait(item)
            return
        except queue.Full:
            try:
                q.get_nowait()
            except queue.Empty:
                return


class AudioBridge:
    """16 kHz mono int16 duplex audio bridge supporting 3 pluggable backends."""

    def __init__(
        self,
        backend: str = "disabled",
        input_device: Optional[str] = None,
        output_device: Optional[str] = None,
    ) -> None:
        self.backend = backend if backend in AUDIO_BACKENDS else "disabled"
        self.input_device = input_device or None
        self.output_device = output_device or None
        self.active = False
        self.last_error: Optional[str] = None
        self.pipewire_telephony_available = probe_pipewire_telephony()

        self._lock = threading.Lock()
        self._downlink_q: queue.Queue[bytes] = queue.Queue(maxsize=AUDIO_QUEUE_MAXSIZE)
        self._uplink_q: queue.Queue[bytes] = queue.Queue(maxsize=AUDIO_QUEUE_MAXSIZE)
        self._dtmf_downlink_q: queue.Queue[bytes] = queue.Queue(maxsize=64)
        self._dtmf_uplink_q: queue.Queue[bytes] = queue.Queue(maxsize=64)
        self._loopback_ring: collections.deque[bytes] = collections.deque(
            [SILENCE_FRAME] * LOOPBACK_DELAY_FRAMES, maxlen=AUDIO_QUEUE_MAXSIZE + LOOPBACK_DELAY_FRAMES
        )
        self._in_stream: Any = None
        self._out_stream: Any = None

    def configure(
        self,
        *,
        backend: Optional[str] = None,
        input_device: Optional[str] = None,
        output_device: Optional[str] = None,
        clear_input: bool = False,
        clear_output: bool = False,
    ) -> None:
        new_backend = self.backend if backend is None else backend
        if new_backend not in AUDIO_BACKENDS:
            raise ValueError(f"不支持的音频后端: {new_backend}")
        new_in = None if clear_input else (self.input_device if input_device is None else (input_device or None))
        new_out = None if clear_output else (self.output_device if output_device is None else (output_device or None))
        changed = (
            new_backend != self.backend
            or new_in != self.input_device
            or new_out != self.output_device
        )
        self.backend = new_backend
        self.input_device = new_in
        self.output_device = new_out
        if changed and self.active:
            self.stop()
            if self.backend != "disabled":
                self.start()

    def _clear_buffers(self) -> None:
        for q in (self._downlink_q, self._uplink_q, self._dtmf_downlink_q, self._dtmf_uplink_q):
            while True:
                try:
                    q.get_nowait()
                except queue.Empty:
                    break
        with self._lock:
            self._loopback_ring.clear()
            self._loopback_ring.extend([SILENCE_FRAME] * LOOPBACK_DELAY_FRAMES)

    def start(self) -> None:
        if self.active:
            return
        self.last_error = None
        self._clear_buffers()
        if self.backend == "disabled":
            self.active = False
            return
        if self.backend == "loopback":
            self.active = True
            log.info("audio bridge started (backend=loopback)")
            return
        if self.backend == "sounddevice":
            sd, err = _import_sounddevice()
            if sd is None:
                self.last_error = f"PortAudio / sounddevice 不可用: {err}"
                raise AudioBridgeError(self.last_error)
            try:
                in_dev = _resolve_sd_device(sd, self.input_device, kind="input")
                out_dev = _resolve_sd_device(sd, self.output_device, kind="output")
                in_sr, in_ch = _select_sd_format(sd, in_dev, kind="input")
                out_sr, out_ch = _select_sd_format(sd, out_dev, kind="output")
                in_block = max(1, int(round(in_sr * FRAME_MS / 1000.0)))
                out_block = max(1, int(round(out_sr * FRAME_MS / 1000.0)))

                def _in_cb(indata, frames, time_info, status) -> None:  # noqa: ARG001
                    arr = np.frombuffer(bytes(indata), dtype="<i2")
                    if in_ch > 1:
                        arr = arr.reshape(-1, in_ch)[:, 0]
                    if in_sr != SAMPLE_RATE:
                        arr = _resample_int16_mono(arr, in_sr, SAMPLE_RATE)
                    data = arr.tobytes()
                    if len(data) < FRAME_BYTES:
                        data = data + b"\x00" * (FRAME_BYTES - len(data))
                    _queue_put_drop_oldest(self._downlink_q, data[:FRAME_BYTES])

                def _out_cb(outdata, frames, time_info, status) -> None:  # noqa: ARG001
                    chunk: Optional[bytes] = None
                    try:
                        chunk = self._dtmf_uplink_q.get_nowait()
                    except queue.Empty:
                        try:
                            chunk = self._uplink_q.get_nowait()
                        except queue.Empty:
                            chunk = SILENCE_FRAME
                    if out_sr != SAMPLE_RATE or out_ch > 1:
                        mono = np.frombuffer(chunk, dtype="<i2")
                        if out_sr != SAMPLE_RATE:
                            mono = _resample_int16_mono(mono, SAMPLE_RATE, out_sr)
                        if out_ch > 1:
                            mono = np.repeat(mono[:, None], out_ch, axis=1).reshape(-1)
                        chunk = mono.tobytes()
                    needed = len(outdata)
                    if len(chunk) >= needed:
                        outdata[:] = chunk[:needed]
                    else:
                        outdata[:] = chunk + b"\x00" * (needed - len(chunk))

                in_stream = sd.RawInputStream(
                    samplerate=in_sr,
                    channels=in_ch,
                    dtype="int16",
                    blocksize=in_block,
                    device=in_dev,
                    callback=_in_cb,
                )
                out_stream = sd.RawOutputStream(
                    samplerate=out_sr,
                    channels=out_ch,
                    dtype="int16",
                    blocksize=out_block,
                    device=out_dev,
                    callback=_out_cb,
                )
                in_stream.start()
                out_stream.start()
                self._in_stream = in_stream
                self._out_stream = out_stream
                self.active = True
                log.info(
                    "audio bridge started (backend=sounddevice, in=%r@%dHz/%dch, out=%r@%dHz/%dch)",
                    self.input_device,
                    in_sr,
                    in_ch,
                    self.output_device,
                    out_sr,
                    out_ch,
                )
            except AudioBridgeError:
                self.stop()
                raise
            except Exception as exc:
                self.last_error = f"打开音频设备失败: {exc}"
                self.stop()
                raise AudioBridgeError(self.last_error) from exc

    def stop(self) -> None:
        self.active = False
        for attr in ("_in_stream", "_out_stream"):
            stream = getattr(self, attr, None)
            setattr(self, attr, None)
            if stream is not None:
                with contextlib.suppress(Exception):
                    stream.stop()
                with contextlib.suppress(Exception):
                    stream.close()
        self._clear_buffers()

    def write_uplink_frame(self, pcm_bytes: bytes) -> None:
        """Accept 16 kHz mono int16 PCM from the browser microphone."""
        if not pcm_bytes:
            return
        frames = _chunk_pcm_frames(pcm_bytes)
        if self.backend == "loopback":
            with self._lock:
                for f in frames:
                    self._loopback_ring.append(f)
            return
        if self.backend == "sounddevice":
            for f in frames:
                _queue_put_drop_oldest(self._uplink_q, f)

    def read_downlink_frame(self) -> bytes:
        """Return one 20 ms (640-byte) 16 kHz mono int16 PCM frame for the browser."""
        if self.backend == "loopback":
            try:
                return self._dtmf_downlink_q.get_nowait()
            except queue.Empty:
                pass
            with self._lock:
                if len(self._loopback_ring) > 0:
                    return self._loopback_ring.popleft()
            return SILENCE_FRAME
        if self.backend == "sounddevice":
            try:
                return self._downlink_q.get_nowait()
            except queue.Empty:
                return SILENCE_FRAME
        return SILENCE_FRAME

    def inject_dtmf(self, digit: str) -> dict[str, Any]:
        """Inject a 140 ms ITU-T Q.23 DTMF tone into the active bridge."""
        pcm = generate_dtmf_pcm(digit, duration_ms=140, sample_rate=SAMPLE_RATE)
        frames = _chunk_pcm_frames(pcm)
        if self.backend == "loopback":
            for f in frames:
                _queue_put_drop_oldest(self._dtmf_downlink_q, f)
            method = "inband_pcm"
        elif self.backend == "sounddevice":
            for f in frames:
                _queue_put_drop_oldest(self._dtmf_uplink_q, f)
            method = "inband_pcm"
        else:
            method = "disabled"
        return {
            "digit": digit.strip().upper(),
            "backend": self.backend,
            "method": method,
            "frames": len(frames),
            "duration_ms": 140,
            "pipewire_telephony_available": self.pipewire_telephony_available,
        }


class WebRtcManager:
    """Manages a single browser softphone ``RTCPeerConnection`` via ``aiortc``."""

    def __init__(self, bridge: AudioBridge) -> None:
        self.bridge = bridge
        self._pc: Any = None
        self._tasks: set[asyncio.Task] = set()
        self._outbound_tracks: list[Any] = []
        self._lock = asyncio.Lock()

    @property
    def aiortc_available(self) -> bool:
        return is_aiortc_available()

    @property
    def state(self) -> str:
        if self._pc is None:
            return "closed"
        return str(getattr(self._pc, "connectionState", "new") or "new")

    async def handle_offer(self, sdp: str, sdp_type: str = "offer") -> dict[str, str]:
        av, MediaStreamTrack, RTCPeerConnection, RTCSessionDescription, err = _import_aiortc()
        if err is not None:
            raise AudioBridgeError(f"aiortc 不可用，无法建立 WebRTC 语音连接: {err}")

        async with self._lock:
            await self._close_unlocked()
            # Start the configured audio backend before advertising the answer.
            self.bridge.start()

            pc = RTCPeerConnection()
            self._pc = pc

            class _BridgeAudioTrack(MediaStreamTrack):
                kind = "audio"

                def __init__(self, audio_bridge: AudioBridge) -> None:
                    super().__init__()
                    self._bridge = audio_bridge
                    self._timestamp = 0
                    self._start: Optional[float] = None

                async def recv(self):
                    if self.readyState != "live":
                        raise asyncio.CancelledError
                    if self._start is None:
                        self._start = time.monotonic()
                    else:
                        target = self._start + (self._timestamp / float(SAMPLE_RATE))
                        delay = target - time.monotonic()
                        if delay > 0:
                            await asyncio.sleep(delay)
                    pcm_bytes = self._bridge.read_downlink_frame()
                    samples = np.frombuffer(pcm_bytes, dtype="<i2").reshape(1, -1).copy()
                    frame = av.AudioFrame.from_ndarray(samples, format="s16", layout="mono")
                    frame.sample_rate = SAMPLE_RATE
                    frame.pts = self._timestamp
                    frame.time_base = Fraction(1, SAMPLE_RATE)
                    self._timestamp += FRAME_SAMPLES
                    return frame

            async def _consume_inbound(track) -> None:
                resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
                pcm_buf = bytearray()
                try:
                    while True:
                        frame = await track.recv()
                        for out in resampler.resample(frame):
                            arr = out.to_ndarray()
                            chunk = np.asarray(arr, dtype="<i2").tobytes()
                            if chunk:
                                pcm_buf.extend(chunk)
                        while len(pcm_buf) >= FRAME_BYTES:
                            self.bridge.write_uplink_frame(bytes(pcm_buf[:FRAME_BYTES]))
                            del pcm_buf[:FRAME_BYTES]
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if type(exc).__name__ == "MediaStreamError":
                        log.debug("inbound WebRTC audio track ended")
                    else:
                        log.warning("inbound WebRTC audio track stopped: %s: %s", type(exc).__name__, exc)

            @pc.on("track")
            def _on_track(track) -> None:
                if getattr(track, "kind", None) != "audio":
                    return
                task = asyncio.get_running_loop().create_task(_consume_inbound(track))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

            @pc.on("connectionstatechange")
            def _on_state_change() -> None:
                conn_state = getattr(pc, "connectionState", None)
                log.info("WebRTC connection state -> %s", conn_state)
                if conn_state in ("failed", "closed"):
                    # Best-effort stop bridge if this PC is still current.
                    if self._pc is pc and conn_state == "closed":
                        self.bridge.stop()

            try:
                await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type=sdp_type))
                outbound = _BridgeAudioTrack(self.bridge)
                self._outbound_tracks.append(outbound)
                pc.addTrack(outbound)
                answer = await pc.createAnswer()
                await pc.setLocalDescription(answer)
            except Exception as exc:
                await self._close_unlocked()
                raise AudioBridgeError(f"WebRTC SDP 协商失败: {exc}") from exc

            if pc.iceGatheringState != "complete":
                ice_done = asyncio.Event()

                @pc.on("icegatheringstatechange")
                def _on_ice() -> None:
                    if pc.iceGatheringState == "complete":
                        ice_done.set()

                if pc.iceGatheringState == "complete":
                    ice_done.set()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(ice_done.wait(), timeout=3.0)

            local = pc.localDescription
            return {"sdp": local.sdp, "type": local.type}

    async def _close_unlocked(self) -> None:
        pc, self._pc = self._pc, None
        tracks, self._outbound_tracks = self._outbound_tracks, []
        for track in tracks:
            with contextlib.suppress(Exception):
                track.stop()
        tasks, self._tasks = list(self._tasks), set()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
        if pc is not None:
            # Yield one tick so aiortc's __connect() coroutine (if just created)
            # settles cleanly before closing the ICE transport.
            await asyncio.sleep(0)
            with contextlib.suppress(Exception):
                await pc.close()
        self.bridge.stop()

    async def close(self) -> None:
        async with self._lock:
            await self._close_unlocked()
