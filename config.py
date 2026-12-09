import os
import threading
import telebot
import chromadb
import yaml

# ============================================================================
# SELF-CONFIG LOADER — self_config.yaml is the single source of truth for
# paths, identity, contacts, intended integrations, and tunable knobs. This
# file is per-install (gitignored); self_config.example.yaml is the public
# template. Credentials do NOT live here — see the SECRETS loader below.
# Exposed verbatim to the LLM via the get_my_config introspection tool, so
# nothing secret may ever be added to this file.
# ============================================================================
SELF_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "self_config.yaml")


def _load_self_config() -> dict:
    """Load self_config.yaml; fall back to {} on any error so import never fails."""
    try:
        with open(SELF_CONFIG_PATH, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if not isinstance(data, dict):
            print(f"[Aster Config] WARNING: self_config.yaml root is not a mapping. Using defaults.")
            return {}
        return data
    except FileNotFoundError:
        print(f"[Aster Config] WARNING: self_config.yaml not found at {SELF_CONFIG_PATH}. Using defaults.")
        return {}
    except Exception as e:
        print(f"[Aster Config] WARNING: failed to read self_config.yaml ({e}). Using defaults.")
        return {}


SELF_CONFIG: dict = _load_self_config()


def _cfg(*path, default=None):
    """Walk SELF_CONFIG by dotted-path (e.g. _cfg('memory', 'fact_collection'))."""
    node = SELF_CONFIG
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return node


# ============================================================================
# SECRETS LOADER — secrets.yaml holds every credential (Spotify/Telegram/
# Discord/LiveKit/Firecrawl). Per-install, gitignored; secrets.example.yaml
# is the public template. Never read by get_my_config — this loader is
# intentionally separate from SELF_CONFIG/_cfg so credentials can never leak
# through that introspection tool. Missing file or missing keys fall back to
# blank/zero, which every integration below treats as "not configured" and
# disables gracefully rather than crashing.
# ============================================================================
SECRETS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "secrets.yaml")


def _load_secrets() -> dict:
    """Load secrets.yaml; fall back to {} on any error so import never fails."""
    try:
        with open(SECRETS_PATH, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if not isinstance(data, dict):
            print(f"[Aster Config] WARNING: secrets.yaml root is not a mapping. Using defaults.")
            return {}
        return data
    except FileNotFoundError:
        print(f"[Aster Config] NOTE: secrets.yaml not found. Copy secrets.example.yaml to secrets.yaml "
              f"(or run first_run_setup.py) to enable Spotify/Telegram/Discord/LiveKit/Firecrawl. "
              f"Continuing with those integrations disabled.")
        return {}
    except Exception as e:
        print(f"[Aster Config] WARNING: failed to read secrets.yaml ({e}). Using defaults.")
        return {}


SECRETS: dict = _load_secrets()


def _secret(*path, default=None):
    """Walk SECRETS by dotted-path (e.g. _secret('spotify', 'client_id'))."""
    node = SECRETS
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return node


# Initiative level natural-language → integer mapping (used at boot).
_INITIATIVE_NAME_TO_INT = {"silent": 0, "low": 1, "medium": 2, "high": 3}

# ============================================================================
# SPOTIFY CLIENT
# ============================================================================
# Redirect URI defaults to :8081 (not :8080) to avoid colliding with
# PolyStrata's port during the local OAuth callback. If you've already
# registered a Spotify app on :8080, set redirect_uri explicitly in
# secrets.yaml to match — it must be an exact match on Spotify's dashboard.
SPOTIPY_CLIENT_ID = _secret("spotify", "client_id", default="")
SPOTIPY_CLIENT_SECRET = _secret("spotify", "client_secret", default="")
SPOTIPY_REDIRECT_URI = _secret("spotify", "redirect_uri", default="http://127.0.0.1:8081")

try:
    import spotipy
    from spotipy.oauth2 import SpotifyOAuth

    if SPOTIPY_CLIENT_ID and SPOTIPY_CLIENT_SECRET:
        sp = spotipy.Spotify(
            auth_manager=SpotifyOAuth(
                client_id=SPOTIPY_CLIENT_ID,
                client_secret=SPOTIPY_CLIENT_SECRET,
                redirect_uri=SPOTIPY_REDIRECT_URI,
                scope="user-read-playback-state,user-modify-playback-state,playlist-read-private,user-library-read",
            )
        )
        SPOTIFY_AVAILABLE = True
    else:
        sp = None
        SPOTIFY_AVAILABLE = False
except ImportError:
    sp = None
    SPOTIFY_AVAILABLE = False

# ============================================================================
# TELEGRAM BOT
# ============================================================================
TELEGRAM_BOT_TOKEN = _secret("telegram", "bot_token", default="")
AUTHORIZED_CHAT_ID = int(_secret("telegram", "authorized_chat_id", default=0) or 0)

try:
    if TELEGRAM_BOT_TOKEN:
        bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN, threaded=True)
        TELEGRAM_AVAILABLE = True
    else:
        bot = None
        TELEGRAM_AVAILABLE = False
except Exception:
    bot = None
    TELEGRAM_AVAILABLE = False

# ============================================================================
# FIRECRAWL
# ============================================================================
FIRECRAWL_API_KEY = _secret("firecrawl", "api_key", default="")

# ============================================================================
# THREADING & GLOBAL STATE
# ============================================================================
brain_lock = threading.Lock()
SHUTDOWN_REQUESTED = False
OS_SHUTDOWN_DELAY = 0
STOP_REQUESTED = False       # Set by /stop — checked between tool rounds to abort the current run
DIAGNOSTICS_MODE = False     # Set by /diagnostics on|off — forwards stdout to Telegram

# Console debug logging — mirrors terminal stdout/stderr to Aster_Vault/console-logs/ when true
DEBUG_MODE = bool(_cfg("runtime", "debug", default=_cfg("debug", default=False)))
CONSOLE_DEBUG_LOG_ENABLED = DEBUG_MODE

# ============================================================================
# MODEL CONFIGURATION — PolyStrata (Strata) OpenAI-compatible client
# ============================================================================

# Model name sent as the `model=` parameter to PolyStrata (server ignores it
# when only one model is loaded, but the field is required by the OpenAI schema).
MODEL_NAME = "Qwen3.6-35B-A3B-UD-IQ4_XS"

# Context window ceiling — matches PolyStrata's 128k context (131072).
N_CTX = int(_cfg("runtime", "context_window", default=131072))

# Utterance coalescing debounce — how long to wait after a VAD segment ends
# before sending to the brain. Rapid mid-sentence pauses within this window
# are merged into one turn. Raise if fragmentation persists; lower for faster response.
UTTERANCE_DEBOUNCE = float(_cfg("settings", "utterance_debounce", default=0.6))

# Kokoro TTS playback speed multiplier (1.0 = natural). Applied at both synthesis
# call sites (tools/audio.py, local_tts.py).
VOICE_SPEED = float(_cfg("settings", "voice_speed", default=1.0))

# Kokoro TTS voice identifier. Can be a built-in voice name (e.g. "af_bella",
# "am_michael") or an absolute path to a custom .pt tensor (e.g. "aster.pt").
# Overridden at runtime by POST /api/voice/select. The custom aster.pt / aster2.pt
# clones take priority in local_tts.py only when this is set to the default.
VOICE_NAME = str(_cfg("settings", "voice_name", default="af_bella"))

# ============================================================================
# VOICE PROVIDERS — which STT/TTS engine the LiveKit CALL path uses.
#   local    = Faster-Whisper (small.en) + Kokoro, fully on-device (default).
#   deepgram = Deepgram Flux cloud (STT flux-general-en; TTS flux-<voice>-en).
# Requires a Deepgram key in secrets.yaml; a missing key silently falls back to
# local (fail-closed) so a half-configured install never crashes. This affects
# LiveKit calls ONLY — Telegram voice notes and the CLI stay on local Whisper.
# See deepgram_tts.py and webrtc_bridge.py. Spec: engine_testing/qa/voice-cloud-swap.md
# ============================================================================
def _resolve_voice_provider(requested, key) -> str:
    """Fail-closed: 'deepgram' only when requested AND a non-blank key exists."""
    if str(requested or "").strip().lower() == "deepgram" and str(key or "").strip():
        return "deepgram"
    return "local"


def _normalize_keyterms(value) -> list:
    """Coerce the yaml keyterms value to a clean list[str].

    A blank/absent/non-list value must never crash ``import config``.
    """
    if value is None or not isinstance(value, (list, tuple, str)):
        value = ["Aster"]
    elif isinstance(value, str):
        value = [value]
    return [str(k) for k in value if str(k).strip()]


def _is_enabled(val, default: bool = False) -> bool:
    """Coerce YAML bool or 'enabled'/'disabled' string to bool."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("true", "1", "yes", "on", "enabled")


VOICE_TRANSPORT = str(_cfg("voice", "transport", default="local_ws")).strip().lower() or "local_ws"
WHISPER_MODEL = str(_cfg("voice", "whisper_model", default="small.en")).strip() or "small.en"
WEBRTC_BRIDGE_ENABLED = _is_enabled(_cfg("daemons", "webrtc_bridge", default=False), default=False)
VOICE_STT_PROVIDER = str(_cfg("voice", "stt_provider", default="local")).lower()
VOICE_TTS_PROVIDER = str(_cfg("voice", "tts_provider", default="local")).lower()
# Strip so a whitespace-only key counts as "not configured" (fail-closed).
DEEPGRAM_API_KEY = str(_secret("deepgram", "api_key", default="") or "").strip()
DEEPGRAM_AVAILABLE = bool(DEEPGRAM_API_KEY)
# Flux STT model (v2 endpoint /v2/listen): flux-general-en (English) or -multi.
DEEPGRAM_STT_MODEL = str(_cfg("voice", "deepgram_stt_model", default="flux-general-en"))
# Keyterms bias recognition toward names/jargon (Deepgram Flux supports this).
DEEPGRAM_STT_KEYTERMS = _normalize_keyterms(_cfg("voice", "deepgram_stt_keyterms", default=["Aster"]))
# Flux TTS model string, format flux-{voice}-{language}; default = Colin (British).
DEEPGRAM_TTS_MODEL = str(_cfg("voice", "deepgram_tts_model", default="flux-colin-en"))
# Resolved providers — the ONLY values webrtc_bridge should read.
STT_PROVIDER = _resolve_voice_provider(VOICE_STT_PROVIDER, DEEPGRAM_API_KEY)
TTS_PROVIDER = _resolve_voice_provider(VOICE_TTS_PROVIDER, DEEPGRAM_API_KEY)
PUSH_TO_TALK_ENABLED = _is_enabled(_cfg("voice", "push_to_talk_enabled", default=True), default=True)
PUSH_TO_TALK_KEY = str(_cfg("voice", "push_to_talk_key", default="`") or "`").strip() or "`"
PUSH_TO_TALK_STT_MODEL = str(_cfg("voice", "push_to_talk_stt_model", default="nova-3") or "nova-3").strip() or "nova-3"
PUSH_TO_TALK_TTS_ENABLED = _is_enabled(_cfg("voice", "push_to_talk_tts_enabled", default=True), default=True)
if not DEEPGRAM_AVAILABLE and "deepgram" in (VOICE_STT_PROVIDER, VOICE_TTS_PROVIDER):
    print(
        "[Aster Voice] WARNING: voice provider set to 'deepgram' but no "
        "deepgram.api_key in secrets.yaml — falling back to local STT/TTS."
    )

# LLM sampling parameters — defaults applied to all main-conversation completions.
# Sub-task calls (screen description, webcam, compaction) override temperature only.
LLM_TEMPERATURE = float(_cfg("settings", "llm_temperature", default=1.0))
LLM_TOP_P       = float(_cfg("settings", "llm_top_p",       default=0.95))
LLM_TOP_K       = int(_cfg("settings",   "llm_top_k",       default=64))

# Sampling for the agentic tool-loop rounds specifically (the hallucinate-vs-call
# decision) — separate from the main knobs above so persona-facing final replies
# are unaffected by any future cooling of tool-decision sampling. Default =
# the main knobs, which is a byte-identical no-op until deliberately changed.
# NOTE: a loop round that happens to produce the final text (e.g. round 0 of a
# pure-chat turn) is sampled with THESE settings, not the main ones — see
# aster-gemma-reliability-campaign skill before changing away from the default.
LLM_TOOL_TEMPERATURE = float(_cfg("settings", "llm_tool_temperature", default=LLM_TEMPERATURE))
LLM_TOOL_TOP_P       = float(_cfg("settings", "llm_tool_top_p",       default=LLM_TOP_P))
LLM_TOOL_TOP_K       = int(_cfg("settings",   "llm_tool_top_k",       default=LLM_TOP_K))

# Max output tokens for ONE agentic tool-loop round. The old implicit cap was
# 1000, which truncated any tool call carrying a large payload (e.g.
# write_local_file with a whole HTML file) mid-JSON — the arguments came back
# invalid and the engine returned HTTP 500 parsing them. 4096 fits a modest
# file; raise for bigger artifacts (longer generation time), lower to cap it.
TOOL_MAX_TOKENS = int(_cfg("runtime", "tool_max_tokens", default=4096))

# ============================================================================
# RELIABILITY CAMPAIGN — instrumentation + mitigations for agent failure
# modes (hallucinated execution, post-tool apathy, degenerate tool loops,
# long-context degradation). See .claude/skills/aster-gemma-reliability-campaign.
# ============================================================================
# Log-only counters for the existing single-retry mitigations plus round/loop
# stats, written to Aster_Vault/reliability_log.jsonl. Changes NO behavior.
RELIABILITY_LOG_ENABLED = bool(_cfg("runtime", "reliability_log_enabled", default=True))

# LoopGuard — blocks/warns on degenerate repeated tool calls within one turn
# (identical-call budget + A-B-A-B ping-pong detection). See core/loop_guard.py.
LOOP_GUARD_ENABLED = bool(_cfg("runtime", "loop_guard_enabled", default=True))

# Tool-output compression — truncates/summarizes oversized tool results before
# they enter conversation history (long-context degradation mitigation).
# See core/output_compression.py.
TOOL_OUTPUT_COMPRESSION = bool(_cfg("runtime", "tool_output_compression", default=True))

# Strip <think>/<thinking> reasoning-scaffold blocks from every completion's
# content before it re-enters history or reaches the user/TTS.
STRIP_THINK_TAGS = bool(_cfg("runtime", "strip_think_tags", default=True))

# Use the engine's /tokenize endpoint to calibrate trim_memory()'s chars-per-
# token ratio instead of the fixed //4 heuristic. Calibration is cached and
# rate-limited (see core/memory.py) — this does NOT add a network call per turn.
EXACT_TOKEN_COUNT = bool(_cfg("runtime", "exact_token_count", default=True))

# Streaming TTS (Level 1) — push Kokoro audio chunks into the LiveKit call as
# each segment is synthesized instead of concatenating the whole reply first.
# Speech starts after the first sentence's audio is ready. See local_tts.py.
TTS_CHUNK_STREAMING = bool(_cfg("runtime", "tts_chunk_streaming", default=True))

# Structured tool results — tools migrated to return a ToolResult(ok, text)
# envelope (core/tool_result.py) get EXACT failure detection in the
# failure-blind-claim guard instead of the FAILED/Error prefix regex. False =
# always use the legacy regex heuristic even for envelope returns (rollback).
STRUCTURED_TOOL_RESULTS = bool(_cfg("runtime", "structured_tool_results", default=True))

# Auto-compact — when the estimated context reaches AUTO_COMPACT_THRESHOLD of
# N_CTX at the start of a turn, run the same summarize-and-replace compaction
# as the manual /compact command (trimming drops facts silently; compaction
# preserves them). The triggering turn pays a one-time summarization delay.
AUTO_COMPACT_ENABLED   = bool(_cfg("runtime", "auto_compact", default=True))
AUTO_COMPACT_THRESHOLD = float(_cfg("runtime", "auto_compact_threshold", default=0.75))

# KV-prefix cache protection (Qwen4 template, 2026-12-08). The Qwen4 chat
# template writes "Reasoning effort is set to <level>." as the FIRST line of
# the prompt, ahead of the ~12k-token tool block. A side call that shares the
# main prefix (messages[0] + tools=ADMIN_TOOLS) but passes enable_thinking=False
# renders "off" there while the main loop renders the server default — the two
# prompts fork at ~token 8 and the engine re-reads the whole prefix on every
# switch (measured: 11 s per locate call + 12-20 s on the next main round).
# True = such calls inherit the server's default effort so the prefix stays
# byte-identical. False = send enable_thinking=False as before (rollback; right
# for engines/templates that place the effort at the end of the prompt).
KV_PREFIX_SAFE_EFFORT = bool(_cfg("runtime", "kv_prefix_safe_effort", default=True))

# In-turn screenshot tombstoning (_prune_in_turn_screenshots). Rewriting an
# earlier message forks the cached prompt at that message, so the engine rolls
# back to a checkpoint before it and re-reads everything after (measured 3.7k
# tokens / 7.7 s). PolyStrata caches encoded images by hash, so older
# screenshots cost only their tokens. False (default) = keep them until the
# end-of-turn purge_media_cache(); True = the old tombstone-every-round path.
PRUNE_IN_TURN_SCREENSHOTS = bool(_cfg("runtime", "prune_in_turn_screenshots", default=False))

# Inline vision — keep desktop control inside the MAIN conversation instead of
# separate vision completions. The engine holds one live conversation, so every
# side call (vision locate, look_at_screen, zoom_and_read) displaced it and the
# next main round re-read everything after the shared prefix (measured 12-38 s
# per round in long sessions). With this on:
#   - smart_click / smart_type accept `point` ([x, y] on a 0-1000 grid, read by
#     the model from the screenshot already in context); UIA is still tried
#     first, the vision locate call only when no point was given;
#   - look_at_screen attaches the screenshot to the main conversation;
#   - zoom_and_read with `box` attaches the native-resolution crop the same way;
#   - open_application attaches a screenshot so the first click already has eyes.
# False = every one of these goes back to its separate vision call.
INLINE_VISION = bool(_cfg("runtime", "inline_vision", default=True))

# When a side call HAS displaced the main conversation, the next main round is
# going to re-read from the shared prefix anyway — so that is a free moment to
# tombstone the turn's older screenshots (keeping the newest) and make that
# re-read shorter. Unlike runtime.prune_in_turn_screenshots it never forks a
# cache that was still valid.
PRUNE_ON_DISPLACEMENT = bool(_cfg("runtime", "prune_on_displacement", default=True))
# File tools backed by the pi coding agent (tools/pi_tools.py). On: the model gets
# pi's read / edit / write / grep / find / ls (run by a Node sidecar that loads only
# pi's tool code) instead of read_local_file / write_local_file / list_directory_tree.
# Needs Node and `npm i -g @earendil-works/pi-coding-agent`; without them read/write/ls
# fall back to the old Python versions. Off: the old three tools are offered again.
PI_FILE_TOOLS = bool(_cfg("files", "pi_tools", default=True))
PI_PACKAGE_DIR = str(_cfg("files", "pi_package_dir", default="") or "")
PI_TOOLS_CWD = str(_cfg("files", "cwd", default="") or "")
PI_READ_DEFAULT_LINES = int(_cfg("files", "read_default_lines", default=300) or 300)

# UIA descriptive-goal matcher (tools/locator_common.descriptive_match). After
# the coverage scorer misses, accept a UIA element when the goal names it as one
# phrase and it covers the goal's target words, and refuse when two separate
# on-screen elements qualify. Measured 2026-12-08: the old scorer alone hit 0 of
# 25 live attempts on Qwen4's long goals. False = coverage scorer only.
UIA_DESCRIPTIVE_MATCH = bool(_cfg("automation", "uia_descriptive_match", default=True))

# Slim vision-locate call: send the grounding request as a standalone one-shot
# (screenshot + instruction only — no persona, no tool schemas, thinking off)
# instead of a call that shares the main prompt prefix. Pairs with an engine
# that parks the displaced main conversation (PolyStrata --conversation-cache-mib).
# The environment variable is a benchmarking override.
SLIM_VISION_LOCATE = bool(_cfg("vision", "slim_locate", default=False))
if os.environ.get("ASTER_SLIM_LOCATE") in ("0", "1"):
    SLIM_VISION_LOCATE = os.environ["ASTER_SLIM_LOCATE"] == "1"


# Screenshot width cap (px) for images sent to the vision model; 0 = full resolution.
# Qwen's encoder tiles internally, so detail above ~1280px is largely discarded anyway --
# capping here cuts the encode cost ~2x with no measured quality loss (2026-09-27).
SCREENSHOT_MAX_WIDTH = int(_cfg("vision", "screenshot_max_width", default=1280))

# Minimum free system RAM (GB) required before Aster launches its own browser.
# Launching Chrome on top of the LLM engine's mmap'd MoE experts has OOM'd this box
# (2026-09-28: 2.1 GB free, commit 41.9/47.5 GB) - fail closed with a readable
# message instead of dying mid-turn.
BROWSER_MIN_FREE_RAM_GB = float(_cfg("automation", "browser_min_free_ram_gb", default=1.5))

# ============================================================================
# AUTOMATION MOTOR (DOM-first perception; see tools/dom.py, core/system1.py)
# ============================================================================
# USE_DOM_MOTOR gates the DOM-first perception motor: web tasks go through the
# attached browser's accessibility tree (Playwright over CDP), Windows tasks
# through a richer UIA shortlist, before the UIA / Qwen vision tracks are consulted.
# Default OFF — promoted only after the stage QA gates pass.
USE_DOM_MOTOR = bool(_cfg("automation", "dom_motor", default=False))

# Port of the Chromium/Edge instance the motor attaches to via
# --remote-debugging-port. Loopback only; opened on demand (open_application
# does it when the motor is enabled). While open, any local process can drive
# the browser, so the owner closes it by closing that browser instance.
# Chrome >=136 ignores the debugging switch on the default profile unless an
# explicit --user-data-dir is passed too — open_application passes the real
# profile, so the browser must be FULLY closed first (profile lock).
BROWSER_CDP_PORT = int(_cfg("automation", "browser_cdp_port", default=9222))

# Send/submit/destructive clicks on web pages: "confirm" refuses the click and
# tells the model to get owner confirmation, then re-call with confirm_send=true;
# "allow" disables the gate. Mirrors the gated-outward-actions rule.
DOM_MOTOR_SEND_POLICY = str(
    _cfg("automation", "dom_motor_send_policy", default="confirm")
).lower()

# Shortlist ceiling — System-1 choice accuracy degrades past ~20 options, so the
# motor never hands a bigger list to the decision step.
DOM_MOTOR_SHORTLIST_K = int(_cfg("automation", "dom_motor_shortlist_k", default=18))

# Minimum score for the motor to auto-act without the System-1 kernel.
DOM_MOTOR_MIN_SCORE = float(_cfg("automation", "dom_motor_min_score", default=0.55))

# If the CDP attach fails because the owner's browser is already running without
# the debug port, the motor can launch its OWN Playwright Chromium instead. This
# is what makes autonomous browsing (browse_web) work regardless of the state of
# the owner's Chrome. Headed by default: headless is more likely to be bot-blocked.
DOM_MOTOR_OWN_BROWSER = bool(_cfg("automation", "own_browser", default=True))
BROWSER_HEADLESS = bool(_cfg("automation", "browser_headless", default=False))
BROWSER_PROFILE_DIR = str(_cfg("automation", "browser_profile_dir", default=os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "Aster_Vault", "browser_profile")))
# Drive the owner's REAL Chrome profile. IMPOSSIBLE since Chrome >=136 (settled
# experimentally 2026-09-26): the debugging port is ignored on the default
# user-data-dir, and any copy/junction of that dir loses the app-bound
# encrypted logins (Chrome purges the cookies — never attempt it). With this
# flag ON, browse_web and the motor fail LOUDLY with the supported alternative
# (one-time login in the dedicated profile, login_once.py) instead of silently
# browsing logged-out. Default OFF.
BROWSER_USE_REAL_PROFILE = bool(_cfg("automation", "use_real_profile", default=False))
# browse_web tool: open a URL (or site+query) and return the page text. Default
# ON (Playwright + bundled Chromium are already installed); set false to hide it.
WEB_BROWSE_ENABLED = bool(_cfg("automation", "web_browse", default=True))

# Human-style site search (the Astra pattern): when on, site+query opens the
# site's HOME page and the model drives the site's own search bar interactively
# (open site -> find the search box -> type -> submit -> read), instead of the
# pre-mapped search URLs in tools/dom.py _SITE_SEARCH. The map stays as the
# rollback path (flag off). Default OFF.
BROWSER_HUMAN_SEARCH = bool(_cfg("automation", "human_search", default=False))

# Stage-3 System-1 decision kernel (core/system1.py). Default OFF: when on, the
# DOM motor asks Laya to pick among ambiguous shortlist candidates and to answer
# neutral-key yes/no state gates; low-margin answers escalate back to the main LLM.
USE_LAYA_KERNEL = bool(_cfg("automation", "laya_kernel", default=False))
LAYA_MODEL_ID = str(_cfg("automation", "laya_model",
                         default="convaiinnovations/laya"))
LAYA_DEVICE = str(_cfg("automation", "laya_device", default="cpu")).lower()
# Top-1 minus top-2 probability margin required to act without escalation.
LAYA_MARGIN_THRESHOLD = float(_cfg("automation", "laya_margin_threshold", default=0.25))
# False (default) unloads the checkpoint when the last caller releases, keeping
# RAM free; true keeps it hot for latency (costs ~1-2 GB RAM, zero VRAM on CPU).
LAYA_KEEP_RESIDENT = bool(_cfg("automation", "laya_keep_resident", default=False))
# Decision log (calibration dataset for Stage 4). JSONL, one verdict per line.
LAYA_LOG_PATH = str(_cfg("automation", "laya_log_path", default=os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "Aster_Vault", "system1_log.jsonl")))

# Discord conversation-ending ("Aster's self-respect") — spec: conversation-ending.md.
# A Laya-bound hostility gate (core.brain._discord_hostility) counts strikes; at
# `strikes_to_mute` Aster ends the conversation (temporary mute ~ `mute_minutes`), and
# while muted an inbound DM gets a code-only countdown (no LLM). See tools/conversations.py.
DISCORD_CONVERSATION_ENABLED = bool(_cfg("discord_conversation", "enabled", default=True))
DISCORD_STRIKES_TO_MUTE = int(_cfg("discord_conversation", "strikes_to_mute", default=3))
DISCORD_STRIKE_WINDOW_MINUTES = float(_cfg("discord_conversation", "strike_window_minutes", default=720))
DISCORD_MUTE_MINUTES = float(_cfg("discord_conversation", "mute_minutes", default=60))
# Laya margin required to count a strike (benchmark §3 in the spec — do not lower blind).
DISCORD_HOSTILITY_MARGIN = float(_cfg("discord_conversation", "hostility_margin", default=0.75))

# ============================================================================
# IDENTITY & CONTACTS
# ============================================================================
OWNER_NAME = str(_cfg("identity", "owner", default="User"))

# Discord friends whose honorific should be "Ma'am"/"Ms." instead of the
# default "Sir"/"Mr." (see core.brain._discord_honorific). Per-install list —
# lives in self_config.yaml under contacts.female_names, empty by default.
DISCORD_FEMALE_NAMES = set(_cfg("contacts", "female_names", default=[]) or [])

# ============================================================================
# WAKE-WORD (openWakeWord)
# ============================================================================
# The voice agent starts asleep and ignores all speech until the wake word is
# detected by openWakeWord — a tiny CPU model, so the GPU/Whisper STT stays
# idle while asleep. Fully offline and free (models auto-download once on the
# first run, then need no internet). After WAKE_INACTIVITY_TIMEOUT seconds of
# silence it re-mutes. Set WAKE_WORD_ENABLED = False to start awake forever.
WAKE_WORD_ENABLED = bool(_cfg("runtime", "wake_word_enabled", default=True))
WAKE_INACTIVITY_TIMEOUT = int(_cfg("runtime", "wake_inactivity_timeout", default=300))

# Wake-word model — either a built-in pretrained name ("hey_jarvis", "alexa",
# "hey_mycroft", "hey_rhasspy") or a path to a custom-trained .onnx file.
# A custom "Hey Aster" model can be trained offline — see ideas.md idea #7.
WAKE_WORD_MODEL = str(_cfg("runtime", "wake_word_model", default="hey_jarvis"))

# Detection threshold 0..1 — higher = fewer false accepts, more misses.
WAKE_WORD_THRESHOLD = float(_cfg("runtime", "wake_word_threshold", default=0.5))

# ============================================================================
# INTERVENTION MODE
# ============================================================================
# A background daemon polls the foreground window; once Mohamed has spent
# INTERVENTION_THRESHOLD seconds continuously on a distracting app, Aster breaks
# in (in persona) to offer to close it. Toggled via /intervention on|off or the
# toggle_intervention_mode tool — starts inactive. Not mutually exclusive with
# Sentry/Gesture (no webcam/GPU use).
INTERVENTION_CHECK_INTERVAL = int(_cfg("intervention", "check_interval", default=30))
INTERVENTION_THRESHOLD      = int(_cfg("intervention", "threshold", default=60))
INTERVENTION_COOLDOWN       = int(_cfg("intervention", "cooldown", default=900))
_qh = _cfg("intervention", "quiet_hours", default=None)
INTERVENTION_QUIET_HOURS    = tuple(_qh) if isinstance(_qh, (list, tuple)) and len(_qh) == 2 else None
_kw = _cfg("intervention", "distraction_keywords", default=None)
DISTRACTION_KEYWORDS = dict(_kw) if isinstance(_kw, dict) else {
    "youtube": "YouTube", "reddit": "Reddit", "twitter": "Twitter",
    "instagram": "Instagram", "tiktok": "TikTok", "twitch": "Twitch",
    "netflix": "Netflix", "facebook": "Facebook", "discord": "Discord", "Stremio": "Stremio - Freedom to Stream",
}

# ============================================================================
# AWARENESS MODE — ambient context daemon + initiative dial (Phase A)
# ============================================================================
# A background daemon polls the screen + webcam every AWARENESS_INTERVAL
# seconds, building a small "current_context" snapshot that is injected into
# the brain at the top of every turn. It also fires occasional proactive
# nudges (specific compliments, environmental observations, context-anchored
# questions) gated by INITIATIVE_LEVEL. See tools/awareness.py.
AWARENESS_INTERVAL          = int(_cfg("awareness", "interval", default=300))
AWARENESS_ACTIVE            = bool(_cfg("daemons", "awareness_mode", default=True))

# PolyStrata health watchdog — daemon pings localhost:8080/health every 30s;
# 3 consecutive failures → Telegram alert, and (when autorestart is on)
# relaunches start.bat in a new console, capped at 2 restarts per rolling hour.
# See tools/health_watchdog.py.
HEALTH_WATCHDOG_ENABLED     = bool(_cfg("daemons", "health_watchdog", default=True))
HEALTH_WATCHDOG_AUTORESTART = bool(_cfg("daemons", "health_watchdog_autorestart", default=True))
AWARENESS_ABSENCE_THRESHOLD = int(_cfg("awareness", "absence_threshold", default=15 * 60))
AWARENESS_ENV_COOLDOWN      = int(_cfg("awareness", "env_cooldown", default=2 * 3600))

# Initiative dial — controls how often Aster speaks unprompted.
# 0=silent, 1=low, 2=medium (default), 3=high.
_init_name = str(_cfg("settings", "initiative_level", default="medium")).strip().lower()
INITIATIVE_LEVEL = _INITIATIVE_NAME_TO_INT.get(_init_name, 2)
# Per-level capability matrix — code shape, not user-tunable; lives here.
INITIATIVE_LEVELS = {
    0: {"unsolicited_max_per_hour": 0, "compliment": False, "env_nudges": False, "context_questions": False, "email_checkin": False},
    1: {"unsolicited_max_per_hour": 1, "compliment": False, "env_nudges": False, "context_questions": True,  "email_checkin": False},
    2: {"unsolicited_max_per_hour": 3, "compliment": True,  "env_nudges": True,  "context_questions": True,  "email_checkin": True},
    3: {"unsolicited_max_per_hour": 6, "compliment": True,  "env_nudges": True,  "context_questions": True,  "email_checkin": True},
}
_iqh = _cfg("awareness", "initiative_quiet_hours", default=None)
INITIATIVE_QUIET_HOURS = tuple(_iqh) if isinstance(_iqh, (list, tuple)) and len(_iqh) == 2 else None

# No longer using OpenAI client — using native REST endpoint at localhost:8080/completion
# This variable is kept for backward compatibility but is no longer used.
llm = None


def load_engine():
    """Verifies the PolyStrata (Strata) engine is reachable at localhost:8080."""
    try:
        import requests
        resp = requests.post(
            "http://localhost:8080/completion",
            json={"prompt": ".", "n_predict": 1, "temperature": 0.1},
            timeout=10,
        )
        if resp.status_code == 200:
            print("[Aster Engine] PolyStrata engine reachable at http://localhost:8080.")
        else:
            print(f"[Aster Engine] WARNING: Server returned status {resp.status_code}")
    except Exception as e:
        print(f"[Aster Engine] WARNING: Server unreachable — {e}")

# ============================================================================
# HYBRID MEMORY SYSTEM: ChromaDB + Markdown Vault
# ============================================================================
VAULT_DIR        = str(_cfg("paths", "vault_dir", default="Aster_Vault"))
MD_FILE          = str(_cfg("memory", "memory_file", default=os.path.join(VAULT_DIR, "memory.md")))
CHROMADB_PATH    = str(_cfg("memory", "chromadb_path", default=os.path.join(VAULT_DIR, "chroma_db")))
FACT_COLLECTION  = str(_cfg("memory", "fact_collection", default="aster_long_term_memory"))
RAG_VAULT_DIR    = str(_cfg("memory", "rag_vault_dir", default=os.path.join(VAULT_DIR, "database")))

# RRF hybrid recall — fuses BM25 (keyword) over memory.md with ChromaDB dense
# retrieval via Reciprocal Rank Fusion. Byte-identical return format to the
# dense-only path; only selection/ordering of recalled facts changes.
HYBRID_RECALL    = bool(_cfg("memory", "hybrid_recall", default=True))
RAG_STALE_DAYS   = int(_cfg("memory", "rag_stale_days", default=90))
COLD_STORAGE_DIR = str(_cfg("paths", "cold_storage_images", default=os.path.join(VAULT_DIR, "images")))
VOICES_DIR       = str(_cfg("paths", "voices_dir", default=os.path.join(VAULT_DIR, "Voices")))
# Known-faces directory (face recognition + sentry enrolment). Capital-V/F to
# match the on-disk Aster_Vault/Faces — the old hardcoded "Aster_vault/faces"
# literals only worked because Windows paths are case-insensitive.
FACES_DIR        = str(_cfg("paths", "faces_dir", default=os.path.join(VAULT_DIR, "Faces")))
DISCORD_CONTACTS_FILE = str(_cfg("paths", "discord_contacts", default=os.path.join(VAULT_DIR, "discord_contacts.json")))
SYSTEM_PROMPTS_DIR = str(_cfg("paths", "system_prompts_dir", default=os.path.join(VAULT_DIR, "System_Prompts")))
PLAYBOOKS_DIR      = os.path.join(VAULT_DIR, "playbooks")
CUSTOM_VOICES_DIR  = str(_cfg("paths", "custom_voices_dir",  default=os.path.join(VAULT_DIR, "TTS-Voices")))
CONVERSATIONS_DIR  = str(_cfg("paths", "conversations_dir",  default=os.path.join(VAULT_DIR, "Conversations")))

# Reliability-campaign instrumentation log (RELIABILITY_LOG_ENABLED above).
RELIABILITY_LOG_PATH       = os.path.join(VAULT_DIR, "reliability_log.jsonl")
CONSOLE_LOGS_DIR           = str(_cfg("paths", "console_logs_dir", default=os.path.join(VAULT_DIR, "console-logs")))

# ============================================================================
# GEMINI FRONTIER MODEL — UI Playbook generation & self-healing
# ============================================================================
# Uses Google Cloud's Gemini Platform API (aiplatform.googleapis.com) by default
# via google-genai Enterprise / Agent Platform API key (gemini.api_key in secrets.yaml).
# Set automation.gemini_platform: false only to fall back to Google AI Studio
# (generativelanguage.googleapis.com).
GEMINI_API_KEY = str(_secret("gemini", "api_key", default="") or "").strip()
GEMINI_PROJECT = str(_secret("gemini", "project", default="") or "").strip()
GEMINI_AVAILABLE = bool(GEMINI_API_KEY)
GEMINI_MODEL = str(_cfg("automation", "gemini_model", default="gemini-4-hydrogen") or "gemini-4-hydrogen").strip()
GEMINI_LOCATION = str(_cfg("automation", "gemini_location", default="global") or "global").strip() or "global"
GEMINI_USE_PLATFORM = _is_enabled(_cfg("automation", "gemini_platform", default=True), default=True)

# ============================================================================
# GOOGLE (GMAIL + CALENDAR) — tiered account access
# ============================================================================
# OAuth client credentials for the combined Gmail + Calendar integration (one
# consent grant covers both APIs' scopes since access_tier is a single shared
# setting). The actual OAuth flow, token caching/refresh, and per-tier scope
# selection live in tools/google_auth.py — this block only reads credentials
# and the tier/feature knobs. GOOGLE_AVAILABLE means "configured", not
# "currently authenticated" (matching SPOTIFY_AVAILABLE's meaning) — token
# validity is checked lazily by tools/google_auth.py at call time.
GOOGLE_CLIENT_ID     = _secret("google", "client_id", default="")
GOOGLE_CLIENT_SECRET = _secret("google", "client_secret", default="")
GOOGLE_AVAILABLE = bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)
GOOGLE_TOKEN_PATH = os.path.join(VAULT_DIR, "google_token.json")

# Access tier: limited (read-only) | partial (modify+send, ask permission
# first) | autonomous (modify+send immediately). Persisted like persona/voice
# via config_writer.set_config_values() — a deliberate standing choice about
# account access, not ephemeral daemon state.
GOOGLE_ACCESS_TIER = str(_cfg("integrations", "google", "access_tier", default="limited")).strip().lower()
if GOOGLE_ACCESS_TIER not in ("limited", "partial", "autonomous"):
    GOOGLE_ACCESS_TIER = "limited"

# Autonomous-tier safety valve: never auto-send to a sender with no prior
# correspondence on record, and cap how many autonomous sends happen per day.
AUTONOMOUS_SEND_DAILY_CAP = int(_cfg("integrations", "google", "autonomous_daily_cap", default=10))

# Proactively nudge the owner to re-authenticate before Google's ~7-day
# Testing-mode refresh token silently lapses (see tools/google_auth.py).
GOOGLE_REAUTH_REMINDER_ENABLED = bool(_cfg("integrations", "google", "reauth_reminder", default=True))

# Ambient "you have N unread emails" check-in (Awareness daemon) — mirrors
# the proactive_checkin (mood check-in) shape/knobs exactly.
EMAIL_CHECKIN_ENABLED   = bool(_cfg("integrations", "google", "email_checkin", "enabled",          default=False))
EMAIL_CHECKIN_THRESHOLD = int(_cfg("integrations",  "google", "email_checkin", "unread_threshold", default=3))
EMAIL_CHECKIN_COOLDOWN  = float(_cfg("integrations","google", "email_checkin", "cooldown_seconds", default=3600))

# ============================================================================
# ACTIVE PERSONA — which system prompt brain.py loads at startup.
# Value is a filename stem (no .md) inside SYSTEM_PROMPTS_DIR.
# Switch personas by changing this one knob (or persona.system_prompt in
# self_config.yaml). Shipped options: "jarvis" (butler), "gogi" (best friend).
# ============================================================================
SYSTEM_PROMPT = str(_cfg("persona", "system_prompt", default="jarvis"))

# ============================================================================
# OVERLAY & HUMANIZED MOTOR (Clicky Integration)
# ============================================================================
OVERLAY_ENABLED = _is_enabled(_cfg("overlay", "enabled", default=True), default=True)
ASSIST_MODE = _is_enabled(_cfg("overlay", "assist_mode", default=False), default=False)
OVERLAY_TOP_ISLAND = _is_enabled(_cfg("overlay", "top_island", default=True), default=True)
OVERLAY_IDLE_HIDE = _is_enabled(_cfg("overlay", "idle_auto_hide", default=False), default=False)
OVERLAY_IDLE_HIDE_SECONDS = float(_cfg("overlay", "idle_hide_seconds", default=15.0))
def _resolve_overlay_visible_in_capture(visible_raw, exclude_raw) -> bool:
    """Resolve whether overlay should be visible in screenshots/screen recordings."""
    if visible_raw is not None and _is_enabled(visible_raw, default=False):
        return True
    if exclude_raw is not None and not _is_enabled(exclude_raw, default=True):
        return True
    return False


OVERLAY_GHOST_CURSOR = _is_enabled(_cfg("overlay", "ghost_cursor", default=True), default=True)
OVERLAY_VISIBLE_IN_CAPTURE = _resolve_overlay_visible_in_capture(
    _cfg("overlay", "visible_in_capture", default=None),
    _cfg("overlay", "exclude_from_capture", default=None),
)
OVERLAY_EXCLUDE_CAPTURE = not OVERLAY_VISIBLE_IN_CAPTURE
OVERLAY_ACCENT_COLOR = str(_cfg("overlay", "accent_color", default="#00F0FF"))
OVERLAY_CHARM_COLOR = str(_cfg("overlay", "charm_color", default="coal")).strip().lower() or "coal"
SMOOTH_MOUSE_ENABLED = _is_enabled(_cfg("overlay", "smooth_mouse", default=True), default=True)
SMOOTH_MOUSE_DURATION = float(_cfg("overlay", "smooth_mouse_duration", default=0.28))
HUMAN_TYPING_ENABLED = _is_enabled(_cfg("overlay", "human_typing", default=True), default=True)
HUMAN_TYPING_MAX_CHARS = int(_cfg("overlay", "human_typing_max_chars", default=80))

if not os.path.exists(VAULT_DIR):
    os.makedirs(VAULT_DIR)
os.makedirs(VOICES_DIR, exist_ok=True)
os.makedirs(SYSTEM_PROMPTS_DIR, exist_ok=True)
os.makedirs(PLAYBOOKS_DIR, exist_ok=True)
os.makedirs(CUSTOM_VOICES_DIR, exist_ok=True)
os.makedirs(CONVERSATIONS_DIR, exist_ok=True)
if DEBUG_MODE:
    os.makedirs(CONSOLE_LOGS_DIR, exist_ok=True)

try:
    chroma_client = chromadb.PersistentClient(path=CHROMADB_PATH)
    memory_collection = chroma_client.get_or_create_collection(name=FACT_COLLECTION)
    MEMORY_AVAILABLE = True
except Exception as e:
    print(f"Memory DB Error: {e}")
    memory_collection = None
    MEMORY_AVAILABLE = False
