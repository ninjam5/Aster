"""Global Push-to-Talk (`) daemon using Deepgram Nova-3 (/v1/listen) STT and Colin TTS.

Hold the configured Push-to-Talk key (default: backtick `` ` `` / VK_OEM_3) to
stream microphone PCM16 audio directly to Deepgram (default ``nova-3`` with
app/playbook keyterms) and turn the Dynamic Island perimeter Blue in the
OpenCharm ``listening`` state. On release, trailing audio is flushed, the final
transcript is dispatched to ``core.brain.process_user_input``, and spoken
acknowledgments + 1-2 sentence replies stream over Deepgram Flux TTS
(``flux-colin-en``) with instant barge-in cancellation on key press.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
from dataclasses import dataclass, field
import json
import queue
import re
import sys
import threading
import time
from typing import Any, Callable
import urllib.parse

import aiohttp
import numpy as np

try:
    import sounddevice as sd
except Exception:  # pragma: no cover - depends on audio backend
    sd = None

try:
    from pynput import keyboard as _pynput_keyboard
except Exception:  # pragma: no cover - headless / non-desktop environments
    _pynput_keyboard = None


DEEPGRAM_V1_WS_URL = "wss://api.deepgram.com/v1/listen"
DEEPGRAM_V2_WS_URL = "wss://api.deepgram.com/v2/listen"
DEEPGRAM_TTS_URL = "https://api.deepgram.com/v2/speak"
TARGET_SAMPLE_RATE = 16000
TTS_SAMPLE_RATE = 24000
BLOCK_SAMPLES_50MS = TARGET_SAMPLE_RATE // 20  # 800 samples = 1600 bytes @ int16
VK_OEM_3 = 0xC0  # Windows virtual-key code for ` / ~

DEFAULT_PTT_KEYTERMS: tuple[str, ...] = (
    "Aster",
    "Jarvis",
    "Stremio",
    "Discord",
    "Spotify",
    "Chrome",
    "Telegram",
    "Steam",
    "Epic Games",
    "Riot Client",
    "League of Legends",
    "VS Code",
    "Instagram",
    "YouTube",
    "GitHub",
    "Reddit",
    "Gmail",
    "File Explorer",
    "Assist Mode",
    "Drive Mode",
    "Ghost Cursor",
    "Dynamic Island",
    "LGTM",
    "PolyStrata",
    "Qwen",
)


def build_ptt_keyterms(configured_keyterms: list[str] | tuple[str, ...] | None = None) -> list[str]:
    """Merge configured keyterms, runtime owner name, and default desktop terms (max 80)."""
    candidates: list[str] = []
    if configured_keyterms:
        candidates.extend(str(k) for k in configured_keyterms)
    try:
        import config
        owner = str(getattr(config, "OWNER_NAME", "") or "").strip()
        if owner:
            candidates.append(owner)
    except Exception:
        pass
    candidates.extend(DEFAULT_PTT_KEYTERMS)

    deduped: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        clean = str(raw or "").strip()
        if not clean:
            continue
        low = clean.lower()
        if low in seen:
            continue
        seen.add(low)
        deduped.append(clean)
        if len(deduped) >= 80:
            break
    return deduped


def clean_text_for_tts(text: str) -> str:
    """Strip payload tags and markdown noise before sending text to Deepgram TTS."""
    raw = str(text or "")
    raw = re.sub(r"\[NATIVE_AUDIO_PAYLOAD:[^\]]+\]", "", raw)
    raw = re.sub(r"```[\s\S]*?```", " ", raw)
    raw = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", raw)
    raw = re.sub(r"[*_`~>#]+", "", raw)
    return re.sub(r"\s+", " ", raw).strip()


def build_deepgram_v1_url(
    model: str = "nova-3",
    sample_rate: int = TARGET_SAMPLE_RATE,
    keyterms: list[str] | tuple[str, ...] | None = None,
    base_url: str = DEEPGRAM_V1_WS_URL,
) -> str:
    """Build the Deepgram Nova-3 / Nova-2 v1 streaming WebSocket URL."""
    chosen_model = str(model or "nova-3").strip() or "nova-3"
    params: list[tuple[str, str]] = [
        ("model", chosen_model),
        ("encoding", "linear16"),
        ("sample_rate", str(int(sample_rate))),
        ("channels", "1"),
        ("smart_format", "true"),
        ("punctuate", "true"),
        ("interim_results", "true"),
        ("endpointing", "false"),
    ]
    param_name = "keywords" if chosen_model.lower().startswith("nova-2") else "keyterm"
    for term in keyterms or ():
        clean = str(term).strip()
        if clean:
            params.append((param_name, clean))
    return f"{base_url}?{urllib.parse.urlencode(params)}"


def build_deepgram_v2_url(
    model: str = "flux-general-en",
    sample_rate: int = TARGET_SAMPLE_RATE,
    keyterms: list[str] | tuple[str, ...] | None = None,
    base_url: str = DEEPGRAM_V2_WS_URL,
) -> str:
    """Build the Deepgram Flux v2 streaming WebSocket URL."""
    params: list[tuple[str, str]] = [
        ("model", str(model or "flux-general-en")),
        ("sample_rate", str(int(sample_rate))),
        ("encoding", "linear16"),
    ]
    for term in keyterms or ():
        clean = str(term).strip()
        if clean:
            params.append(("keyterm", clean))
    return f"{base_url}?{urllib.parse.urlencode(params)}"


def build_deepgram_stt_url(
    model: str = "nova-3",
    sample_rate: int = TARGET_SAMPLE_RATE,
    keyterms: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Dispatch to /v2/listen for Flux models or /v1/listen for Nova-3/Nova-2 models."""
    chosen = str(model or "nova-3").strip() or "nova-3"
    if chosen.lower().startswith("flux"):
        return build_deepgram_v2_url(model=chosen, sample_rate=sample_rate, keyterms=keyterms)
    return build_deepgram_v1_url(model=chosen, sample_rate=sample_rate, keyterms=keyterms)


def matches_ptt_key(key: Any, configured_key: str = "`") -> bool:
    """Return True if a pynput key event matches the configured Push-to-Talk key."""
    cfg = str(configured_key or "`").strip()
    cfg_lower = cfg.lower()
    vk = getattr(key, "vk", None)
    ch = getattr(key, "char", None)
    name = getattr(key, "name", None)

    if cfg_lower in ("`", "~", "backtick", "grave"):
        if vk == VK_OEM_3:
            return True
        if isinstance(ch, str) and ch in ("`", "~"):
            return True
        return False

    if len(cfg) == 1:
        if isinstance(ch, str) and ch.lower() == cfg_lower:
            return True
        if vk is not None and cfg.upper().isalnum() and vk == ord(cfg.upper()):
            return True
        return False

    if isinstance(name, str) and name.lower() == cfg_lower:
        return True
    return False


def is_backtick_physically_down() -> bool:
    """Windows helper: True while VK_OEM_3 (` / ~) is physically held down."""
    if sys.platform != "win32":
        return True
    try:
        return bool(ctypes.windll.user32.GetAsyncKeyState(VK_OEM_3) & 0x8000)
    except Exception:
        return True


def compute_pcm16_rms_level(pcm_bytes: bytes) -> float:
    """Normalize int16 PCM frame energy to [0.0, 1.0] for eye-swell animations."""
    if not pcm_bytes:
        return 0.0
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable <= 0:
        return 0.0
    arr = np.frombuffer(pcm_bytes[:usable], dtype=np.int16)
    if arr.size == 0:
        return 0.0
    rms = float(np.sqrt(np.mean(arr.astype(np.float32) ** 2)))
    return min(1.0, max(0.0, rms / 8000.0))


def resample_mono_int16(data: np.ndarray, src_rate: int, dst_rate: int = TARGET_SAMPLE_RATE) -> bytes:
    """Convert raw audio array (mono/multi-channel) into 16kHz mono int16 PCM bytes."""
    arr = np.asarray(data)
    if arr.ndim > 1:
        arr = arr[:, 0]
    if arr.size == 0:
        return b""
    if int(src_rate) == int(dst_rate):
        return arr.astype(np.int16, copy=False).tobytes()

    dst_len = max(1, int(round(arr.size * float(dst_rate) / float(src_rate))))
    src_x = np.linspace(0.0, 1.0, num=arr.size, endpoint=False)
    dst_x = np.linspace(0.0, 1.0, num=dst_len, endpoint=False)
    resampled = np.interp(dst_x, src_x, arr.astype(np.float32))
    return np.clip(np.rint(resampled), -32768, 32767).astype(np.int16).tobytes()


def format_live_preview(text: str, max_chars: int = 160) -> str:
    """Keep the trailing words within max_chars without slicing mid-word."""
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= max_chars:
        return cleaned
    tail = cleaned[-(max_chars - 3):]
    space_idx = tail.find(" ")
    if space_idx != -1 and space_idx < len(tail) - 1:
        tail = tail[space_idx + 1:]
    return f"...{tail}"


class TranscriptAccumulator:
    """Accumulates Deepgram /v1/listen (Results) and /v2/listen (TurnInfo) transcripts."""

    def __init__(self) -> None:
        self.completed_turns: list[str] = []
        self.current_interim: str = ""

    def handle_message(self, payload: dict[str, Any]) -> None:
        """Ingest one decoded JSON message from Deepgram /v1/listen or /v2/listen."""
        if not isinstance(payload, dict):
            return

        msg_type = payload.get("type")
        if msg_type == "Results":
            channel = payload.get("channel") or {}
            alternatives = channel.get("alternatives") or []
            top = alternatives[0] if alternatives and isinstance(alternatives[0], dict) else {}
            text = str(top.get("transcript") or "").strip()
            is_final = bool(payload.get("is_final"))
            if is_final:
                if text and (not self.completed_turns or self.completed_turns[-1] != text):
                    self.completed_turns.append(text)
                self.current_interim = ""
            elif text:
                self.current_interim = text
            return

        if msg_type != "TurnInfo":
            return

        event = str(payload.get("event") or "")
        text = str(payload.get("transcript") or "").strip()

        if event == "EndOfTurn":
            if text:
                if not self.completed_turns or self.completed_turns[-1] != text:
                    self.completed_turns.append(text)
            elif self.current_interim:
                if not self.completed_turns or self.completed_turns[-1] != self.current_interim:
                    self.completed_turns.append(self.current_interim)
            self.current_interim = ""
        elif event in ("StartOfTurn", "Update", "EagerEndOfTurn", "TurnResumed"):
            if text:
                self.current_interim = text

    def current_text(self) -> str:
        """Return live preview transcript including current in-flight turn."""
        parts = list(self.completed_turns)
        if self.current_interim and (not parts or parts[-1] != self.current_interim):
            parts.append(self.current_interim)
        return " ".join(parts).strip()

    def finalize(self) -> str:
        """Return the complete transcript once the stream closes."""
        return self.current_text()


@dataclass
class _PTTSession:
    seq: int
    loop: asyncio.AbstractEventLoop
    audio_queue: asyncio.Queue[bytes | None]
    stt_model: str = "nova-3"
    started_at: float = field(default_factory=time.monotonic)
    mic_stream: Any = None
    accumulator: TranscriptAccumulator = field(default_factory=TranscriptAccumulator)
    stop_sending: bool = False


class PushToTalkController:
    """Coordinates global hold-to-talk hotkey, mic stream, Deepgram Nova-3 STT, brain dispatch, and Colin TTS."""

    def __init__(
        self,
        *,
        hotkey: str = "`",
        on_transcript: Callable[[str], Any] | None = None,
    ) -> None:
        self._hotkey = str(hotkey or "`").strip() or "`"
        self._on_transcript = on_transcript or self._default_brain_dispatch

        self._lock = threading.RLock()
        self._holding = False
        self._closed = False
        self._started = False
        self._session_seq = 0
        self._active_session: _PTTSession | None = None

        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._brain_queue: queue.Queue[str | None] = queue.Queue()
        self._brain_thread: threading.Thread | None = None
        self._tts_queue: queue.Queue[tuple[int, str, bool] | None] = queue.Queue()
        self._tts_thread: threading.Thread | None = None
        self._tts_epoch = 0
        self._tts_abort = threading.Event()
        self._key_listener: Any = None
        self._last_rms_emit = 0.0

    def _default_brain_dispatch(self, transcript: str) -> None:
        from core.brain import _format_response_for_notch, process_user_input
        print(f"[Aster PTT] Sending to Aster: {transcript}")
        reply = process_user_input(
            transcript,
            status_callback=lambda ack: self.speak_text(ack, is_ack=True),
        )
        if reply:
            short_spoken, _ = _format_response_for_notch(str(reply), max_chars=220, max_sentences=2)
            if short_spoken:
                self.speak_text(short_spoken, is_ack=False)

    def start(self) -> bool:
        """Start the async Deepgram worker loop, brain queue worker, and global hotkey listener."""
        with self._lock:
            if self._started:
                return True
            self._closed = False
            self._ensure_worker_threads()

            if _pynput_keyboard is None:
                print("[Aster PTT] pynput unavailable — global push-to-talk hotkey disabled.")
                self._started = True
                return False

            def _on_press(key: Any) -> None:
                if matches_ptt_key(key, self._hotkey):
                    self.on_key_press()

            def _on_release(key: Any) -> None:
                if matches_ptt_key(key, self._hotkey):
                    self.on_key_release()

            self._key_listener = _pynput_keyboard.Listener(
                on_press=_on_press,
                on_release=_on_release,
            )
            self._key_listener.daemon = True
            self._key_listener.start()
            self._started = True
            import config
            stt_model = getattr(config, "PUSH_TO_TALK_STT_MODEL", "nova-3")
            tts_note = "Colin TTS" if getattr(config, "PUSH_TO_TALK_TTS_ENABLED", True) else "no TTS"
            print(f"[Aster PTT] Push-to-Talk active — hold '{self._hotkey}' to speak ({stt_model}, {tts_note}).")
            return True

    def stop(self) -> None:
        """Stop listening and tear down background workers cleanly."""
        self.stop_tts()
        with self._lock:
            self._closed = True
            self._holding = False
            session = self._active_session
            self._active_session = None

        if session is not None:
            self._close_mic_stream(session)
            self._enqueue_audio(session, None)

        if self._key_listener is not None:
            with contextlib.suppress(Exception):
                self._key_listener.stop()
            self._key_listener = None

        with contextlib.suppress(Exception):
            self._brain_queue.put_nowait(None)
        with contextlib.suppress(Exception):
            self._tts_queue.put_nowait(None)

        if self._loop is not None:
            with contextlib.suppress(Exception):
                self._loop.call_soon_threadsafe(self._loop.stop)

        self._started = False

    def stop_tts(self) -> None:
        """Immediately cancel any queued or actively playing Push-to-Talk speech (barge-in)."""
        with self._lock:
            self._tts_epoch += 1
            self._tts_abort.set()
        while True:
            try:
                self._tts_queue.get_nowait()
            except queue.Empty:
                break

    def speak_text(self, text: str, *, is_ack: bool = False) -> None:
        """Queue short cleaned text for Deepgram Colin TTS playback on Push-to-Talk."""
        import config
        if not getattr(config, "PUSH_TO_TALK_TTS_ENABLED", True):
            return
        cleaned = clean_text_for_tts(text)
        if not cleaned:
            return
        with self._lock:
            if self._closed or self._holding:
                return
            self._ensure_worker_threads()
            self._tts_abort.clear()
            epoch = self._tts_epoch
        self._tts_queue.put((epoch, cleaned, is_ack))

    def _synthesize_and_play_tts(self, epoch: int, text: str, is_ack: bool) -> None:
        with self._lock:
            if epoch != self._tts_epoch or self._holding or self._closed:
                return
            loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            fut = asyncio.run_coroutine_threadsafe(
                self._stream_deepgram_tts(epoch, text, is_ack),
                loop,
            )
            fut.result(timeout=20.0)
        except Exception as exc:
            if not self._tts_abort.is_set() and not self._closed:
                print(f"[Aster PTT] TTS playback error: {exc}")

    async def _stream_deepgram_tts(self, epoch: int, text: str, is_ack: bool) -> None:
        import config
        api_key = str(getattr(config, "DEEPGRAM_API_KEY", "") or "").strip()
        if not api_key or sd is None:
            return
        if self._tts_abort.is_set() or self._holding or epoch != self._tts_epoch:
            return

        model = str(getattr(config, "DEEPGRAM_TTS_MODEL", "flux-colin-en") or "flux-colin-en")
        params = urllib.parse.urlencode({
            "model": model,
            "encoding": "linear16",
            "container": "none",
            "sample_rate": str(TTS_SAMPLE_RATE),
            "mip_opt_out": "false",
        })
        url = f"{DEEPGRAM_TTS_URL}?{params}"
        timeout = aiohttp.ClientTimeout(total=18.0, sock_connect=6.0)

        out_stream = None
        try:
            async with aiohttp.ClientSession(timeout=timeout) as http_session:
                async with http_session.post(
                    url,
                    headers={
                        "Authorization": f"Token {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={"text": text},
                ) as resp:
                    if resp.status != 200:
                        body = await resp.text()
                        print(f"[Aster PTT] Deepgram TTS HTTP {resp.status}: {body[:160]}")
                        return

                    out_stream = sd.OutputStream(
                        samplerate=TTS_SAMPLE_RATE,
                        channels=1,
                        dtype="int16",
                    )
                    out_stream.start()
                    if is_ack and not self._holding and epoch == self._tts_epoch:
                        self._set_overlay_state("speaking", text, "Push-to-Talk", mood="happy")

                    remainder = b""
                    async for chunk in resp.content.iter_chunked(4096):
                        if self._tts_abort.is_set() or self._holding or self._closed or epoch != self._tts_epoch:
                            with contextlib.suppress(Exception):
                                out_stream.abort()
                            return
                        if not chunk:
                            continue
                        buf = remainder + chunk
                        usable = len(buf) - (len(buf) % 2)
                        remainder = buf[usable:]
                        if usable <= 0:
                            continue
                        pcm = np.frombuffer(buf[:usable], dtype=np.int16)
                        await asyncio.to_thread(out_stream.write, pcm)
        finally:
            if out_stream is not None:
                with contextlib.suppress(Exception):
                    if self._tts_abort.is_set() or self._holding:
                        out_stream.abort()
                    else:
                        out_stream.stop()
                with contextlib.suppress(Exception):
                    out_stream.close()

    def is_holding(self) -> bool:
        with self._lock:
            return self._holding

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "started": self._started,
                "holding": self._holding,
                "hotkey": self._hotkey,
                "session_seq": self._session_seq,
            }

    def _ensure_worker_threads(self) -> None:
        if self._loop is None:
            ready = threading.Event()
            loop_holder: dict[str, asyncio.AbstractEventLoop] = {}

            def _run_loop() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                loop_holder["loop"] = loop
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    with contextlib.suppress(Exception):
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    loop.close()

            self._loop_thread = threading.Thread(target=_run_loop, name="ptt-deepgram-loop", daemon=True)
            self._loop_thread.start()
            ready.wait(timeout=3.0)
            self._loop = loop_holder.get("loop")

        if self._brain_thread is None or not self._brain_thread.is_alive():
            def _run_brain_worker() -> None:
                while True:
                    text = self._brain_queue.get()
                    if text is None:
                        break
                    try:
                        self._on_transcript(text)
                    except Exception as exc:
                        print(f"[Aster PTT] Dispatch error: {exc}")
                        self._set_overlay_state("failed", f"Voice command failed", auto_idle_sec=3.0, mood="oops")

            self._brain_thread = threading.Thread(target=_run_brain_worker, name="ptt-brain-worker", daemon=True)
            self._brain_thread.start()

        if self._tts_thread is None or not self._tts_thread.is_alive():
            def _run_tts_worker() -> None:
                while True:
                    item = self._tts_queue.get()
                    if item is None:
                        break
                    epoch, text, is_ack = item
                    self._synthesize_and_play_tts(epoch, text, is_ack)

            self._tts_thread = threading.Thread(target=_run_tts_worker, name="ptt-tts-worker", daemon=True)
            self._tts_thread.start()

    def _set_overlay_state(
        self,
        state: str,
        text: str = "",
        subtext: str = "",
        auto_idle_sec: float = 0.0,
        mood: str = "",
    ) -> None:
        try:
            from tools import overlay as _overlay
            _overlay.set_island_state(
                state,
                text=text,
                subtext=subtext,
                auto_idle_sec=auto_idle_sec,
                mood=mood,
            )
        except Exception:
            pass

    def _set_overlay_voice_level(self, level: float) -> None:
        try:
            from tools import overlay as _overlay
            if hasattr(_overlay, "set_voice_level"):
                _overlay.set_voice_level(level)
        except Exception:
            pass

    def _enqueue_audio(self, session: _PTTSession, payload: bytes | None) -> None:
        try:
            if not session.loop.is_closed():
                session.loop.call_soon_threadsafe(session.audio_queue.put_nowait, payload)
        except Exception:
            pass

    def _open_mic_stream(self, session: _PTTSession) -> Any:
        if sd is None:
            print("[Aster PTT] sounddevice is unavailable — cannot record microphone.")
            return None

        def _make_callback(src_rate: int):
            def _callback(indata: np.ndarray, _frames: int, _time_info: Any, _status: Any) -> None:
                if session.stop_sending or self._closed:
                    return
                pcm_bytes = resample_mono_int16(indata, src_rate=src_rate, dst_rate=TARGET_SAMPLE_RATE)
                if not pcm_bytes:
                    return
                self._enqueue_audio(session, pcm_bytes)
                now = time.monotonic()
                if now - self._last_rms_emit >= 0.075:
                    self._last_rms_emit = now
                    self._set_overlay_voice_level(compute_pcm16_rms_level(pcm_bytes))
            return _callback

        try:
            stream = sd.InputStream(
                samplerate=TARGET_SAMPLE_RATE,
                channels=1,
                dtype="int16",
                blocksize=BLOCK_SAMPLES_50MS,
                callback=_make_callback(TARGET_SAMPLE_RATE),
            )
            stream.start()
            return stream
        except Exception:
            # Fallback to device native sample rate and resample to 16kHz
            dev_info = sd.query_devices(kind="input")
            native_rate = int(float(dev_info.get("default_samplerate", 44100)))
            blocksize = max(256, native_rate // 20)
            stream = sd.InputStream(
                samplerate=native_rate,
                channels=1,
                dtype="int16",
                blocksize=blocksize,
                callback=_make_callback(native_rate),
            )
            stream.start()
            return stream

    def _close_mic_stream(self, session: _PTTSession) -> None:
        session.stop_sending = True
        stream = session.mic_stream
        session.mic_stream = None
        if stream is not None:
            with contextlib.suppress(Exception):
                stream.stop()
            with contextlib.suppress(Exception):
                stream.close()

    def _start_release_watchdog(self, session_seq: int) -> None:
        if sys.platform != "win32" or self._hotkey.lower() not in ("`", "~", "backtick", "grave"):
            return

        def _watch() -> None:
            up_streak = 0
            time.sleep(0.16)
            while True:
                with self._lock:
                    if not self._holding or self._closed or self._session_seq != session_seq:
                        return
                if not is_backtick_physically_down():
                    up_streak += 1
                    if up_streak >= 2:
                        self.on_key_release()
                        return
                else:
                    up_streak = 0
                time.sleep(0.08)

        threading.Thread(target=_watch, name="ptt-release-watchdog", daemon=True).start()

    def on_key_press(self) -> None:
        """Begin Push-to-Talk listening session (debounced against OS key auto-repeat)."""
        self.stop_tts()
        with self._lock:
            if self._holding or self._closed:
                return
            self._ensure_worker_threads()

            import config
            api_key = str(getattr(config, "DEEPGRAM_API_KEY", "") or "").strip()
            if not api_key:
                print("[Aster PTT] Deepgram API key missing in secrets.yaml; cannot start push-to-talk.")
                self._set_overlay_state("failed", "Deepgram key missing", "Add deepgram.api_key in secrets.yaml", auto_idle_sec=3.0, mood="oops")
                return

            stt_model = str(getattr(config, "PUSH_TO_TALK_STT_MODEL", "nova-3") or "nova-3").strip() or "nova-3"
            self._holding = True
            self._session_seq += 1
            seq = self._session_seq
            assert self._loop is not None
            session = _PTTSession(
                seq=seq,
                loop=self._loop,
                audio_queue=asyncio.Queue(),
                stt_model=stt_model,
            )
            self._active_session = session

        # Turn notch Blue + OpenCharm 'listening' face immediately (<5ms visual feedback)
        self._set_overlay_voice_level(0.0)
        self._set_overlay_state(
            "listening",
            "Listening...",
            f"Release '{self._hotkey}' when done",
            auto_idle_sec=0.0,
            mood="listening",
        )

        # Open microphone stream immediately so leading speech is buffered while WS connects
        try:
            session.mic_stream = self._open_mic_stream(session)
        except Exception as exc:
            print(f"[Aster PTT] Failed to open microphone: {exc}")
            with self._lock:
                self._holding = False
                if self._active_session is session:
                    self._active_session = None
            self._set_overlay_state("failed", "Mic unavailable", str(exc)[:40], auto_idle_sec=3.0, mood="oops")
            return

        asyncio.run_coroutine_threadsafe(
            self._stream_deepgram_session(session, api_key),
            session.loop,
        )
        self._start_release_watchdog(seq)

    def on_key_release(self) -> None:
        """Stop mic capture, flush trailing silence to Deepgram, and trigger processing."""
        with self._lock:
            if not self._holding:
                return
            self._holding = False
            session = self._active_session

        self._set_overlay_voice_level(0.0)
        if session is None:
            return

        self._close_mic_stream(session)

        preview = format_live_preview(session.accumulator.current_text())
        stt_badge = "Deepgram Flux" if session.stt_model.lower().startswith("flux") else f"Deepgram {session.stt_model}"
        self._set_overlay_state(
            "thinking",
            preview if preview else "Processing speech...",
            stt_badge,
            auto_idle_sec=0.0,
            mood="thinking",
        )

        # Push ~200ms trailing silence so Deepgram catches the final syllable before CloseStream
        silence_50ms = b"\x00" * (BLOCK_SAMPLES_50MS * 2)
        for _ in range(4):
            self._enqueue_audio(session, silence_50ms)
        self._enqueue_audio(session, None)

    async def _stream_deepgram_session(self, session: _PTTSession, api_key: str) -> None:
        """Stream queued PCM16 audio to Deepgram (/v1/listen or /v2/listen) and finalize transcript."""
        import config
        keyterms = build_ptt_keyterms(getattr(config, "DEEPGRAM_STT_KEYTERMS", ["Aster"]))
        url = build_deepgram_stt_url(
            model=session.stt_model,
            sample_rate=TARGET_SAMPLE_RATE,
            keyterms=keyterms,
        )
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10.0)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as http_session:
                async with http_session.ws_connect(
                    url,
                    headers={"Authorization": f"Token {api_key}"},
                    heartbeat=30.0,
                ) as ws:
                    await self._run_ws_exchange(ws, session)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[Aster PTT] Deepgram connection error: {exc}")
        finally:
            self._close_mic_stream(session)
            final_text = session.accumulator.finalize()
            duration = max(0.0, time.monotonic() - session.started_at)
            with self._lock:
                is_latest = (self._session_seq == session.seq) and not self._holding
                if self._active_session is session:
                    self._active_session = None

            if final_text:
                print(f"[Aster PTT] Heard ({duration:.1f}s): {final_text}")
                self._brain_queue.put(final_text)
            else:
                print(f"[Aster PTT] No speech detected ({duration:.1f}s).")
                if is_latest:
                    self._set_overlay_state("idle", "", "", mood="neutral")

    async def _run_ws_exchange(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        session: _PTTSession,
    ) -> None:
        close_sent = False

        async def _send_loop() -> None:
            nonlocal close_sent
            while True:
                chunk = await session.audio_queue.get()
                if chunk is None:
                    break
                if chunk:
                    await ws.send_bytes(chunk)
            close_sent = True
            if not session.stt_model.lower().startswith("flux"):
                await ws.send_str(json.dumps({"type": "Finalize"}))
            await ws.send_str(json.dumps({"type": "CloseStream"}))

        async def _recv_loop() -> None:
            last_sent_preview = ""
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except Exception:
                        continue
                    session.accumulator.handle_message(data)
                    if data.get("type") in ("Results", "TurnInfo"):
                        preview = format_live_preview(session.accumulator.current_text())
                        if (
                            preview
                            and preview != last_sent_preview
                            and self._holding
                            and self._session_seq == session.seq
                        ):
                            last_sent_preview = preview
                            self._set_overlay_state(
                                "listening",
                                preview,
                                f"Release '{self._hotkey}' when done",
                                mood="listening",
                            )
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                    break
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    break

        send_task = asyncio.create_task(_send_loop())
        recv_task = asyncio.create_task(_recv_loop())
        try:
            await send_task
            # Wait briefly after CloseStream so Deepgram delivers trailing EndOfTurn/Update frames
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(recv_task, timeout=1.6 if close_sent else 0.5)
        finally:
            if not send_task.done():
                send_task.cancel()
            if not recv_task.done():
                recv_task.cancel()
            await asyncio.gather(send_task, recv_task, return_exceptions=True)


_controller: PushToTalkController | None = None
_controller_lock = threading.Lock()


def start_push_to_talk_daemon() -> PushToTalkController | None:
    """Start the global Push-to-Talk hotkey daemon if enabled in config."""
    global _controller
    import config
    if not getattr(config, "PUSH_TO_TALK_ENABLED", True):
        print("[Aster PTT] Disabled via config (voice.push_to_talk_enabled: false).")
        return None
    if not getattr(config, "DEEPGRAM_AVAILABLE", False):
        print("[Aster PTT] Push-to-Talk disabled — add deepgram.api_key in secrets.yaml to enable.")
        return None

    with _controller_lock:
        if _controller is None:
            hotkey = getattr(config, "PUSH_TO_TALK_KEY", "`")
            _controller = PushToTalkController(hotkey=hotkey)
        _controller.start()
        return _controller


def stop_push_to_talk_daemon() -> None:
    """Stop the active Push-to-Talk daemon, if running."""
    global _controller
    with _controller_lock:
        ctrl = _controller
        _controller = None
    if ctrl is not None:
        ctrl.stop()


def get_ptt_status() -> dict[str, Any]:
    """Return a status snapshot of the Push-to-Talk daemon."""
    with _controller_lock:
        if _controller is None:
            return {"started": False, "holding": False}
        return _controller.get_status()
