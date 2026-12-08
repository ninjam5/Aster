"""Unit & lifecycle tests for Global Push-to-Talk (`) with Deepgram Flux STT and Blue Notch."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
import time

import numpy as np
import pytest

from tools import push_to_talk as ptt


class _FakeWebSocket:
    """In-memory aiohttp-like WebSocket mock for testing Deepgram Flux exchange."""

    def __init__(self, responses: list[dict]) -> None:
        self.sent_bytes: list[bytes] = []
        self.sent_texts: list[str] = []
        self._responses = list(responses)
        self._idx = 0
        self._closed = False

    async def send_bytes(self, data: bytes) -> None:
        self.sent_bytes.append(data)

    async def send_str(self, text: str) -> None:
        self.sent_texts.append(text)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._idx < len(self._responses):
            item = self._responses[self._idx]
            self._idx += 1
            await asyncio.sleep(0.01)
            return SimpleNamespace(type=ptt.aiohttp.WSMsgType.TEXT, data=json.dumps(item))
        # Wait briefly for CloseStream before terminating
        for _ in range(40):
            if any("CloseStream" in t for t in self.sent_texts):
                break
            await asyncio.sleep(0.01)
        raise StopAsyncIteration


class TestPushToTalkHelpers:
    def test_build_deepgram_v2_url_encodes_params_and_keyterms(self):
        url = ptt.build_deepgram_v2_url(
            model="flux-general-en",
            sample_rate=16000,
            keyterms=["Aster", "Stremio"],
        )
        assert url.startswith("wss://api.deepgram.com/v2/listen?")
        assert "model=flux-general-en" in url
        assert "sample_rate=16000" in url
        assert "encoding=linear16" in url
        assert "keyterm=Aster" in url
        assert "keyterm=Stremio" in url

    def test_build_deepgram_v1_nova3_url_and_ptt_keyterms(self):
        terms = ptt.build_ptt_keyterms(["Aster"])
        for expected in ("Stremio", "Discord", "Spotify", "Chrome", "Assist Mode", "LGTM"):
            assert expected in terms

        url = ptt.build_deepgram_stt_url(model="nova-3", sample_rate=16000, keyterms=terms)
        assert url.startswith("wss://api.deepgram.com/v1/listen?")
        assert "model=nova-3" in url
        assert "smart_format=true" in url
        assert "endpointing=false" in url
        assert "keyterm=Stremio" in url

        flux_url = ptt.build_deepgram_stt_url(model="flux-general-en", sample_rate=16000, keyterms=terms)
        assert flux_url.startswith("wss://api.deepgram.com/v2/listen?")

    def test_matches_ptt_key_backtick_and_vk_oem3(self):
        assert ptt.matches_ptt_key(SimpleNamespace(vk=ptt.VK_OEM_3, char=None, name=None), "`") is True
        assert ptt.matches_ptt_key(SimpleNamespace(vk=None, char="`", name=None), "`") is True
        assert ptt.matches_ptt_key(SimpleNamespace(vk=None, char="~", name=None), "`") is True
        assert ptt.matches_ptt_key(SimpleNamespace(vk=65, char="a", name=None), "`") is False
        assert ptt.matches_ptt_key(SimpleNamespace(vk=None, char=None, name="f8"), "f8") is True

    def test_compute_pcm16_rms_and_resample(self):
        silence = np.zeros(800, dtype=np.int16).tobytes()
        assert ptt.compute_pcm16_rms_level(silence) == 0.0

        loud = (np.ones(800, dtype=np.int16) * 8000).tobytes()
        assert ptt.compute_pcm16_rms_level(loud) == pytest.approx(1.0, abs=0.05)

        stereo_48k = np.ones((4800, 2), dtype=np.int16) * 1000
        pcm16k = ptt.resample_mono_int16(stereo_48k, src_rate=48000, dst_rate=16000)
        assert len(pcm16k) == 1600 * 2  # 1600 int16 samples

    def test_transcript_accumulator_combines_final_and_trailing_interim(self):
        acc = ptt.TranscriptAccumulator()
        acc.handle_message({"type": "TurnInfo", "event": "StartOfTurn", "transcript": "open"})
        acc.handle_message({"type": "TurnInfo", "event": "Update", "transcript": "open chrome"})
        assert acc.current_text() == "open chrome"

        acc.handle_message({"type": "TurnInfo", "event": "EndOfTurn", "transcript": "Open Chrome."})
        assert acc.current_text() == "Open Chrome."

        acc.handle_message({"type": "TurnInfo", "event": "StartOfTurn", "transcript": "please"})
        assert acc.finalize() == "Open Chrome. please"

    def test_transcript_accumulator_handles_nova3_v1_results(self):
        acc = ptt.TranscriptAccumulator()
        acc.handle_message({
            "type": "Results",
            "is_final": False,
            "channel": {"alternatives": [{"transcript": "ok now bring"}]},
        })
        assert acc.current_text() == "ok now bring"

        acc.handle_message({
            "type": "Results",
            "is_final": True,
            "channel": {"alternatives": [{"transcript": "Okay, now bring Stremio back into view."}]},
        })
        assert acc.current_text() == "Okay, now bring Stremio back into view."

        acc.handle_message({
            "type": "Results",
            "is_final": False,
            "channel": {"alternatives": [{"transcript": "thanks"}]},
        })
        assert acc.finalize() == "Okay, now bring Stremio back into view. thanks"


class TestPushToTalkControllerLifecycle:
    def test_hold_release_streams_deepgram_dispatches_brain_without_tts(self, monkeypatch):
        import config

        dispatched: list[str] = []
        overlay_calls: list[tuple[str, str, str]] = []
        tts_calls: list[str] = []

        class _FakeMicStream:
            def __init__(self) -> None:
                self.stopped = False
                self.closed = False

            def stop(self) -> None:
                self.stopped = True

            def close(self) -> None:
                self.closed = True

        fake_mic = _FakeMicStream()
        fake_ws = _FakeWebSocket([
            {"type": "TurnInfo", "event": "StartOfTurn", "transcript": "what's the"},
            {"type": "TurnInfo", "event": "Update", "transcript": "what's the weather"},
            {"type": "TurnInfo", "event": "EndOfTurn", "transcript": "What's the weather?"},
        ])

        class _FakeWSContext:
            async def __aenter__(self):
                return fake_ws

            async def __aexit__(self, exc_type, exc, tb):
                return False

        class _FakeClientSession:
            def __init__(self, *args, **kwargs) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def ws_connect(self, *args, **kwargs):
                return _FakeWSContext()

        monkeypatch.setattr(config, "DEEPGRAM_API_KEY", "dg-test-key")
        monkeypatch.setattr(ptt.aiohttp, "ClientSession", _FakeClientSession)
        monkeypatch.setattr(ptt, "is_backtick_physically_down", lambda: True)

        ctrl = ptt.PushToTalkController(
            hotkey="`",
            on_transcript=lambda text: dispatched.append(text),
        )
        monkeypatch.setattr(
            ctrl,
            "_set_overlay_state",
            lambda state, text="", subtext="", auto_idle_sec=0.0, mood="": overlay_calls.append(
                (state, text, mood)
            ),
        )
        monkeypatch.setattr(ctrl, "_set_overlay_voice_level", lambda lvl: None)

        def _fake_open_mic(session):
            ctrl._enqueue_audio(session, (np.ones(800, dtype=np.int16) * 500).tobytes())
            return fake_mic

        monkeypatch.setattr(ctrl, "_open_mic_stream", _fake_open_mic)

        # Ensure TTS is never invoked by Push-to-Talk
        import tools.audio as audio_mod
        monkeypatch.setattr(audio_mod, "generate_kokoro_voice", lambda text: tts_calls.append(text) or "")

        try:
            ctrl._ensure_worker_threads()
            ctrl.on_key_press()
            # Repeated OS key-repeat events while held must not create a second session
            ctrl.on_key_press()
            assert ctrl.is_holding() is True
            assert ctrl.get_status()["session_seq"] == 1
            assert overlay_calls[0][0] == "listening"
            assert overlay_calls[0][2] == "listening"

            time.sleep(0.08)
            ctrl.on_key_release()
            assert ctrl.is_holding() is False
            assert fake_mic.stopped and fake_mic.closed

            # Wait up to 2s for async session & brain worker queue to process
            deadline = time.monotonic() + 2.0
            while not dispatched and time.monotonic() < deadline:
                time.sleep(0.02)

            assert dispatched == ["What's the weather?"]
            assert tts_calls == []
            assert any("CloseStream" in txt for txt in fake_ws.sent_texts)
            assert any(state == "thinking" for state, _, _ in overlay_calls)
        finally:
            ctrl.stop()

    def test_empty_speech_resets_overlay_to_idle(self, monkeypatch):
        import config

        dispatched: list[str] = []
        overlay_calls: list[tuple[str, str, str]] = []
        fake_ws = _FakeWebSocket([])

        class _FakeWSContext:
            async def __aenter__(self):
                return fake_ws

            async def __aexit__(self, exc_type, exc, tb):
                return False

        class _FakeClientSession:
            def __init__(self, *args, **kwargs) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def ws_connect(self, *args, **kwargs):
                return _FakeWSContext()

        monkeypatch.setattr(config, "DEEPGRAM_API_KEY", "dg-test-key")
        monkeypatch.setattr(ptt.aiohttp, "ClientSession", _FakeClientSession)
        monkeypatch.setattr(ptt, "is_backtick_physically_down", lambda: True)

        ctrl = ptt.PushToTalkController(hotkey="`", on_transcript=lambda text: dispatched.append(text))
        monkeypatch.setattr(
            ctrl,
            "_set_overlay_state",
            lambda state, text="", subtext="", auto_idle_sec=0.0, mood="": overlay_calls.append(
                (state, text, mood)
            ),
        )
        monkeypatch.setattr(ctrl, "_set_overlay_voice_level", lambda lvl: None)
        monkeypatch.setattr(ctrl, "_open_mic_stream", lambda session: SimpleNamespace(stop=lambda: None, close=lambda: None))

        try:
            ctrl._ensure_worker_threads()
            ctrl.on_key_press()
            time.sleep(0.05)
            ctrl.on_key_release()

            deadline = time.monotonic() + 2.0
            while not any(st == "idle" for st, _, _ in overlay_calls) and time.monotonic() < deadline:
                time.sleep(0.02)

            assert dispatched == []
            assert overlay_calls[-1][0] == "idle"
        finally:
            ctrl.stop()

    def test_missing_deepgram_key_fails_gracefully(self, monkeypatch):
        import config

        overlay_calls: list[tuple[str, str]] = []
        monkeypatch.setattr(config, "DEEPGRAM_API_KEY", "")
        ctrl = ptt.PushToTalkController(hotkey="`")
        monkeypatch.setattr(
            ctrl,
            "_set_overlay_state",
            lambda state, text="", subtext="", auto_idle_sec=0.0, mood="": overlay_calls.append((state, text)),
        )
        try:
            ctrl.on_key_press()
            assert ctrl.is_holding() is False
            assert overlay_calls[-1][0] == "failed"
        finally:
            ctrl.stop()

    def test_format_live_preview_word_boundary_and_dedup(self, monkeypatch):
        long_text = " ".join(["word"] * 50)
        preview = ptt.format_live_preview(long_text, max_chars=40)
        assert preview.startswith("...")
        assert len(preview) <= 40
        assert preview[3:].split(" ")[0] == "word"
        assert ptt.format_live_preview("  Hey,   buddy.  ") == "Hey, buddy."

        # Duplicate TurnInfo transcripts during a hold must not spam redundant overlay updates
        import config

        overlay_calls: list[tuple[str, str]] = []
        fake_ws = _FakeWebSocket([
            {"type": "TurnInfo", "event": "StartOfTurn", "transcript": "Hey,"},
            {"type": "TurnInfo", "event": "Update", "transcript": "Hey,"},
            {"type": "TurnInfo", "event": "Update", "transcript": "Hey, buddy"},
            {"type": "TurnInfo", "event": "EndOfTurn", "transcript": "Hey, buddy"},
        ])

        class _FakeWSContext:
            async def __aenter__(self):
                return fake_ws

            async def __aexit__(self, exc_type, exc, tb):
                return False

        class _FakeClientSession:
            def __init__(self, *args, **kwargs) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def ws_connect(self, *args, **kwargs):
                return _FakeWSContext()

        dispatched: list[str] = []
        monkeypatch.setattr(config, "DEEPGRAM_API_KEY", "dg-test-key")
        monkeypatch.setattr(ptt.aiohttp, "ClientSession", _FakeClientSession)
        monkeypatch.setattr(ptt, "is_backtick_physically_down", lambda: True)

        ctrl = ptt.PushToTalkController(hotkey="`", on_transcript=lambda text: dispatched.append(text))
        monkeypatch.setattr(
            ctrl,
            "_set_overlay_state",
            lambda state, text="", subtext="", auto_idle_sec=0.0, mood="": overlay_calls.append((state, text)),
        )
        monkeypatch.setattr(ctrl, "_set_overlay_voice_level", lambda lvl: None)
        monkeypatch.setattr(
            ctrl,
            "_open_mic_stream",
            lambda session: SimpleNamespace(stop=lambda: None, close=lambda: None),
        )
        try:
            ctrl._ensure_worker_threads()
            ctrl.on_key_press()
            time.sleep(0.08)
            ctrl.on_key_release()

            deadline = time.monotonic() + 2.0
            while not dispatched and time.monotonic() < deadline:
                time.sleep(0.02)

            listening_texts = [t for st, t in overlay_calls if st == "listening"]
            assert listening_texts == ["Listening...", "Hey,", "Hey, buddy"]
            assert dispatched == ["Hey, buddy"]
        finally:
            ctrl.stop()

    def test_alive_tool_ack_is_contextual_and_varied(self):
        import core.brain as brain

        brain._recent_tool_acks.clear()
        seen: list[str] = []
        for _ in range(4):
            phrase = brain._build_alive_tool_ack("open_application", {"app_name": "stremio"})
            assert "Stremio" in phrase
            seen.append(phrase)
        # With 4 templates in the open_application pool, 4 consecutive picks must all differ
        assert len(set(seen)) == 4

        screen_phrase = brain._build_alive_tool_ack("look_at_screen", {})
        assert screen_phrase.endswith(("Sir.", "Boss."))
        assert "Capturing your screen." != screen_phrase

    def test_tts_playback_queue_and_barge_in_stop_on_key_press(self, monkeypatch):
        import config

        played: list[tuple[int, str, bool]] = []
        ctrl = ptt.PushToTalkController(hotkey="`")
        monkeypatch.setattr(config, "DEEPGRAM_API_KEY", "dg-test-key")
        monkeypatch.setattr(config, "PUSH_TO_TALK_TTS_ENABLED", True)
        monkeypatch.setattr(ctrl, "_set_overlay_state", lambda *a, **kw: None)
        monkeypatch.setattr(ctrl, "_set_overlay_voice_level", lambda *a, **kw: None)
        monkeypatch.setattr(ctrl, "_open_mic_stream", lambda s: SimpleNamespace(stop=lambda: None, close=lambda: None))
        monkeypatch.setattr(ctrl, "_stream_deepgram_session", lambda s, k: asyncio.sleep(0))
        monkeypatch.setattr(
            ctrl,
            "_synthesize_and_play_tts",
            lambda epoch, text, is_ack: played.append((epoch, text, is_ack)),
        )
        try:
            ctrl._ensure_worker_threads()
            ctrl.speak_text("[NATIVE_AUDIO_PAYLOAD:foo.wav] **Done!** Brought Stremio back.", is_ack=False)
            deadline = time.monotonic() + 1.5
            while not played and time.monotonic() < deadline:
                time.sleep(0.02)
            assert len(played) == 1
            assert played[0][1] == "Done! Brought Stremio back."
            assert played[0][2] is False

            # Pressing hotkey immediately bumps tts_epoch and sets abort flag for barge-in
            prev_epoch = ctrl._tts_epoch
            ctrl.on_key_press()
            assert ctrl._tts_epoch > prev_epoch
            assert ctrl._tts_abort.is_set() is True
            # Speaking is suppressed while hotkey is held
            ctrl.speak_text("Should not speak while holding", is_ack=True)
            assert len(played) == 1
        finally:
            ctrl.stop()

    def test_default_brain_dispatch_speaks_ack_and_short_reply(self, monkeypatch):
        import core.brain as brain

        spoken: list[tuple[str, bool]] = []
        ctrl = ptt.PushToTalkController(hotkey="`")
        monkeypatch.setattr(ctrl, "speak_text", lambda txt, is_ack=False: spoken.append((txt, is_ack)))

        def _fake_process_user_input(user_text, status_callback=None):
            assert user_text == "Open Stremio"
            if status_callback:
                status_callback("Bringing Stremio into view, Boss.")
            return "First sentence done. Second sentence confirms it. Third sentence is extra."

        monkeypatch.setattr(brain, "process_user_input", _fake_process_user_input)
        try:
            ctrl._default_brain_dispatch("Open Stremio")
            assert spoken[0] == ("Bringing Stremio into view, Boss.", True)
            assert spoken[1] == ("First sentence done. Second sentence confirms it.", False)
        finally:
            ctrl.stop()

    def test_ptt_tts_controller_flag_mutes_spoken_output_when_disabled(self, monkeypatch):
        import config

        played: list[tuple[int, str, bool]] = []
        ctrl = ptt.PushToTalkController(hotkey="`")
        monkeypatch.setattr(config, "DEEPGRAM_API_KEY", "dg-test-key")
        monkeypatch.setattr(config, "PUSH_TO_TALK_TTS_ENABLED", False)
        monkeypatch.setattr(
            ctrl,
            "_synthesize_and_play_tts",
            lambda epoch, text, is_ack: played.append((epoch, text, is_ack)),
        )
        try:
            ctrl._ensure_worker_threads()
            ctrl.speak_text("Bringing Stremio into view, Boss.", is_ack=True)
            ctrl.speak_text("Brought Stremio back.", is_ack=False)
            time.sleep(0.08)
            assert played == []
            assert config._is_enabled(False, default=True) is False
            assert config._is_enabled("false", default=True) is False
        finally:
            ctrl.stop()
