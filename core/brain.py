import sys
import os
import re
import json
import difflib
import random
import threading
import time
from collections import deque
from typing import Optional, Any
import requests
import pyautogui
import pyperclip
import config
from core.memory import (memorize_fact, recall_memory, trim_memory, log_raw_turn,
                         estimate_tokens_text, _estimate_tokens as _estimate_msgs_tokens)
from core import instrumentation
from core.loop_guard import LoopGuard
from core.tool_result import ToolResult, tool_fail
from core.output_compression import compress_tool_output, set_summarizer as _set_output_summarizer
from tools.media import (
    get_current_track, pause_spotify, resume_spotify, play_spotify_track,
    play_spotify_playlist, play_liked_songs, skip_spotify_track,
    previous_spotify_track, shuffle_spotify, set_timer, set_alarm,
)
from tools.system import (
    get_current_time, read_local_file, write_local_file, set_system_state,
    set_volume, boss_key, open_application, aster_shutdown_protocol,
    list_directory_tree, list_running_processes,
)
from tools.pi_tools import PI_TOOL_NAMES, run_pi_tool, tool_schemas as _pi_tool_schemas
from tools.vision import (
    capture_webcam_base64, capture_screen_base64, save_image_to_cold_storage,
    re_examine_image, locate_ui_element, locate_ui_element_ex, locate_ui_elements_boxed,
    verify_action_result, invalidate_screen_cache, capture_screen_small_gray, screens_differ,
    zoom_crop_b64,
    hover_ui_element, drag_and_drop_ui_elements, click_at_coordinates, zoom_and_read_region,
)
from tools.uia import get_foreground_window_title, focused_control_type, EDITABLE_CONTROL_TYPES
from tools.assist import highlight_regions
try:
    from tools import overlay
except Exception:
    overlay = None
from tools.discord_api import (
    contact_names, laya_pick_contact, looks_like_contact, resolve_contact,
    resolve_typo, send_discord_message,
)
import tools.conversations as conversations
from tools.memory_manager import (
    get_user_facts,
    save_fact as save_discord_fact,
    sync_unsynced_facts,
)
from tools.rag import research
from tools.audio import generate_kokoro_voice
from tools.notes import save_note, get_notes
from tools.realtime_stream import publish_terminal, publish_sentiment
from tools.sentiment import classify_sentiment
from tools import intervention
from tools import awareness
from tools.self_knowledge import (
    get_my_config, list_my_contacts, list_my_capabilities,
    get_my_status, get_my_memory_stats, describe_my_tool,
)
import tools.google_auth as google_auth
from tools.gmail_tool import (
    summarize_unread_emails, search_emails, read_email,
    archive_email, mark_email_read, label_email, reply_to_email,
)
from tools.google_calendar import (
    list_upcoming_events, create_calendar_event, update_calendar_event, respond_to_invite,
)
from tools.playbooks import (
    get_ui_playbook, get_active_playbook_hint, record_playbook_outcome,
)

# Reasoning-scaffold stripping (hygiene item, reliability campaign). Paired
# <think>/<thinking> blocks only — an unterminated leading tag is left intact
# rather than silently eating the rest of the response.
_THINK_RE = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>\s*", re.DOTALL | re.IGNORECASE)
_THINK_LEAD_UNCLOSED_RE = re.compile(r"^\s*<think(?:ing)?>", re.IGNORECASE)


def _strip_think_tags(text: str) -> str:
    if not text:
        return text
    stripped = _THINK_RE.sub("", text)
    if stripped == text and _THINK_LEAD_UNCLOSED_RE.match(text):
        print("[Aster Internal: unterminated <think> tag detected — left intact, not stripped]")
    return stripped


# ============================================================================
# NATIVE LLM REST ADAPTER — OpenAI-format chat completions with mmproj vision
# ============================================================================
# Persistent HTTP session for PolyStrata. A fresh `requests.post()` opens a NEW
# TCP connection to the engine every call, and on this engine a new connection
# costs ~2-3 s (measured) vs ~0.6 s over a reused one — i.e. the connection setup
# alone dominated every turn. One pooled Session reuses the connection.
_LLM_SESSION = requests.Session()


# True once any completion OTHER than the admin main loop's has been sent since
# the last main-loop request: the engine's single live conversation is no longer
# the main one, so the next main round re-reads from the shared prefix regardless.
_side_call_since_main = False


def _execute_llm_completion(messages: list[dict], temperature: float = None, n_predict: int = 1000, top_p: float = None, top_k: int = None, tools: list[dict] | None = None, enable_thinking: bool | None = None, chat_template_kwargs: dict | None = None, main_conversation: bool = False) -> dict:
    """Sends messages in OpenAI chat format to PolyStrata /v1/chat/completions.

    Returns the full choices[0]["message"] dict (keys: role, content, tool_calls).
    Callers that only need text do: (response_msg.get("content") or "").strip()
    Callers that need tool calls inspect: response_msg.get("tool_calls")

    Pass tools=ADMIN_TOOLS (or any subset) to enable native function calling.

    temperature/top_p/top_k default to None so they are resolved from config.*
    at call time (not import time). Callers that pass an explicit value (e.g.
    vision tasks using temperature=0.2) are unaffected.
    """
    global _side_call_since_main
    _side_call_since_main = not main_conversation
    if temperature is None:
        temperature = config.LLM_TEMPERATURE
    if top_p is None:
        top_p = config.LLM_TOP_P
    if top_k is None:
        top_k = config.LLM_TOP_K
    print(f'[PIPELINE DEBUG] _execute_llm_completion called with {len(messages)} messages, last message role={messages[-1]["role"]}, content type={type(messages[-1]["content"]).__name__}, has_list={isinstance(messages[-1]["content"], list)}')

    payload = {
        "model": "local",
        "messages": messages,
        "temperature": temperature,
        "top_p": top_p,
        "top_k": top_k,
        "max_tokens": n_predict,
        "stream": False,
    }
    if tools is not None:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    extra_template_kwargs = dict(chat_template_kwargs or {})
    # A prefix-sharing side call (tools passed) must render the same reasoning
    # effort as the main loop, or the Qwen4 template forks the prompt at its
    # first line and the whole KV prefix is re-read (config.KV_PREFIX_SAFE_EFFORT).
    if (enable_thinking is False and tools is not None
            and getattr(config, "KV_PREFIX_SAFE_EFFORT", True)):
        enable_thinking = None
    if enable_thinking is not None:
        extra_template_kwargs["enable_thinking"] = enable_thinking
    if extra_template_kwargs:
        payload["chat_template_kwargs"] = extra_template_kwargs

    # --- Diagnostic payload printer (gated: OFF unless /diagnostics on) ---
    _t_dbg0 = time.monotonic()
    if config.DIAGNOSTICS_MODE:
        try:
            import copy
            debug_payload = copy.deepcopy(payload)
            for msg in debug_payload.get("messages", []):
                content = msg.get("content")
                if isinstance(content, list):
                    for item in content:
                        if isinstance(item, dict) and item.get("type") == "image_url":
                            url = item.get("image_url", {}).get("url", "")
                            if len(url) > 60:
                                item["image_url"]["url"] = url[:40] + "... [TRUNCATED FOR LOGS]"
            print("\n=== [ASTER DEBUG: CHAT COMPLETIONS PAYLOAD] ===")
            print(json.dumps(debug_payload, indent=2))
            print("==================================================\n")
        except Exception:
            pass
    _t_dbg1 = time.monotonic()

    try:
        response = _LLM_SESSION.post("http://localhost:8080/v1/chat/completions", json=payload, timeout=120)
        try:
            # ASCII-sanitized: the body can carry arbitrary Unicode (emoji, "♡", CJK)
            # that the Windows console codepage cannot encode — an unguarded print
            # raises UnicodeEncodeError and kills the turn.
            _dbg_body = response.text[:500].encode("ascii", "replace").decode("ascii")
            print(f'[HTTP DEBUG] status={response.status_code} body[:500]={_dbg_body}')
        except Exception:
            pass
        response.raise_for_status()
        result = response.json()
        _t_req1 = time.monotonic()
        print(f"[Aster Perf] LLM round: payload-print={(_t_dbg1 - _t_dbg0) * 1000:.0f}ms | "
              f"request+gen={(_t_req1 - _t_dbg1) * 1000:.0f}ms")
        msg = result["choices"][0]["message"]
        # Surface the stop reason so the tool loop can tell "done" from "cut off
        # by max_tokens" (finish_reason == "length"). A truncated tool call has
        # unusable arguments and must never be executed or re-fed to the engine.
        try:
            msg["_finish_reason"] = result["choices"][0].get("finish_reason")
        except Exception:
            pass
        if msg.get("content") is not None:
            msg["content"] = msg["content"].strip()
            if config.STRIP_THINK_TAGS:
                msg["content"] = _strip_think_tags(msg["content"])
        return msg
    except requests.exceptions.Timeout:
        raise Exception("Chat API Error: Request timed out after 120s")
    except requests.exceptions.ConnectionError:
        raise Exception("Chat API Error: Could not connect to PolyStrata at localhost:8080")
    except Exception as e:
        raise Exception(f"Chat API Error: {e}")


# Register a prefix-preserving summarizer for the 'research' tool's
# output-compression policy (core/output_compression.py). Because the froggeric
# chat template renders `tools` and `messages[0]` (system prompt) at the top of
# the prompt, calling _execute_llm_completion without ADMIN_TOOLS and messages[0]
# would wipe the engine's ~13k-token prompt prefix cache on the next round!
def _prefix_preserving_summarizer(messages: list[dict], temperature: float = 0.2, n_predict: int = 300) -> dict:
    full_msgs = list(messages or [])
    if globals().get("messages") and (not full_msgs or full_msgs[0].get("role") != "system"):
        full_msgs = [globals()["messages"][0]] + full_msgs
    return _execute_llm_completion(
        messages=full_msgs,
        temperature=temperature,
        n_predict=n_predict,
        tools=globals().get("ADMIN_TOOLS"),
    )


_set_output_summarizer(_prefix_preserving_summarizer)


_CUTOFF_REFUSAL_RE = re.compile(
    r"knowledge\s+(base\s+)?(?:is\s+)?(?:restricted|cutoff|cut.off|limited)|"
    r"prior\s+to\s+(mid.)?20(2[012]|1\d)|"
    r"not\s+(?:yet\s+)?(?:widely\s+)?(?:documented|available|published|released)\b|"
    r"(?:my|the)\s+(?:training\s+)?(?:data|knowledge|information)\s+(?:does\s+not|doesn'?t|is\s+not)\s+(?:include|cover|have|extend)|"
    r"(?:unavailable|inaccessible)\s+in\s+(?:my|the)\s+(?:current\s+)?(?:dataset|knowledge|database)|"
    r"cannot\s+(?:confirm|verify|provide)\s+(?:this|that|any|the)?\s*(?:information|data|specs?)\b|"
    # Added 2026-09-28 after the live refusal slipped through both nets:
    # "I cannot provide that information as my knowledge is not current enough..."
    r"not\s+(?:current|up.to.date|updated|recent)\s+enough|"
    r"(?:my|the)\s+(?:training\s+)?(?:data|knowledge|information)\s+(?:is|isn'?t|was)\s+(?:not\s+)?(?:current|up.to.date|updated|recent|outdated)|"
    r"(?:training\s+)?(?:data|knowledge)\s+(?:only\s+)?(?:goes|extends|reaches|stretches)\s+(?:up\s+)?(?:to|through)|"
    r"doesn'?t\s+go\s+(?:quite\s+)?that\s+far|"
    r"my\s+(?:research|lookup)\s+(?:turned\s+up|found|shows?|revealed)\s+(?:nothing|no\s+specific)",
    re.IGNORECASE,
)


# Added 2026-09-28: the model told the owner "I'm afraid I cannot directly execute a
# web search. I can only access information from my training data." — a flat denial of
# a capability the tools DO provide (research / browse_web). Nothing detected it.
_CAPABILITY_DENIAL_RE = re.compile(
    r"(?:i\s+)?(?:can'?t|cannot|can\s+not|am\s+unable\s+to|don'?t\s+have)\s+"
    r"(?:directly\s+|actually\s+|currently\s+)?"
    r"(?:execute|perform|run|do|access|use|browse|search)\s+"
    r"(?:a\s+|the\s+|any\s+)?(?:web\s+search|internet|online|web|browser|live\s+web|external\s+sites?)|"
    r"(?:i\s+)?(?:don'?t|do\s+not)\s+have\s+(?:access\s+to\s+)?(?:the\s+)?(?:internet|web|live\s+web|a\s+browser)|"
    r"(?:i\s+)?(?:can\s+only|am\s+limited\s+to)\s+(?:access|use)\s+(?:information\s+)?(?:from\s+)?(?:my\s+)?(?:training\s+data|training|knowledge\s+base)|"
    r"(?:i'?m|i\s+am)\s+afraid\s+i\s+cannot\s+(?:directly\s+)?(?:execute|perform|access)|"
    r"i\s+do\s+not\s+have\s+the\s+ability\s+to\s+(?:search|browse|access\s+the\s+web)",
    re.IGNORECASE,
)


def _claims_knowledge_cutoff(response_text: str, research_executed: bool = False) -> bool:
    """Detect when the model refuses to answer by citing its knowledge cutoff.

    Returns True if the response contains a cutoff-refusal pattern, indicating
    The model gave up on a question instead of calling the research tool first.
    If `research` or `browse_web` already executed this turn, reporting that live
    lookup found nothing is honest reporting, not an uncalled cutoff refusal.
    """
    if research_executed:
        return False
    return bool(_CUTOFF_REFUSAL_RE.search(response_text or ""))


def _denies_capability(response_text: str) -> bool:
    """Detect a flat denial of a capability Aster's tools provide (web search,
    browsing, the screen, the webcam...). Such denials are always wrong — the
    correct move is a tool call — and they poison later turns, which imitate
    the denial. Returns True when the reply claims it cannot do these things."""
    return bool(_CAPABILITY_DENIAL_RE.search(response_text or ""))


def _claims_tool_execution(
    user_text: str,
    response_text: str,
    message: dict = None,
    tools_executed: bool = False,
) -> bool:
    """Detect when the model claims to have executed a tool without actually calling one.

    Returns True if the user's request clearly requires a tool AND the model's
    response claims to have performed that action without an actual tool call.

    Pass message=<completion message dict> when using native tool calling so
    the function can short-circuit when tool_calls is already populated.
    Pass tools_executed=True when a tool already ran in an earlier round of
    the current turn so post-execution confirmation text is not flagged.
    """
    if not response_text or tools_executed:
        return False

    # Native path: if tool_calls is present the model already called the tool — not a hallucination
    if message is not None and message.get("tool_calls"):
        return False

    # Signal: User asked for a specific action, model claimed execution
    action_checks = [
        # Spotify — explicit context keywords
        (r"\bplay\b.*\bon\s+spotify\b", r"\b(?:playing|played|queued|hitting\s*play|starting|initiating)\b"),
        (r"\bplay\b.*\b(?:the\s+)?(?:song|track|music)\b", r"\b(?:playing|played|queued|hitting|initiating)\b"),
        # Spotify — bare "Play <title>" with no spotify/song/track keyword
        (r"^play\b", r"(?:\b(?:initiating|starting)\s+(?:the\s+)?playback\b|\bi\s+(?:shall|will)(?:\s+now)?\s+play\b)"),
        # Screen
        (r"\bwhat'?s\s+on\s+(?:my|the)\s+screen\b", r"\b(?:grabbing|parsing|taking|screenshot|captured)\b"),
        (r"\btake\s+(?:a\s+)?screenshot\b", r"\b(?:grabbing|parsing|taking|captured)\b"),
        # Timer / Alarm
        (r"\bremind\s+me\b", r"\b(?:setting|timer|reminder|remind)\b"),
        (r"\bset\s+(?:a\s+)?timer\b", r"\b(?:setting|timer)\b"),
        (r"\bset\s+(?:an?\s+)?alarm\b", r"\b(?:setting|alarm)\b"),
        # App launching
        (r"\bopen\s+\w+\b", r"\b(?:launching|opening|starting|launched|opened)\b"),
        # Research / live web — the model narrates a search ("I'll search...",
        # "my research turned up...") without emitting a tool call. Added 2026-09-28:
        # the live turn said "I'll search for information about this meeting" with 0
        # tool calls and nothing caught it.
        (
            r"\b(?:who|what|when|where|which|did|does|do|is|are|was|were|how|why|"
            r"latest|news|current|search|research|look\s+up|find\s+out)\b",
            r"\b(?:let\s+me|i'?ll|i\s+will|i'?m\s+going\s+to|i\s+am\s+going\s+to|"
            r"allow\s+me\s+to)\s+(?:go\s+ahead\s+and\s+)?"
            r"(?:search|look\s+(?:it|this|that|them)?\s*up|research|check|find\s+(?:out|that|this))\b"
            r"|\bmy\s+research\s+(?:turned\s+up|found|shows?|revealed)\b"
            r"|\bi'?ll\s+search\b|\bsearching\s+(?:now|for)\b",
        ),
    ]

    user_lower = (user_text or "").lower()
    resp_lower = response_text.lower()

    for user_pat, resp_pat in action_checks:
        if re.search(user_pat, user_lower) and re.search(resp_pat, resp_lower):
            return True

    return False


# Tool results signalling a failed action start with "FAILED" (Spotify tools)
# or "Error" (generic execute_tool wrapping). Matched case-insensitively at the
# start of the result so ordinary prose mentioning "error" doesn't trip it.
_TOOL_FAILURE_RE = re.compile(r"\s*(?:FAILED|Error)\b", re.IGNORECASE)

_FAILURE_ACK_RE = re.compile(
    r"\b(?:fail(?:ed|ure|ing)?|error|unable|couldn'?t|could\s+not|can'?t|cannot|"
    r"wasn'?t\s+able|not\s+(?:able|working|running|open|responding)|"
    r"didn'?t\s+(?:work|go\s+through)|(?:seems?|appears?)\s+(?:to\s+be\s+)?closed|"
    r"no\s+active|offline|refus\w*|issue|problem|trouble|apolog\w*|unfortunately|"
    r"confirm\w*|proceed\w*|approv\w*|authori[sz]\w*|blocked|afraid)\b|"
    r"\b(?:shall|should|would\s+you\s+like\s+me\s+to|do\s+you\s+want\s+me\s+to)\s+i?\b",
    re.IGNORECASE,
)

_SAFETY_GATE_RE = re.compile(
    r"\[(?:REFUSED|CONFIRM\s+REQUIRED|PENDING\s+APPROVAL)\b|\bFAILED\s*[—-]\s*BLOCKED\b",
    re.IGNORECASE,
)


def _tool_result_is_safety_gate(tool_result) -> bool:
    """True when a tool refused execution solely to await owner confirmation."""
    text = tool_result.get("text", "") if isinstance(tool_result, dict) else str(tool_result)
    return bool(_SAFETY_GATE_RE.search(text or ""))


def _tool_result_failed(tool_result) -> bool:
    """True when a tool's return value indicates the action did not happen."""
    text = tool_result.get("text", "") if isinstance(tool_result, dict) else str(tool_result)
    return bool(_TOOL_FAILURE_RE.match(text))


def _acknowledges_failure(response_text: str) -> bool:
    """True when the model's reply admits something went wrong.

    Used to catch the opposite of a hallucinated call: a tool genuinely ran,
    FAILED, and the model is about to report success anyway.
    """
    return bool(_FAILURE_ACK_RE.search(response_text or ""))


def _extract_native_tool_call(message: dict) -> tuple[dict | None, str]:
    """Read tool_calls[0] from a native OpenAI-format completion message.

    Returns (payload_dict, content_str).
    payload_dict includes "tool_call_id" for constructing the role:tool reply.
    """
    tc_list = message.get("tool_calls") or []
    content = (message.get("content") or "").strip()
    if not tc_list:
        return None, content
    tc = tc_list[0]
    raw_args = tc["function"].get("arguments", "{}")
    try:
        args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
    except json.JSONDecodeError:
        return {
            "name": "", "arguments": {}, "error": "json_decode_error",
            "json_error": True, "tool_call_id": tc.get("id", ""),
        }, content
    if not isinstance(args, dict):
        args = {}
    return {
        "name": tc["function"]["name"], "arguments": args,
        "error": None, "tool_call_id": tc.get("id", ""),
    }, content


def _extract_all_native_tool_calls(message: dict) -> list[dict]:
    """Read all tool_calls from a native completion message.

    Used by evaluate_and_memorize for multi-fact extraction in one pass.
    """
    results = []
    for tc in (message.get("tool_calls") or []):
        raw_args = tc["function"].get("arguments", "{}")
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        except json.JSONDecodeError:
            print(f"[Aster Internal: _extract_all_native_tool_calls skipped bad JSON in {tc['function']['name']}]")
            continue
        if not isinstance(args, dict):
            args = {}
        results.append({
            "name": tc["function"]["name"], "arguments": args,
            "tool_call_id": tc.get("id", ""),
        })
    return results


# ============================================================================
# TOKEN MONITOR
# ============================================================================
def check_context_health():
    """Returns an estimated token count (calibrated against /tokenize when
    config.EXACT_TOKEN_COUNT is on — see core.memory.estimate_tokens_text —
    else the fixed ~4 chars/token heuristic)."""
    try:
        combined = " ".join(
            "".join(
                p.get("text", "") if isinstance(p, dict) else str(p)
                for p in (m.get("content") if isinstance(m.get("content"), list) else [m.get("content", "")])
            )
            for m in messages
        )
        max_tokens = config.N_CTX
        est_tokens = estimate_tokens_text(combined, budget=max_tokens)
        percentage = round((est_tokens / max_tokens) * 100, 2)
        return f"Current Context Load: ~{est_tokens}/{max_tokens} tokens ({percentage}% capacity)."
    except Exception as e:
        return f"Failed to check context health: {e}"


# ============================================================================
# TOOL SCHEMAS (JSON for OpenAI-compatible function calling)
# ============================================================================
ADMIN_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_current_time",
            "description": "Returns the current local system time in YYYY-MM-DD HH:MM:SS format.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_local_file",
            "description": "Reads the contents of a local file and returns its text content. IMPORTANT: If you are not sure of the exact file path, call list_directory_tree FIRST to locate the file, then call read_local_file with the correct path.",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "The absolute or relative path to the file to read.",
                    }
                },
                "required": ["file_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_local_file",
            "description": "Writes content to a local file, creating it if it does not exist.",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "The absolute or relative path to the file to write.",
                    },
                    "content": {
                        "type": "string",
                        "description": "The text content to write to the file.",
                    },
                },
                "required": ["file_path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_system_state",
            "description": "Controls system power states: shutdown, restart, sleep, or lock the computer.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "The power action: 'shutdown', 'restart', 'sleep', or 'lock'.",
                    }
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_volume",
            "description": "Sets the system master volume to a percentage (0-100), or mutes/unmutes the system. Use this whenever the user asks to mute, unmute, silence, or adjust volume.",
            "parameters": {
                "type": "object",
                "properties": {
                    "level_percentage": {
                        "type": "integer",
                        "description": "Volume level from 0 to 100.",
                    },
                    "mute": {
                        "type": "boolean",
                        "description": "If true, toggles mute instead of setting level.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "boss_key",
            "description": "Minimizes all windows and shows the desktop immediately.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_application",
            "description": "Opens a specified application on the computer. Can also perform media controls after opening.",
            "parameters": {
                "type": "object",
                "properties": {
                    "app_name": {
                        "type": "string",
                        "description": "Name of the application to open (e.g., 'spotify', 'slack', 'msedge', 'notepad').",
                    },
                    "action": {
                        "type": "string",
                        "description": "Optional action after opening: 'play', 'pause', 'next', 'previous', 'volume_up', 'volume_down', 'mute'.",
                    },
                },
                "required": ["app_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_current_track",
            "description": "Returns the current playing song on Spotify with artist name.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pause_spotify",
            "description": "Pauses the current Spotify playback.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "resume_spotify",
            "description": "Resumes Spotify playback.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_spotify_track",
            "description": "Searches Spotify for a track and plays it. Auto-launches the Spotify app if it is not running. On success the result says 'Playing <track> by <artist>'; a result starting with FAILED means NOTHING is playing — never tell the user a song is playing unless the result confirms it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search query for the track (e.g., 'Bohemian Rhapsody Queen').",
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_spotify_playlist",
            "description": "Plays one of the user's Spotify playlists by name. Auto-launches the Spotify app if needed; a result starting with FAILED means nothing is playing.",
            "parameters": {
                "type": "object",
                "properties": {
                    "playlist_name": {
                        "type": "string",
                        "description": "The name of the playlist to play (e.g., 'Jhin', 'Chill Vibes').",
                    }
                },
                "required": ["playlist_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_liked_songs",
            "description": "Plays the user's liked/saved songs on Spotify. Auto-launches the Spotify app if needed; a result starting with FAILED means nothing is playing.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "skip_spotify_track",
            "description": "Skips to the next track on Spotify.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "previous_spotify_track",
            "description": "Goes back to the previous track on Spotify.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "shuffle_spotify",
            "description": "Enables or disables shuffle mode on Spotify.",
            "parameters": {
                "type": "object",
                "properties": {
                    "state": {
                        "type": "boolean",
                        "description": "True to enable shuffle, false to disable.",
                    }
                },
                "required": ["state"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_timer",
            "description": (
                "Sets a background timer that fires a native notification when the duration elapses. "
                "Use this for any timer, countdown, or reminder request ('remind me in X minutes', "
                "'alert me in X hours', etc.). "
                "Accepts any combination of time units — supply whichever fields are natural: "
                "minutes=5.5, or minutes=5 and seconds=30, or hours=1, or a plain duration string "
                "like '1 hour 30 minutes'. All unit fields are additive."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "hours": {
                        "type": "number",
                        "description": "Hours component (e.g. 1 for one hour).",
                    },
                    "minutes": {
                        "type": "number",
                        "description": "Minutes component (decimals allowed, e.g. 5.5 for 5m 30s).",
                    },
                    "seconds": {
                        "type": "number",
                        "description": "Seconds component (e.g. 30). Use alongside minutes for sub-minute precision.",
                    },
                    "duration": {
                        "type": "string",
                        "description": "Natural-language duration string, e.g. '5 minutes 30 seconds' or '1h 30m'. Used instead of the numeric fields.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Label shown when the timer fires (e.g. 'Take medication').",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_alarm",
            "description": "Sets an alarm for a specific time of day (e.g. '7:30 AM' or '14:00'). Fires a native Windows notification when the time arrives.",
            "parameters": {
                "type": "object",
                "properties": {
                    "time_str": {
                        "type": "string",
                        "description": "The target time as a string, e.g. '7:30 AM', '9:00 PM', or '14:00'.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Label shown when the alarm fires (e.g. 'Wake up', 'Meeting').",
                    },
                },
                "required": ["time_str"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memorize_fact",
            "description": "Saves an important fact about the user, their preferences, or a project to long-term memory. Use this whenever the user tells you something worth remembering.",
            "parameters": {
                "type": "object",
                "properties": {
                    "fact": {
                        "type": "string",
                        "description": "The fact or piece of information to store permanently.",
                    }
                },
                "required": ["fact"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recall_memory",
            "description": "Searches long-term memory for relevant context about the user, their preferences, or past projects. Use this before answering questions about the user's history or preferences.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "The topic or question to search memory for.",
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "aster_shutdown_protocol",
            "description": "Initiates a safe shutdown. CRITICAL: NEVER execute this tool unless the user EXPLICITLY commands you to 'shutdown', 'turn off', or 'go to sleep'. Do not use this as a fallback if you are confused.",
            "parameters": {
                "type": "object",
                "properties": {
                    "shutdown_os": {
                        "type": "boolean",
                        "description": "If true, also schedules a Windows OS shutdown. If false, only terminates the Aster script.",
                    },
                    "delay_minutes": {
                        "type": "integer",
                        "description": "Minutes to delay the OS shutdown. Only used if shutdown_os is true. Default is 0 for immediate.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_context_health",
            "description": "Returns the current estimated token usage and percentage of the context window. Use this when the user asks about memory, token usage, or context capacity.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "look_at_screen",
            "description": "Captures a screenshot of the user's current display and analyzes it visually. Use this tool whenever the user asks you to look at their screen, check what application is open, or read a visible error message.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    # [ARCHIVED/DISABLED OUTBOUND BOT RELAY]
    # send_discord_message is commented out in favor of Desktop GUI Automation (Option B).
    # All outbound Discord messaging is handled visually via open_application('discord'),
    # press_key('ctrl+k'), smart_type, and press_key('enter').
    # {
    #     "type": "function",
    #     "function": {
    #         "name": "send_discord_message",
    #         "description": "Sends a direct message to a known Discord contact name using the official Discord REST API and bot token. DO NOT USE when the owner asks to 'open discord' or use GUI automation — for desktop app requests, use open_application('discord'), smart_click, and press_key. An exact contact name sends immediately; a nickname or fuzzy name is resolved by the local kernel and MUST be confirmed with confirm=true (the first call returns a CONFIRM REQUIRED note and sends nothing).",
    #         "parameters": {
    #             "type": "object",
    #             "properties": {
    #                 "target_name": {
    #                     "type": "string",
    #                     "description": "The contact name from the Discord address book, e.g. 'alex' or 'sam'. A nickname or description is allowed but then requires confirm=true.",
    #                 },
    #                 "message": {
    #                     "type": "string",
    #                     "description": "The DM content to send.",
    #                 },
    #                 "confirm": {
    #                     "type": "boolean",
    #                     "description": "Set true ONLY after the owner has confirmed a fuzzy/nickname target. Ignored for an exact contact name.",
    #                 }
    #             },
    #             "required": ["target_name", "message"],
    #         },
    #     },
    # },
    {
        "type": "function",
        "function": {
            "name": "remember_pronoun",
            "description": "Store a person's pronouns (and therefore how to address them). Use it when someone tells you their pronouns, or when the owner does.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "The person's name.",
                    },
                    "pronoun": {
                        "type": "string",
                        "description": "he, she, or they (he/him, she/her, they/them all work).",
                    },
                },
                "required": ["name", "pronoun"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "toggle_gesture_mode",
            "description": "Turns hand gesture control on or off. Use when the user asks to enable/disable gesture mode, gesture control, or hand control. Mutually exclusive with Sentry — enabling gesture mode disables Sentry automatically.",
            "parameters": {
                "type": "object",
                "properties": {
                    "state": {
                        "type": "boolean",
                        "description": "True to turn Gesture Mode ON, False to turn it OFF."
                    }
                },
                "required": ["state"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "toggle_sentry_mode",
            "description": "Turns the webcam Sentry Mode on or off. Use this when the user asks to activate or deactivate sentry mode or security.",
            "parameters": {
                "type": "object",
                "properties": {
                    "state": {
                        "type": "boolean",
                        "description": "True to turn Sentry Mode ON, False to turn it OFF."
                    }
                },
                "required": ["state"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "toggle_awareness_mode",
            "description": "Turns Awareness Mode on or off. When ON, Aster polls the screen and webcam every few minutes, builds an ambient context snapshot, and can fire proactive nudges (compliments on return from absence, lighting suggestions). Disable to stop all ambient polling and unsolicited speech.",
            "parameters": {
                "type": "object",
                "properties": {
                    "state": {
                        "type": "boolean",
                        "description": "True to turn Awareness Mode ON, False to turn it OFF."
                    }
                },
                "required": ["state"]
            }
        },
    },
    {
        "type": "function",
        "function": {
            "name": "toggle_intervention_mode",
            "description": "Turns Intervention Mode on or off. When ON, Aster watches how long the user spends on distracting apps (YouTube, Reddit, etc.) and proactively breaks in once a threshold is crossed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "state": {
                        "type": "boolean",
                        "description": "True to turn Intervention Mode ON, False to turn it OFF."
                    }
                },
                "required": ["state"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "close_distraction_window",
            "description": "Closes the distracting window that Intervention Mode most recently flagged. Use this when the user agrees to your offer to close it (e.g. 'yes, close it').",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "snooze_intervention",
            "description": "Snoozes Intervention Mode for a number of minutes. Use this when the user pushes back on an intervention (e.g. 'give me 10 more minutes').",
            "parameters": {
                "type": "object",
                "properties": {
                    "minutes": {
                        "type": "integer",
                        "description": "How many minutes to snooze interventions for."
                    }
                },
                "required": ["minutes"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "set_initiative",
            "description": "Adjusts how often Aster speaks unprompted (proactive remarks, environment nudges, return-from-absence compliments). Use this when the user asks for less or more initiative (e.g. 'less initiative tonight', 'be more proactive', 'tone it down', 'silent mode').",
            "parameters": {
                "type": "object",
                "properties": {
                    "level": {
                        "description": "An integer 0-3 (0=silent, 1=low, 2=medium, 3=high) OR a short natural-language phrase like 'less initiative', 'more initiative', 'silent', 'max initiative'."
                    }
                },
                "required": ["level"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_my_config",
            "description": "Returns Aster's own configuration settings. Use when the user asks about your settings, version, what model you are running, what integrations are enabled, or any aspect of your configuration. Pass section name (identity, runtime, integrations, daemons, memory, settings, paths, intervention, awareness) or 'all' for full config.",
            "parameters": {
                "type": "object",
                "properties": {
                    "section": {"type": "string", "description": "Config section name or 'all'."}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_my_contacts",
            "description": "Lists Aster's known contacts across messaging platforms. Use when the user asks who you can message, who is in your contacts, or who you know on Discord/Telegram. Pass platform name or 'all'.",
            "parameters": {
                "type": "object",
                "properties": {
                    "platform": {"type": "string", "description": "discord | telegram | all"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_my_capabilities",
            "description": "Returns a structured list of Aster's capabilities across vision, audio, memory, PC control, integrations, and modes. Use when the user asks what you can do, what your abilities are, or what you have access to.",
            "parameters": {"type": "object", "properties": {}, "required": []}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_discord_incidents",
            "description": "Looks up the permanent record of Discord friends who were hostile or disrespectful to you — how many times you had to end a conversation (mute) and what was said. Use when the owner asks what happened with someone on Discord, or whether a friend has been rude before.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "The friend's name. Leave empty to list everyone with a record."}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_my_status",
            "description": "Returns Aster's current LIVE runtime state — uptime, which daemons are actually active right now, VRAM/RAM usage, integration availability, personality mode, current initiative level. Use when the user asks how you are doing, what is running, or what your current state is.",
            "parameters": {"type": "object", "properties": {}, "required": []}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_my_memory_stats",
            "description": "Returns statistics about Aster's memory: ChromaDB fact count, memory.md size and line count, RAG vault document count. Use when the user asks how much you remember, how many facts you have stored, or about your memory.",
            "parameters": {"type": "object", "properties": {}, "required": []}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "describe_my_tool",
            "description": "Returns the full schema and description of any tool in Aster's arsenal. Use when the user asks how a specific tool works, what parameters it takes, or what it does.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tool_name": {"type": "string", "description": "The exact tool name to introspect (e.g. 'smart_click', 'play_spotify_track')."}
                },
                "required": ["tool_name"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "research",
            "description": "Looks up factual knowledge, OR reads one specific web page. Uses live web search (Firecrawl) for current events and Wikipedia for encyclopedic topics — never guess from training data. To read a page the user linked, pass the full URL as the topic: this reads it through the web API with NO browser and NO RAM cost, so it works even when the browser is unavailable.",
            "parameters": {
                "type": "object",
                "properties": { "topic": { "type": "string", "description": "The specific entity or concept to look up ('RTX 5060', 'Newton's laws of motion') — NOT a comparison or question — OR a full URL (https://...) to read that exact page. For comparisons, call this tool once per item." } },
                "required": ["topic"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "browse_web",
            "description": (
                "LOW PRIORITY — Background web reader/scraper only. Opens an isolated, headless/sandboxed "
                "page to extract and return page text for passive research when the owner asks for real-time "
                "web content (prices, news, documentation, or domain status checks). "
                "STRICT RULE: NEVER use browse_web when the owner asks to 'open', 'launch', 'navigate', "
                "'go to', 'search', or drive Chrome or YouTube on their desktop screen — use desktop GUI tools "
                "(open_application('chrome'), smart_click, smart_type, press_key) in their real browser window. "
                "NEVER switch to browse_web mid-task during an active desktop GUI interaction. "
                "Provide a url, OR site + optional query (e.g. {site: 'wikipedia', query: 'Quantum'})."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Full URL to open (optional)."},
                    "site": {"type": "string", "description": "Site to search, e.g. 'amazon.eg', 'wikipedia', 'linkedin', 'youtube' (optional)."},
                    "query": {"type": "string", "description": "Search query within the site (optional)."},
                    "max_chars": {"type": "integer", "description": "Max characters of page text to return (default 6000)."}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "generate_kokoro_voice",
            "description": "Generates spoken audio using Kokoro TTS. ONLY call this when the user's message explicitly contains words like 'speak', 'say out loud', 'voice note', 'audio', or 'read aloud'. NEVER call this to narrate completed actions, confirm tool results, or as a routine response — plain text is always the default output.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "The exact spoken text to synthesize. Keep it brief and conversational."
                    }
                },
                "required": ["text"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_directory_tree",
            "description": "Returns the full directory tree of the Aster workspace showing all folders and files. Use this BEFORE read_local_file when you are unsure of a file's exact path, or when the user asks you to find or locate a file.",
            "parameters": {"type": "object", "properties": {}, "required": []}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_running_processes",
            "description": "Returns the top 25 running processes on the system sorted by resource usage. Shows PID, name, CPU%, memory (MB), status, and user. Use when the user asks about running processes, system performance, or what is consuming resources.",
            "parameters": {
                "type": "object",
                "properties": {
                    "sort_by": {
                        "type": "string",
                        "description": "Sort processes by 'memory' (default) or 'cpu'."
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "sync_discord_memories",
            "description": "Absorbs unsynced Discord staged memories into the Admin vector database and marks those staged records as synced.",
            "parameters": {"type": "object", "properties": {}, "required": []}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "look_through_webcam",
            "description": "Captures a frame from the system webcam. Use this to see who is in the room, check your physical surroundings, or answer questions about what the user is holding/doing on camera.",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "A specific question about what you need to look for in the webcam frame (e.g., 'How many fingers am I holding up?', 'What is in the background?')."
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "watch_screen",
            "description": "Starts a background daemon that checks the user's screen every 10 seconds for a specific text/word. It will alert the user via Telegram when the text appears.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_text": {
                        "type": "string",
                        "description": "The exact text or word to look for, e.g., '100%', 'Success', or 'Completed'."
                    }
                },
                "required": ["target_text"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "re_examine_image",
            "description": "Re-examines a previously archived image from cold storage to answer a specific follow-up question. Use this when you need new visual details from an image that has been flushed from active memory. The file path is in your Visual Memory tombstone.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filepath": {
                        "type": "string",
                        "description": "The local file path of the archived image (from the Visual Memory tombstone)."
                    },
                    "specific_question": {
                        "type": "string",
                        "description": "The specific question about the image, e.g., 'What color is the car?' or 'Read the text on the sign.'"
                    }
                },
                "required": ["filepath", "specific_question"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "smart_click",
            "description": (
                "Clicks a UI element on screen. In Assist Mode (config.ASSIST_MODE is True), "
                "smart_click automatically glides the Jarvis Cyan Ghost Cursor to the target and highlights "
                "it on the user's screen without touching the physical mouse or clicking. "
                "Pass a natural language description of the element to click or point to. "
                "Works on buttons, links, menu items, icons, input fields, and checkboxes. "
                "Call smart_click directly when asked to click, open, point to, or interact with a known button, icon, or menu item — do NOT call look_at_screen first. "
                "Set clicks=2 for double-clicking desktop icons or files. "
                "Do NOT use for keyboard keys (Enter, Tab, Escape, etc.) — use press_key instead. "
                "The result reports how the element was matched and the foreground window; "
                "a result starting with FAILED means nothing was clicked. "
                "Examples: smart_click(\"File menu\"), smart_click(\"Submit button\"), "
                "smart_click(\"Chrome icon on taskbar\"), smart_click(\"Stremio icon on taskbar\")"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {
                        "type": "string",
                        "description": "Natural language description of what to click"
                    },
                    "point": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": ("Optional [x, y] centre of the target as you see it in the MOST RECENT "
                                        "screenshot in this conversation, on a 0-1000 grid (x left to right, y top to "
                                        "bottom). Pass it whenever a screenshot from this turn is attached and the "
                                        "target is visible in it: the click then needs no separate locate step. "
                                        "Omit it when no screenshot is attached or you cannot see the target.")
                    },
                    "clicks": {
                        "type": "integer",
                        "description": "Number of clicks: 1 for single click (default), 2 for double click (e.g. to open desktop shortcuts or files)."
                    },
                    "button": {
                        "type": "string",
                        "enum": ["left", "right", "middle"],
                        "description": "Mouse button: 'left' (default), 'right' (context menu), or 'middle'."
                    },
                    "confirm_send": {
                        "type": "boolean",
                        "description": ("Set true only after the owner has confirmed a send/submit/"
                                        "destructive web click that was previously BLOCKED by the "
                                        "DOM motor's confirm policy. Ignored for normal clicks.")
                    }
                },
                "required": ["goal"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "smart_type",
            "description": "Locates a text field, clicks it to focus, pastes text, and (when submit=true or press_enter=true) presses Enter all in one round. Prefer smart_type over separate smart_click + type_text + press_key rounds for forms, search bars, and login fields. Works on desktop or on web pages via the DOM motor. Examples: smart_type(\"the search bar\", \"hello world\", press_enter=true), smart_type(\"username field\", \"admin\"). On a web page set submit=true (or press_enter=true) to press Enter and run the search after typing; then read results with browse_web().",
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {
                        "type": "string",
                        "description": "Natural language description of the text field to click (e.g., 'the search bar at the top', 'username input')"
                    },
                    "point": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": ("Optional [x, y] centre of the target as you see it in the MOST RECENT "
                                        "screenshot in this conversation, on a 0-1000 grid (x left to right, y top to "
                                        "bottom). Pass it whenever a screenshot from this turn is attached and the "
                                        "target is visible in it: the click then needs no separate locate step. "
                                        "Omit it when no screenshot is attached or you cannot see the target.")
                    },
                    "text": {
                        "type": "string",
                        "description": "The text to type after clicking the field"
                    },
                    "submit": {
                        "type": "boolean",
                        "description": "Press Enter after typing (submits the form / runs the search).",
                    },
                    "press_enter": {
                        "type": "boolean",
                        "description": "Alias for submit: if true, presses Enter after typing.",
                    },
                    "confirm_send": {
                        "type": "boolean",
                        "description": "Set true if the owner explicitly commanded sending/submitting (e.g. 'tell him X', 'send X', 'submit'), OR after the owner confirms. Search boxes do not need it.",
                    }
                },
                "required": ["goal", "text"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "smart_scroll",
            "description": "Scrolls the mouse wheel up or down. Use this to navigate pages, lists, or any scrollable content. Example: smart_scroll(\"down\", 3), smart_scroll(\"up\", 5)",
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "description": "Direction to scroll: 'up' or 'down'"
                    },
                    "clicks": {
                        "type": "integer",
                        "description": "Number of scroll clicks (default 3). Higher = more scrolling."
                    }
                },
                "required": ["direction"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "mouse_hover",
            "description": "Moves the mouse cursor over a target UI element without clicking. Essential for triggering hover-to-reveal action bars (e.g. Discord message action bars, Gmail email actions, video player controls, drop-down menus). Example: mouse_hover('the message from Ob').",
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {
                        "type": "string",
                        "description": "Natural language description of the element to hover over."
                    }
                },
                "required": ["goal"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "drag_and_drop",
            "description": "Clicks and holds the mouse on a source element, drags smoothly to a target element, and releases. Use for sliders, reordering lists/playlists, moving files into upload zones, or dragging items. Example: drag_and_drop('track #5 in playlist', 'top of playlist').",
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {
                        "type": "string",
                        "description": "Description of the element to grab."
                    },
                    "target": {
                        "type": "string",
                        "description": "Description of the location/element where to drop it."
                    },
                    "duration": {
                        "type": "number",
                        "description": "Drag duration in seconds (default 0.5s for smooth UI recognition)."
                    }
                },
                "required": ["source", "target"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "click_at",
            "description": "Clicks directly at exact logical screen coordinates (x, y) without running locator algorithms. Fast and deterministic for unlabelled canvases, dismiss clicks on neutral background areas, or when coordinates are already known. Example: click_at(500, 300).",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {
                        "type": "integer",
                        "description": "Horizontal logical screen coordinate (0..screen_width)."
                    },
                    "y": {
                        "type": "integer",
                        "description": "Vertical logical screen coordinate (0..screen_height)."
                    },
                    "clicks": {
                        "type": "integer",
                        "description": "Number of clicks: 1 (default) or 2."
                    },
                    "button": {
                        "type": "string",
                        "enum": ["left", "right", "middle"],
                        "description": "Mouse button: 'left' (default), 'right', or 'middle'."
                    }
                },
                "required": ["x", "y"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "zoom_and_read",
            "description": "Extracts an uncompressed, 1:1 native-resolution crop around a specific screen region and performs high-detail visual transcription. Use when text is too small or blurry in the full-screen view (e.g. dense financial tables, tiny timestamps, system tray icons, code editor details). Example: zoom_and_read('the timestamp next to Ob\'s message').",
            "parameters": {
                "type": "object",
                "properties": {
                    "region": {
                        "type": "string",
                        "description": "Description of the specific area or element to inspect at full native resolution."
                    },
                    "box": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": ("Optional [x1, y1, x2, y2] of the region as you see it in the MOST RECENT "
                                        "screenshot in this conversation, on a 0-1000 grid. Pass it whenever a "
                                        "screenshot from this turn is attached: the crop is then returned to you "
                                        "directly with no separate locate step.")
                    }
                },
                "required": ["region"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "press_key",
            "description": (
                "Press a single keyboard key OR a hotkey combination joined with '+'. "
                "Use this for Enter, Tab, Escape, Backspace, Space, arrow keys, function keys, "
                "and app/browser shortcuts like 'ctrl+t', 'ctrl+l', 'ctrl+w', 'ctrl+shift+t', "
                "'ctrl+k', 'ctrl+shift+m', 'alt+left', 'win+a', 'ctrl+shift+esc'. "
                "Do NOT use smart_click for keyboard keys — use press_key. "
                "Examples: press_key('enter'), press_key('tab'), press_key('escape'), "
                "press_key('space'), press_key('f'), press_key('k'), press_key('/'), "
                "press_key('ctrl+t'), press_key('ctrl+l'), press_key('ctrl+shift+m')"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {
                        "type": "string",
                        "description": (
                            "Single key name OR hotkey combination joined with '+' in pyautogui format: "
                            "single keys ('enter', 'tab', 'escape', 'backspace', 'delete', 'space', "
                            "'up', 'down', 'left', 'right', 'home', 'end', 'pageup', 'pagedown', "
                            "'f1'-'f12', 'f', 'k', '/') or combinations ('ctrl+t', 'ctrl+l', 'ctrl+w', "
                            "'ctrl+shift+t', 'ctrl+k', 'ctrl+shift+m', 'alt+left', 'win+a', 'ctrl+shift+esc')."
                        )
                    },
                    "confirm_send": {
                        "type": "boolean",
                        "description": ("Set true if the owner explicitly commanded sending or submitting in their prompt "
                                        "(e.g. 'tell him X', 'send message Y', 'press enter to send'), OR after the owner "
                                        "confirms a confirmation question. Never for ordinary navigation keys."),
                    }
                },
                "required": ["key"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "highlight_on_screen",
            "description": (
                "Assist Mode — visually point something out on screen. Highlights every on-screen "
                "match for the requested item with neon cyan laser boxes and glides the Ghost Cursor "
                "to the primary match on the user's display. Use this whenever the user asks WHERE "
                "something is or to locate/point to elements ('where is X', 'find X on my screen', "
                "'point me to X', 'locate the X icons'). Does NOT physically click anything — "
                "it renders immediately on screen. Never ask permission to highlight — invoke this "
                "tool immediately and inform the user where they are."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {
                        "type": "string",
                        "description": (
                            "Natural-language description of the item to highlight, e.g. "
                            "'Dark Souls 3 icon', 'the Save button', 'Settings'."
                        )
                    }
                },
                "required": ["goal"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "toggle_assist_mode",
            "description": (
                "Turns Assist Mode (Clicky Co-Pilot mode) on or off. When Assist Mode is ON, "
                "Aster NEVER physically clicks the mouse or types on the keyboard — instead, "
                "Aster summons the Jarvis Cyan Ghost Cursor to point at and highlight UI "
                "elements on screen to guide the user visually. When OFF (Drive Mode), Aster "
                "physically moves the mouse, clicks, and types to automate tasks."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "state": {
                        "type": "boolean",
                        "description": (
                            "True to enable Assist Mode (point and highlight only), False "
                            "to return to Drive Mode (autonomous clicking and typing)."
                        )
                    }
                },
                "required": ["state"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_ui_playbook",
            "description": (
                "Retrieves or dynamically learns the step-by-step UI navigation playbook (keyboard "
                "shortcuts, visual landmarks, layout, and traps to avoid) for any desktop application "
                "or website (e.g. 'chrome', 'youtube', 'stremio', 'discord', 'steam', 'epic games', "
                "'riot client', 'league of legends', or any unfamiliar app/site). "
                "If the playbook or task is not cached locally, Aster automatically queries Gemini 4 Hydrogen "
                "to learn and save it. If a UI step failed because the app's UI changed or a popup blocked it, "
                "pass `failed_step` to trigger multimodal self-healing."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "app_or_site": {
                        "type": "string",
                        "description": "Name of the desktop application or website domain (e.g. 'chrome', 'youtube.com', 'stremio', 'league of legends', 'blender')."
                    },
                    "task": {
                        "type": "string",
                        "description": "Optional specific UI task or goal (e.g. 'open new tab', 'search for video', 'queue ARAM match')."
                    },
                    "failed_step": {
                        "type": "string",
                        "description": "Optional description of a UI step that just failed on screen — triggers multimodal self-healing via Gemini 4 Hydrogen using a live screenshot."
                    }
                },
                "required": ["app_or_site"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "type_text",
            "description": (
                "Types text at the current cursor/focus position instantly via clipboard paste. "
                "Use this when the correct field is already focused (e.g., after smart_click on an input). "
                "Much faster than smart_type because it skips the screen-search step. "
                "Examples: type_text(\"Hello world\"), type_text(\"my search query\")"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "The text to type at the current cursor position"
                    },
                    "press_enter": {
                        "type": "boolean",
                        "description": (
                            "If true, presses Enter immediately after typing. "
                            "Essential for quick switchers (ctrl+k), search bars, command prompts, and sending chat messages."
                        ),
                    },
                    "confirm_send": {
                        "type": "boolean",
                        "description": ("Set true ONLY after the owner confirms pasting "
                                        "multi-line text (a newline executes in a terminal)."),
                    }
                },
                "required": ["text"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "save_note",
            "description": "Saves a quick personal note to Aster_Vault/notes.md with a timestamp. Use whenever the user asks you to note, jot down, or remember something that isn't a long-term memory fact — reminders, ideas, one-off to-dos.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "The note text to save."
                    }
                },
                "required": ["text"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_notes",
            "description": "Retrieves all saved notes from Aster_Vault/notes.md. Use when the user asks to see, read, or review their notes.",
            "parameters": {"type": "object", "properties": {}, "required": []}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "summarize_unread_emails",
            "description": "Summarizes unread emails in the user's Gmail primary inbox. Requires Gmail to be connected in the dashboard (any access tier, including Limited).",
            "parameters": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer", "description": "Maximum number of unread emails to summarize. Defaults to 10."}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "search_emails",
            "description": "Searches the user's Gmail using Gmail's own search syntax (e.g. 'from:boss@company.com', 'subject:invoice', 'is:unread'). Returns matching emails with their IDs, which can be passed to read_email or reply_to_email.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "A Gmail search query."}
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "read_email",
            "description": "Reads the full content of one email by its ID (obtained from search_emails or summarize_unread_emails).",
            "parameters": {
                "type": "object",
                "properties": {
                    "email_id": {"type": "string", "description": "The Gmail message ID."}
                },
                "required": ["email_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "archive_email",
            "description": "Archives an email, removing it from the inbox. Requires Partial or Autonomous Gmail access — blocked at Limited.",
            "parameters": {
                "type": "object",
                "properties": {
                    "email_id": {"type": "string", "description": "The Gmail message ID to archive."}
                },
                "required": ["email_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "mark_email_read",
            "description": "Marks an email as read. Requires Partial or Autonomous Gmail access — blocked at Limited.",
            "parameters": {
                "type": "object",
                "properties": {
                    "email_id": {"type": "string", "description": "The Gmail message ID to mark as read."}
                },
                "required": ["email_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "label_email",
            "description": "Applies a Gmail label to an email, creating the label first if it doesn't already exist. Requires Partial or Autonomous Gmail access — blocked at Limited.",
            "parameters": {
                "type": "object",
                "properties": {
                    "email_id": {"type": "string", "description": "The Gmail message ID to label."},
                    "label_name": {"type": "string", "description": "The label name to apply."}
                },
                "required": ["email_id", "label_name"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "reply_to_email",
            "description": "Drafts a reply to an email and, depending on the user's configured Gmail access tier, either sends it immediately or asks for confirmation first. Requires Partial or Autonomous access — blocked at Limited. At Partial, this always creates a draft and waits for the user to reply 'send it' or 'discard'. At Autonomous, it sends immediately unless a safety guardrail trips (no prior correspondence with this sender, or the daily autonomous-send cap is reached), in which case it also falls back to asking. Never tell the user the email was sent unless the tool result confirms it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "email_id": {"type": "string", "description": "The Gmail message ID being replied to."},
                    "body": {"type": "string", "description": "The plain-text reply body."}
                },
                "required": ["email_id", "body"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_upcoming_events",
            "description": "Lists the user's upcoming Google Calendar events.",
            "parameters": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer", "description": "Maximum number of events to list. Defaults to 10."}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "create_calendar_event",
            "description": "Creates a Google Calendar event. Requires Partial or Autonomous access — blocked at Limited. Events with no guests are created immediately. If guests are given, this notifies other people by email, so it follows the same tiered policy as replying to email: Partial always asks for confirmation first, Autonomous sends the invite immediately unless a safety guardrail trips.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "description": "The event title."},
                    "start_iso": {"type": "string", "description": "Start time in ISO 8601 format, e.g. '2026-07-10T15:00:00-07:00'."},
                    "end_iso": {"type": "string", "description": "End time in ISO 8601 format."},
                    "guests": {"type": "array", "items": {"type": "string"}, "description": "Optional list of guest email addresses to invite."},
                    "description": {"type": "string", "description": "Optional event description/notes."}
                },
                "required": ["summary", "start_iso", "end_iso"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "update_calendar_event",
            "description": "Updates an existing Google Calendar event's title, time, or description. Requires Partial or Autonomous access — blocked at Limited. If the event already has guests, changing it notifies them, so it follows the same ask-first-at-Partial / guardrail-at-Autonomous policy as replying to email.",
            "parameters": {
                "type": "object",
                "properties": {
                    "event_id": {"type": "string", "description": "The Calendar event ID (from list_upcoming_events)."},
                    "summary": {"type": "string", "description": "New event title, if changing it."},
                    "start_iso": {"type": "string", "description": "New start time in ISO 8601 format, if changing it."},
                    "end_iso": {"type": "string", "description": "New end time in ISO 8601 format, if changing it."},
                    "description": {"type": "string", "description": "New event description, if changing it."}
                },
                "required": ["event_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "respond_to_invite",
            "description": "Responds to a Google Calendar invite from someone else (accept/decline/tentative). This notifies the event organizer, so it follows the same ask-first-at-Partial / guardrail-at-Autonomous policy as replying to email. Requires Partial or Autonomous access — blocked at Limited.",
            "parameters": {
                "type": "object",
                "properties": {
                    "event_id": {"type": "string", "description": "The Calendar event ID."},
                    "response": {"type": "string", "enum": ["accepted", "declined", "tentative"], "description": "How to respond to the invite."}
                },
                "required": ["event_id", "response"]
            }
        }
    },
]

# pi-backed file tools (tools/pi_tools.py) replace the three basic file tools.
# The old names still dispatch (routed to pi) for anything that calls them directly.
_LEGACY_FILE_TOOLS = {"read_local_file", "write_local_file", "list_directory_tree"}
if getattr(config, "PI_FILE_TOOLS", True):
    ADMIN_TOOLS = [t for t in ADMIN_TOOLS if t["function"]["name"] not in _LEGACY_FILE_TOOLS]
    ADMIN_TOOLS.extend(_pi_tool_schemas())

# Only these tools can hand back a voice note. Any other result that merely CONTAINS
# the tag text (e.g. reading brain.py, whose regexes mention it) is ordinary text —
# treating it as audio ended a live turn with no reply (2026-12-09).
_AUDIO_PAYLOAD_TOOLS = {"generate_kokoro_voice"}


# ============================================================================
# FUZZY DEDUPLICATION GATEKEEPER
# ============================================================================
def is_fact_already_known(new_fact):
    """Reads the permanent memory vault and uses fuzzy string matching to detect duplicates."""
    memory_file_path = os.path.join("Aster_Vault", "memory.md")
    
    if not os.path.exists(memory_file_path):
        return False
        
    try:
        with open(memory_file_path, "r", encoding="utf-8") as f:
            existing_lines = f.readlines()
            
        new_fact_clean = new_fact.strip().lower()
        
        for line in existing_lines:
            line_clean = line.strip().lower()
            if not line_clean:
                continue
                
            # Exact substring match (e.g., "tier 2 investigator" inside a longer sentence)
            if new_fact_clean in line_clean or line_clean in new_fact_clean:
                return True
                
            # Fuzzy match for slight rephrasings (e.g., "Mohamed is a tier 2" vs "Mohamed was a tier 2")
            similarity = difflib.SequenceMatcher(None, new_fact_clean, line_clean).ratio()
            if similarity > 0.85:  # 85% similarity threshold
                return True
                
        return False
    except Exception as e:
        print(f"[Aster Internal: Failed to read memory vault for deduplication: {e}]")
        return False


def sync_discord_memories() -> str:
    """Moves unsynced Discord staging facts into Admin long-term vector memory."""

    def _vector_save(formatted_fact: str) -> str:
        return memorize_fact(formatted_fact, source="discord_sync")

    return sync_unsynced_facts(_vector_save)


def _discord_honorific(sender_name: str) -> str:
    """Respectful address term for a Discord friend (ID 13).

    Resolution lives in `tools.people` — a stored pronoun/honorific first, then the
    `config.DISCORD_FEMALE_NAMES` fallback, then 'Sir'. Falls back to the old inline
    logic if the people store is unavailable, so this can never raise into a reply.
    """
    try:
        from tools.people import honorific_for
        return honorific_for(sender_name)
    except Exception as e:
        print(f"[Aster Internal: people store unavailable for honorific ({e}); using config]")
    lowered = str(sender_name or "").strip().lower()
    if lowered in config.DISCORD_FEMALE_NAMES:
        return "Ma'am"
    return "Sir"


def _discord_relationship(sender_name: str) -> str:
    """How to describe a Discord friend to the model (ID 14).

    Stored relationship, else one Laya guess (saved), else 'friend' — the value that
    used to be hardcoded in the prompt. Never raises into a reply.
    """
    try:
        from tools.people import resolve_relationship
        return resolve_relationship(sender_name) or "friend"
    except Exception as e:
        print(f"[Aster Internal: relationship lookup skipped ({e})]")
        return "friend"


def _inject_outbound_discord_message_into_session(target_name: str, outbound_message: str) -> None:
    """Preserve outbound DMs in friend session history so follow-ups remain coherent."""
    target = str(target_name or "").strip()
    payload = str(outbound_message or "").strip()

    if not target or not payload:
        return

    history = _get_discord_chat_history(target)
    if history and history[0].get("role") == "system":
        history[0]["content"] = DISCORD_CHAT_SYSTEM_PROMPT.format(
            sender_name=target,
            known_facts=get_user_facts(target),
            honorific=_discord_honorific(target),
            owner_name=config.OWNER_NAME,
            tool_docs="",
            relationship=_discord_relationship(target),
        )

    history.append({"role": "assistant", "content": payload})
    history[:] = trim_memory(history)


def _enforce_discord_honorific(sender_name: str, text: str) -> str:
    content = str(text or "")
    if not content:
        return content

    if _discord_honorific(sender_name) != "Ma'am":
        return content

    # Guardrail: female friends should not receive Sir/Mr address terms.
    content = re.sub(r"\b[Ss]ir\b", "Ma'am", content)

    def _replace_mr_name(match: re.Match[str]) -> str:
        return f"Ms. {match.group(1).title()}"

    female_names_pattern = "|".join(re.escape(n) for n in config.DISCORD_FEMALE_NAMES)
    if female_names_pattern:
        content = re.sub(
            rf"\b[Mm]r\.?\s+({female_names_pattern})\b",
            _replace_mr_name,
            content,
            flags=re.IGNORECASE,
        )
    return content


def _stream_preview(value, max_len: int = 220) -> str:
    """Produce a compact log-safe representation for websocket terminal feed."""
    text = str(value if value is not None else "")
    text = re.sub(r"\[NATIVE_[A-Z_]+:.*?\]", "[NATIVE_PAYLOAD]", text, flags=re.DOTALL)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        return text[: max_len - 3] + "..."
    return text


# ============================================================================
# UI GUIDE LOADER — injects per-app navigation knowledge into look_at_screen
# ============================================================================
_UI_GUIDES_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "ui_guides")

_APP_GUIDE_MAP = [
    (["discord"],                               "discord.md"),
    (["whatsapp"],                              "whatsapp.md"),
    (["google chrome", "chrome"],               "chrome.md"),
    (["firefox", "mozilla"],                    "firefox.md"),
    (["spotify"],                               "spotify.md"),
    (["visual studio code", "vscode", "vs code"], "vscode.md"),
    (["file explorer", "windows explorer", "this pc"], "explorer.md"),
    (["notepad"],                               "notepad.md"),
]

def _get_ui_guide(screen_description: str) -> str:
    """Return the UI guide for the active app, or empty string if no guide exists."""
    try:
        hint = get_active_playbook_hint(
            window_title=get_foreground_window_title(),
            screen_description=screen_description or "",
        )
        if hint:
            return hint
    except Exception:
        pass
    if not screen_description:
        return ""
    desc_lower = screen_description.lower()
    for keywords, guide_file in _APP_GUIDE_MAP:
        if any(kw in desc_lower for kw in keywords):
            guide_path = os.path.join(_UI_GUIDES_DIR, guide_file)
            try:
                with open(guide_path, "r", encoding="utf-8") as f:
                    return f.read().strip()
            except FileNotFoundError:
                return ""
    return ""


def _emit_overlay_state(state: str, text: str = "", subtext: str = "", auto_idle_sec: float = 0.0, mood: str = "") -> None:
    """Best-effort helper to update the Top Dynamic Island overlay state and OpenCharm mood."""
    try:
        from tools import overlay as _overlay
        if hasattr(_overlay, "set_island_state"):
            _overlay.set_island_state(state, text=text, subtext=subtext, auto_idle_sec=auto_idle_sec, mood=mood)
    except Exception:
        pass


_recent_tool_acks: deque[str] = deque(maxlen=6)
_recent_tool_acks_lock = threading.Lock()


def _format_target_label(raw: Any, max_len: int = 26) -> str:
    """Return a clean human-spoken target label (e.g. 'stremio' -> 'Stremio')."""
    txt = re.sub(r"\s+", " ", str(raw or "").strip())
    if not txt:
        return ""
    if txt.islower() and len(txt.split()) <= 3:
        txt = " ".join(w.capitalize() for w in txt.split())
    if len(txt) > max_len:
        cut = txt[: max_len].rsplit(" ", 1)[0].strip()
        txt = cut or txt[:max_len].strip()
    return txt


def _build_alive_tool_ack(tool_name: str, tool_args: dict | None = None, user_text: str = "") -> str:
    """Build a lively, non-repeating pre-tool acknowledgment tailored to the active tool & target."""
    args = tool_args or {}
    assist_active = bool(getattr(config, "ASSIST_MODE", False))

    if tool_name == "open_application":
        app_label = _format_target_label(args.get("app_name") or "that app")
        pool = [
            f"Pulling {app_label} up for you now, Sir.",
            f"Bringing {app_label} into view, Boss.",
            f"Opening {app_label} right away, Sir.",
            f"Let me grab {app_label} for you, Boss.",
        ]
    elif tool_name in ("look_at_screen", "zoom_and_read"):
        pool = [
            "Let me take a look at your screen, Sir.",
            "Scanning your display right now, Boss.",
            "Eyes on your screen — give me a moment, Sir.",
            "Checking what's on your screen now, Boss.",
        ]
    elif tool_name == "highlight_on_screen" or (assist_active and tool_name in ("smart_click", "smart_type")):
        pool = [
            "Pointing that out on your screen now, Sir.",
            "Highlighting that for you right away, Boss.",
            "Let me mark that spot with the cursor, Sir.",
            "Locking onto that for you now, Boss.",
        ]
    elif tool_name in ("smart_click", "click_at", "mouse_hover", "drag_and_drop"):
        pool = [
            "Clicking that for you now, Sir.",
            "Taking care of that on screen right now, Boss.",
            "Hitting that for you now, Sir.",
            "On it, Boss — handling that click now.",
        ]
    elif tool_name in ("smart_type", "type_text"):
        pool = [
            "Typing that in for you now, Sir.",
            "Entering that right away, Boss.",
            "Putting that text in now, Sir.",
        ]
    elif tool_name in ("research", "browse_web"):
        topic = _format_target_label(args.get("topic") or args.get("query") or "")
        pool = [
            f"Looking up {topic} right now, Sir." if topic and len(topic) <= 22 else "Pulling up the latest on that for you, Sir.",
            "Checking the web on that right now, Boss.",
            "Looking into that for you now, Sir.",
        ]
    elif tool_name == "send_discord_message":
        pool = [
            "Sending that message over now, Sir.",
            "Passing that along on Discord, Boss.",
        ]
    else:
        pool = [
            "Taking care of that right now, Sir.",
            "Getting right on that, Boss.",
            "Handling that for you now, Sir.",
        ]

    with _recent_tool_acks_lock:
        fresh = [p for p in pool if p not in _recent_tool_acks]
        choice = random.choice(fresh if fresh else pool)
        _recent_tool_acks.append(choice)
    return choice


def _format_response_for_notch(
    text: str,
    max_chars: int = 160,
    max_sentences: int = 2,
) -> tuple[str, float]:
    """Format Aster's final reply to 1-2 crisp sentences for the Dynamic Island & compute hold time."""
    raw = str(text or "").strip()
    if not raw:
        return "", 0.0
    cleaned = re.sub(r"\[NATIVE_AUDIO_PAYLOAD:[^\]]+\]", "", raw)
    cleaned = re.sub(r"```[\s\S]*?```", " [code] ", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)

    lines: list[str] = []
    for line in cleaned.splitlines():
        stripped = re.sub(r"^(?:\s*(?:[-•*]|\d+[.)]))+\s+", "", line).strip()
        if not stripped:
            continue
        if stripped.endswith(":"):
            stripped = stripped[:-1] + "."
        lines.append(stripped)

    cleaned = " ".join(lines) if lines else cleaned
    cleaned = re.sub(r"[*_`~>#]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return "", 0.0

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if s.strip()]
    if max_sentences and max_sentences > 0 and len(sentences) > max_sentences:
        cleaned = " ".join(sentences[:max_sentences]).strip()

    if len(cleaned) > max_chars:
        cut = cleaned[: max_chars - 3].rsplit(" ", 1)[0].strip()
        cleaned = (cut if cut else cleaned[: max_chars - 3].strip()) + "..."
    hold_sec = round(max(4.0, min(8.5, 3.5 + len(cleaned) * 0.03)), 2)
    return cleaned, hold_sec


def _friendly_tool_overlay_label(tool_name: str, args: dict) -> tuple[str, str, str]:
    """Map tool calls to crisp human-readable status texts and OpenCharm moods for the Dynamic Island."""
    args = args or {}
    assist_active = getattr(config, "ASSIST_MODE", False)
    if tool_name == "open_application":
        return ("acting", f"Opening {args.get('app_name', 'app')}...", "focused")
    if tool_name == "smart_click":
        prefix = "Pointing to" if assist_active else "Clicking"
        return ("assist" if assist_active else "acting", f"{prefix} '{str(args.get('goal', ''))[:32]}'", "ask" if assist_active else "focused")
    if tool_name == "smart_type":
        prefix = "Highlighting" if assist_active else "Typing in"
        return ("assist" if assist_active else "acting", f"{prefix} '{str(args.get('goal', ''))[:28]}'", "ask" if assist_active else "focused")
    if tool_name == "type_text":
        return ("acting", f"Typing '{str(args.get('text', ''))[:25]}...'", "focused")
    if tool_name == "press_key":
        return ("acting", f"Pressing {str(args.get('key', '')).upper()}", "focused")
    if tool_name == "highlight_on_screen":
        return ("assist", f"Highlighting '{str(args.get('goal', ''))[:30]}'", "ask")
    if tool_name == "look_at_screen":
        return ("locating", "Inspecting screen...", "curious")
    if tool_name == "zoom_and_read":
        return ("locating", f"Zooming into '{str(args.get('region', ''))[:28]}'", "curious")
    if tool_name in ("research", "browse_web"):
        query = args.get("topic") or args.get("query") or args.get("url") or ""
        return ("thinking", f"Researching '{str(query)[:30]}'", "thinking")
    if tool_name in ("save_personal_fact", "remember_pronoun"):
        return ("noted", "Remembered that", "wink")
    if tool_name == "get_ui_playbook":
        target = args.get("app_or_site") or ""
        return ("thinking", f"Checking playbook '{str(target)[:26]}'", "curious")
    if tool_name == "toggle_assist_mode":
        target_state = _as_bool(args.get("state", False))
        return ("assist" if target_state else "idle", f"{'Enabling' if target_state else 'Disabling'} Assist Mode...", "ask" if target_state else "neutral")
    return ("acting", f"Running {tool_name}...", "focused")


def set_assist_mode(state: bool) -> str:
    """Set Assist Mode state, reliably updating config, overlay badge, and Dynamic Island."""
    state = bool(state)
    config.ASSIST_MODE = state
    try:
        from tools import overlay as _overlay
        _overlay.set_assist_mode_badge(state)
        if state:
            _overlay.set_island_state("idle", "", "", mood="happy")
        else:
            _overlay.set_island_state("idle", "", "", mood="neutral")
            _overlay.clear_highlights()
    except Exception:
        pass
    mode_str = "ENABLED (Co-Pilot: Ghost Cursor pointing & highlighting only; physical mouse/keyboard actions disabled)" if state else "DISABLED (Drive Mode: full physical mouse & keyboard automation active)"
    return f"[Assist Mode: {mode_str}]"


# ============================================================================
# TOOL ROUTING MAP: Maps function names to actual Python callables
# ============================================================================
def _execute_tool_impl(tool_name, arguments):
    if tool_name in PI_TOOL_NAMES:
        return run_pi_tool(tool_name, arguments)
    if getattr(config, "PI_FILE_TOOLS", True) and tool_name in _LEGACY_FILE_TOOLS:
        if tool_name == "read_local_file":
            return run_pi_tool("read", {"path": arguments.get("file_path", "")})
        if tool_name == "write_local_file":
            return run_pi_tool("write", {"path": arguments.get("file_path", ""), "content": arguments.get("content", "")})
        return run_pi_tool("ls", {"path": arguments.get("root_path") or "."})
    if tool_name == "get_current_time":
        return get_current_time()
    elif tool_name == "read_local_file":
        return read_local_file(arguments.get("file_path", ""))
    elif tool_name == "write_local_file":
        return write_local_file(
            arguments.get("file_path", ""), arguments.get("content", "")
        )
    elif tool_name == "set_system_state":
        return set_system_state(arguments.get("action", ""))
    elif tool_name == "set_volume":
        return set_volume(
            arguments.get("level_percentage", 50), _as_bool(arguments.get("mute", False))
        )
    elif tool_name == "boss_key":
        return boss_key()
    elif tool_name == "open_application":
        _oa_result = open_application(
            arguments.get("app_name", ""), arguments.get("action", None)
        )
        # Inline vision: attach the screen the app opened to, so the model's next
        # click can use what it sees instead of a separate vision locate call.
        if (getattr(config, "INLINE_VISION", True) and arguments.get("action") in (None, "", "open")
                and isinstance(_oa_result, str) and not _tool_result_failed(_oa_result)):
            return _attach_action_screenshot(_oa_result, action="open_application")
        return _oa_result
    elif tool_name == "get_current_track":
        return get_current_track()
    elif tool_name == "pause_spotify":
        return pause_spotify()
    elif tool_name == "resume_spotify":
        return resume_spotify()
    elif tool_name == "play_spotify_track":
        return play_spotify_track(arguments.get("query", ""))
    elif tool_name == "play_spotify_playlist":
        return play_spotify_playlist(arguments.get("playlist_name", ""))
    elif tool_name == "play_liked_songs":
        return play_liked_songs()
    elif tool_name == "skip_spotify_track":
        return skip_spotify_track()
    elif tool_name == "previous_spotify_track":
        return previous_spotify_track()
    elif tool_name == "shuffle_spotify":
        return shuffle_spotify(_as_bool(arguments.get("state", True)))
    elif tool_name == "set_timer":
        return set_timer(
            minutes=arguments.get("minutes"),
            seconds=arguments.get("seconds"),
            hours=arguments.get("hours"),
            duration=arguments.get("duration"),
            reason=arguments.get("reason", "Timer"),
        )
    elif tool_name == "set_alarm":
        return set_alarm(arguments.get("time_str", ""), arguments.get("reason", "Alarm"))
    elif tool_name == "memorize_fact":
        fact_to_save = arguments.get("fact", "")
        
        # Check the permanent vault before writing to ChromaDB
        if is_fact_already_known(fact_to_save):
            print(f"\n[Aster Internal: Blocked duplicate memory write: '{fact_to_save}']")
            return "[Memory Confirmed: This fact is already securely recorded in your long-term memory vault.]"
            
        # If it's a completely new fact, proceed with the actual database write
        # (the Laya write gate runs inside memorize_fact, covering every writer)
        return memorize_fact(fact_to_save, source="tool")
    elif tool_name == "remember_pronoun":
        # ID 13: persist a person's pronouns so we address them correctly from now on.
        from tools.people import normalize_pronoun, set_person
        _p_name = str(arguments.get("name", "")).strip()
        _raw = str(arguments.get("pronoun", "")).strip()
        if not _p_name or not _raw:
            return tool_fail("FAILED — remember_pronoun needs both a name and a pronoun.")
        _p = normalize_pronoun(_raw)
        if not _p:
            return tool_fail(f"FAILED — '{_raw}' is not a pronoun I can store. "
                             f"Use he, she, or they.")
        set_person(_p_name, pronoun=_p,
                   gender={"he": "male", "she": "female"}.get(_p, "unknown"),
                   source="owner", asked=True)
        return f"[System Note: {_p_name}'s pronouns are saved as '{_p}'. Use them from now on.]"
    elif tool_name == "recall_memory":
        return recall_memory(arguments.get("query", ""))
    elif tool_name == "aster_shutdown_protocol":
        return aster_shutdown_protocol(
            _as_bool(arguments.get("shutdown_os", False)),
            arguments.get("delay_minutes", 0)
        )
    elif tool_name == "check_context_health":
        return check_context_health()
    elif tool_name == "look_at_screen":
        # Backward integration (Step 2): always capture actual screen pixels for
        # look_at_screen instead of returning a flat UIA control list via Laya ID 2.
        if getattr(config, "INLINE_VISION", True):
            # Attach the screenshot to the MAIN conversation and let the main
            # model read it — no separate vision completion, so the conversation
            # is not displaced and nothing is described twice.
            _inline = _attach_action_screenshot(
                "[Current screen attached — read it directly from the image. "
                "Internal navigation data: answer what was asked, do not narrate the whole screen.]",
                action="look_at_screen")
            if isinstance(_inline, dict):
                return _inline
            return "Error: Could not capture screen."
        b64 = capture_screen_base64()
        if not b64:
            return "Error: Could not capture screen."
        screen_msgs = [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                {"type": "text", "text": (
                    "What app/window is currently in focus? "
                    "List the key visible UI elements: buttons, text labels, input fields, list items, window title. "
                    "Be specific and terse — this is navigation data. "
                    "Do NOT call any tools — reply with plain text only."
                )}
            ]
        }]
        if messages and isinstance(messages[0], dict) and messages[0].get("role") == "system":
            screen_msgs.insert(0, messages[0])
        desc = (_execute_llm_completion(messages=screen_msgs, tools=ADMIN_TOOLS, temperature=0.1, n_predict=1500, enable_thinking=False).get("content") or "")
        if not desc or not desc.strip():
            # Apathy fallback: retry once at higher temperature
            desc = (_execute_llm_completion(messages=screen_msgs, tools=ADMIN_TOOLS, temperature=0.4, n_predict=1500, enable_thinking=False).get("content") or "")
        if not desc or not desc.strip():
            desc = "[Screen description unavailable — proceed based on task context and visible element names.]"
        ui_guide = _get_ui_guide(desc)
        guide_section = f"\n\n[UI Guide — use this to navigate. Do NOT repeat to user.]\n{ui_guide}" if ui_guide else ""
        return f"[Screen state — internal navigation only, do NOT repeat to user]\n{desc}{guide_section}"
    elif tool_name == "send_discord_message":
        # Outbound bot relay tool is commented out/disabled in favor of Desktop GUI automation (Option B).
        return (
            "Error: send_discord_message (outbound bot relay) is disabled. "
            "Please drive the Discord desktop client on screen using open_application('discord'), "
            "smart_click or press_key('ctrl+k'), smart_type, and press_key('enter')."
        )
        # --- ARCHIVED OUTBOUND IMPLEMENTATION (Uncomment to re-enable) ---
        # target_name = arguments.get("target_name", "")
        # confirm = _as_bool(arguments.get("confirm", False))
        # # QA round 3: CRITICAL — the brain sets `assume_guess` on a non-exact relay, but
        # # this branch never forwarded it, so the tool saw a canonical key, resolved it,
        # # and sent WITHOUT confirmation. Forward it.
        # assume_guess = _as_bool(arguments.get("assume_guess", False))
        # raw_message = arguments.get("message", "").strip()
        # if not raw_message:
        #     return (
        #         "Error: send_discord_message requires a non-empty 'message' argument. "
        #         "Craft a butler-formatted message (with a greeting and attribution to 'the Boss') "
        #         "and call send_discord_message again."
        #     )
        # outbound_message = _enforce_discord_honorific(target_name, raw_message)
        # result = send_discord_message(target_name, outbound_message, confirm=confirm,
        #                               assume_guess=assume_guess)
        # # Mirror into the session ONLY when it was actually delivered — a CONFIRM
        # # REQUIRED note (fuzzy target) means nothing was sent.
        # if isinstance(result, str) and result.startswith("[System Note: Message delivered"):
        #     # QA round 10: the pending confirmation is consumed by a real delivery.
        #     _clear_pending_relay_confirm()
        #     _resolved = resolve_contact(target_name)
        #     _inject_outbound_discord_message_into_session(
        #         _resolved[0] if _resolved else target_name, outbound_message)
        # return result
    elif tool_name == "forward_to_owner":
        return forward_to_owner(
            arguments.get("sender_name", ""),
            arguments.get("message", ""),
        )
    elif tool_name == "save_personal_fact":
        return save_personal_fact(
            arguments.get("sender_name", ""),
            arguments.get("fact", ""),
        )
    elif tool_name == "look_through_webcam":
        result_data, detected_names = capture_webcam_base64()

        # If it returned an error string instead of Base64
        if isinstance(result_data, str) and "Error" in result_data:
            return result_data

        # Keep the facial recognition context intact for the LLM
        faces_context = ""
        if detected_names:
            faces_context = f"[System Note: Facial recognition identified: {', '.join(detected_names)}]\n"
        else:
            faces_context = "[System Note: Facial recognition did not identify any known faces.]\n"

        # Default to a general description if the LLM didn't specify a question
        user_query = arguments.get("question", "Describe everything visible in this webcam frame in detail, including the person, any objects they are holding, and the background.")

        webcam_msgs = [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{result_data}"}},
                {"type": "text", "text": f"{faces_context}{user_query}\nDo NOT call any tools — reply with plain text only."}
            ]
        }]
        if messages and isinstance(messages[0], dict) and messages[0].get("role") == "system":
            webcam_msgs.insert(0, messages[0])

        vision_result = (_execute_llm_completion(messages=webcam_msgs, tools=ADMIN_TOOLS, temperature=0.2, n_predict=1500, enable_thinking=False).get("content") or "")
        return f"[System Note: Webcam captured and analyzed successfully.]\n\nWebcam Analysis:\n{vision_result}"
    elif tool_name == "toggle_gesture_mode":
        import tools.gesture as gesture_mod
        import tools.sentry as sentry
        state = _as_bool(arguments.get("state", True))
        if state:
            sentry.SENTRY_ACTIVE = False  # mutual exclusion
        gesture_mod.GESTURE_ACTIVE = state
        status = "ON" if state else "OFF"
        print(f"\n[Aster Internal: Gesture Mode toggled {status}]")
        return f"[System Note: Gesture Mode is now {status}{'— Sentry auto-disabled.' if state else '.'}]"
    elif tool_name == "toggle_sentry_mode":
        import tools.sentry as sentry
        import tools.gesture as gesture_mod
        state = _as_bool(arguments.get("state", True))
        if state:
            gesture_mod.GESTURE_ACTIVE = False  # mutual exclusion
        sentry.SENTRY_ACTIVE = state
        status = "ON" if state else "OFF"
        print(f"\n[Aster Internal: Sentry Mode toggled {status}]")
        return f"[System Note: Sentry Mode is now {status}.]"
    elif tool_name == "toggle_intervention_mode":
        return intervention.toggle_intervention(_as_bool(arguments.get("state", True)))
    elif tool_name == "close_distraction_window":
        return intervention.close_flagged_window()
    elif tool_name == "snooze_intervention":
        return intervention.snooze(arguments.get("minutes", 10))
    elif tool_name == "toggle_awareness_mode":
        state = _as_bool(arguments.get("state", True))
        import tools.awareness as _aw
        _aw.AWARENESS_ACTIVE = state
        config.AWARENESS_ACTIVE = state
        status = "ON" if state else "OFF"
        print(f"\n[Aster Internal: Awareness Mode toggled {status}]")
        return f"[System Note: Awareness Mode is now {status}.]"
    elif tool_name == "set_initiative":
        return awareness.set_initiative(arguments.get("level", 2))
    elif tool_name == "get_my_config":
        return get_my_config(arguments.get("section", "all"))
    elif tool_name == "list_my_contacts":
        return list_my_contacts(arguments.get("platform", "all"))
    elif tool_name == "list_my_capabilities":
        return list_my_capabilities()
    elif tool_name == "get_discord_incidents":
        import tools.conversations as _conv
        return _conv.incidents(arguments.get("name") or None)
    elif tool_name == "get_my_status":
        return get_my_status()
    elif tool_name == "get_my_memory_stats":
        return get_my_memory_stats()
    elif tool_name == "describe_my_tool":
        return describe_my_tool(arguments.get("tool_name", ""))
    elif tool_name == "research":
        return research(arguments.get("topic", ""))
    elif tool_name == "browse_web":
        import config as _cfg
        if not getattr(_cfg, "WEB_BROWSE_ENABLED", True):
            return "Web browsing is disabled (automation.web_browse: false)."
        from tools.dom import browse
        result = browse(
            url=str(arguments.get("url", "") or ""),
            query=str(arguments.get("query", "") or ""),
            site=str(arguments.get("site", "") or ""),
            max_chars=int(arguments.get("max_chars", 6000) or 6000),
        )
        if not isinstance(result, dict) or not result.get("ok"):
            err = result.get("error") if isinstance(result, dict) else "no result"
            # Browser unavailable (e.g. the low-RAM guard refused the launch) and we
            # have a URL: read it through the Firecrawl API instead — no browser, no RAM.
            _want_url = str(arguments.get("url", "") or "").strip()
            if _want_url:
                try:
                    from tools.rag import scrape_url
                    _scraped = scrape_url(_want_url)
                except Exception as _e:
                    _scraped = None
                    print(f"[Aster Internal: scrape_url fallback error: {_e}]")
                if _scraped:
                    return (f"[Source: Firecrawl | live web] (browser unavailable: {err})\n\n"
                            f"{_scraped}")
            return tool_fail(f"FAILED — could not read the web page: {err}. "
                             f"Nothing was returned; do not guess.")
        status = result.get("status")
        status_txt = f" (HTTP {status})" if status else ""
        warning = result.get("warning")
        warn_txt = f"[WARNING: {warning}]\n" if warning else ""
        header = (f"{warn_txt}[Source: browse_web | {result.get('url', '')}]{status_txt}\n"
                  f"Title: {result.get('title', '')}\n\n")
        if result.get("human_flow"):
            header += (
                "[NEXT STEP: this is the site's HOME page — the search has NOT run yet. "
                "Continue now: smart_type('the search bar', <query>, submit=true), then "
                "browse_web() to read the results. Do NOT report failure after landing.]")
        return header + str(result.get("text", ""))
    elif tool_name == "generate_kokoro_voice":
        return generate_kokoro_voice(arguments.get("text", ""))
    elif tool_name == "list_directory_tree":
        return list_directory_tree()
    elif tool_name == "list_running_processes":
        return list_running_processes(arguments.get("sort_by", "memory"))
    elif tool_name == "sync_discord_memories":
        return sync_discord_memories()
    elif tool_name == "watch_screen":
        from tools.vision import start_screen_watcher
        return start_screen_watcher(arguments.get("target_text", ""))
    elif tool_name == "re_examine_image":
        return re_examine_image(
            arguments.get("filepath", ""),
            arguments.get("specific_question", ""),
        )
    elif tool_name == "smart_click":
        goal = arguments.get("goal", "")
        if not goal:
            return "Error: goal parameter is required."
        _KEY_NAMES = {
            "enter", "return", "tab", "escape", "esc", "backspace", "delete",
            "space", "up", "down", "left", "right", "home", "end",
            "pageup", "pagedown", "shift", "ctrl", "alt", "win",
        }
        if goal.strip().lower() in _KEY_NAMES:
            return f'Error: Use press_key("{goal.lower()}") to press keyboard keys, not smart_click.'
        if config.USE_DOM_MOTOR and not getattr(config, "ASSIST_MODE", False):
            try:
                from tools.dom import web_click
                dom_result = web_click(
                    goal, confirm_send=_as_bool(arguments.get("confirm_send", False))
                )
                if dom_result:
                    return dom_result
            except Exception as e:
                print(f"[DOM] web click path failed: {e}")
        loc = _locate_for_action(goal, arguments)
        if not loc:
            return tool_fail(f'FAILED — could not locate "{goal}" on screen. Nothing was clicked. '
                             f'Try a more specific or differently-worded description, or use look_at_screen first.')
        if getattr(config, "ASSIST_MODE", False):
            box = loc.get("box") or (max(0, loc["x"] - 45), max(0, loc["y"] - 22), 90, 44)
            highlight_item = [{"box": box, "text": goal, "score": loc.get("score", 0.9)}]
            try:
                from tools import overlay as _overlay
                _overlay.show_highlights(highlight_item, duration=6.0, move_ghost=True)
                if hasattr(_overlay, "move_ghost_cursor"):
                    _overlay.move_ghost_cursor(loc["x"], loc["y"], label=goal)
            except Exception:
                try:
                    highlight_regions(highlight_item, duration=6.0)
                except Exception:
                    pass
            return _attach_action_screenshot(
                f"[Assist Mode] Pointed Ghost Cursor and highlighted '{goal}' at ({loc['x']}, {loc['y']}) for the user. "
                f"(Assist Mode is ON — physical clicking is disabled; only pointing and highlighting are allowed. "
                f"State clearly to Mohamed that you have pointed to and highlighted '{goal}' for him on screen. "
                f"Do NOT ask if you should highlight it or click it.)",
                action="smart_click"
            )
        # ID 17 (QA round 3): the send/destructive gate now covers the NATIVE path too.
        # It was enforced only inside the web DOM path, so a native app's Delete / Send /
        # Buy control was clicked silently. Same policy and same `confirm_send` escape
        # hatch as the web path.
        try:
            from tools.dom import _send_policy, is_send_like
            if _send_policy() == "confirm" and not _as_bool(arguments.get("confirm_send")):
                if is_send_like({"role": loc.get("source", ""),
                                 "name": loc.get("text", ""), "text": loc.get("text", "")}):
                    return tool_fail(
                        f'FAILED — BLOCKED — "{goal}" looks like a send/destructive action. '
                        f'Nothing was clicked. Confirm with the owner, then re-call '
                        f'smart_click with confirm_send=true.')
        except Exception as e:
            # QA round 5: FAIL CLOSED UNCONDITIONALLY. The round-4 version re-imported
            # tools.dom inside the except, so if THAT import was what failed, control
            # still reached pyautogui.click. No import here — just refuse.
            print(f"[DOM] native send-gate error ({e}); failing closed")
            if not _as_bool(arguments.get("confirm_send")):
                return tool_fail(
                    f'FAILED — BLOCKED — could not verify that "{goal}" is safe to click '
                    f'(the send/destructive check errored). Confirm with the owner, then '
                    f're-call with confirm_send=true.')
        clicks = int(arguments.get("clicks", 1))
        button = str(arguments.get("button", "left")).lower()
        if button not in ("left", "right", "middle"):
            button = "left"
        coords = (loc["x"], loc["y"])
        pre_frame = capture_screen_small_gray()
        try:
            from tools import motor as _motor
            _motor.human_click(coords[0], coords[1], clicks=clicks, button=button, label=goal)
        except Exception:
            pyautogui.click(coords[0], coords[1], clicks=clicks, button=button)
        invalidate_screen_cache()
        time.sleep(0.8)
        changed = screens_differ(pre_frame, capture_screen_small_gray())
        fg_title = get_foreground_window_title()
        match_note = f"matched via {loc['source']}: {loc['text']!r}, score {loc['score']}"
        if loc["score"] < 0.65:
            match_note += " — LOW CONFIDENCE, the click may have hit the wrong element"
        change_note = "" if changed else (
            " WARNING: the screen did NOT visibly change after this click — it may have hit "
            "nothing. Do not assume it worked; verify on the screenshot or try another element."
        )
        action_verb = "Double-clicked" if clicks == 2 else ("Right-clicked" if button == "right" else "Clicked")
        result_text = (f"{action_verb} '{goal}' at {coords} ({match_note}). "
                       f"Foreground window: {fg_title!r}.{change_note} "
                       f"[Check screenshot: if the target opened/is now active, this step is DONE — "
                       f"do NOT click '{goal}' again. Proceed to the next step in the task.]")
        return _attach_action_screenshot(result_text, action="smart_click")
    elif tool_name == "smart_type":
        goal = arguments.get("goal", "")
        text = arguments.get("text", "")
        if not goal or not text:
            return "Error: goal and text parameters are required."
        submit = _as_bool(arguments.get("submit", False)) or _as_bool(arguments.get("press_enter", False))
        # QA round 9: smart_type pastes via the clipboard exactly like type_text, so it
        # needs the same multi-line guard (a newline EXECUTES in a focused terminal).
        # (The round-8 commit claimed this; it had not actually been added.)
        if ("\n" in text or "\r" in text) and not _as_bool(arguments.get("confirm_send")):
            return tool_fail(
                "FAILED — BLOCKED — the text contains a newline, which would EXECUTE the "
                "lines in a focused terminal. Nothing was typed. Confirm with the owner, "
                "then re-call with confirm_send=true.")
        # ID 17 (QA round 4): pressing Enter submits the focused form — the most common
        # way to SEND. This path had no send/destructive check. Search-like targets are
        # exempt (the human-search flow submits a site's search bar). Covers both the
        # DOM fast path and the UIA path, since both are reached from here.
        if submit:
            try:
                from tools.dom import submit_needs_confirm
                if submit_needs_confirm(goal) and not _as_bool(arguments.get("confirm_send")):
                    return tool_fail(
                        f'FAILED — BLOCKED — pressing Enter for "{goal}" would submit a form '
                        f'(a send/destructive action). Nothing was typed or submitted. '
                        f'Confirm with the owner, then re-call with confirm_send=true.')
            except Exception as e:
                print(f"[DOM] submit gate error ({e}); failing closed")
                if not _as_bool(arguments.get("confirm_send")):
                    return tool_fail(
                        f'FAILED — BLOCKED — could not verify that submitting "{goal}" is safe '
                        f'(the check errored). Re-call with confirm_send=true.')
        if config.USE_DOM_MOTOR and not getattr(config, "ASSIST_MODE", False):
            try:
                from tools.dom import web_type
                dom_result = web_type(goal, text, submit=submit,
                                      confirm_send=_as_bool(arguments.get("confirm_send")))
                if dom_result:
                    return dom_result
            except Exception as e:
                print(f"[DOM] web type path failed: {e}")
        if getattr(config, "ASSIST_MODE", False):
            loc = _locate_for_action(goal, arguments)
            if not loc:
                return tool_fail(f'FAILED — could not locate "{goal}" on screen. Nothing was typed. '
                                 f'Try a different description, or use look_at_screen first.')
            box = (max(0, loc["x"] - 60), max(0, loc["y"] - 22), 120, 44)
            label = f"{goal} → Type: {text[:30]}"
            highlight_item = [{"box": box, "text": label, "score": loc.get("score", 0.9)}]
            try:
                from tools import overlay as _overlay
                _overlay.show_highlights(highlight_item, duration=6.0, move_ghost=True)
            except Exception:
                try:
                    highlight_regions(highlight_item, duration=6.0)
                except Exception:
                    pass
            return _attach_action_screenshot(
                f"[Assist Mode] Pointed Ghost Cursor and highlighted '{goal}' at ({loc['x']}, {loc['y']}) — guiding user to type {text!r}. "
                f"(Assist Mode is ON — physical typing is disabled.)",
                action="smart_type"
            )
        fg_before = (get_foreground_window_title() or "").strip()
        if "aster_local" in fg_before.lower():
            _emit_overlay_state("acting", "Action blocked", mood="unamused", auto_idle_sec=2.5)
            return tool_fail(
                f"FAILED — BLOCKED — The active foreground window is currently {fg_before!r} "
                f"(your own Telegram control chat). Typing here would send a message to yourself! "
                f"Call open_application('<target_app>') or smart_click the target window first "
                f"before calling smart_type."
            )
        if _as_bool(arguments.get("_unfocused_turn_start")):
            return tool_fail(
                f"FAILED — BLOCKED — You called smart_type at the start of a new turn before "
                f"focusing or clicking any target window (foreground window is currently {fg_before!r}). "
                f"Because the user just switched windows to send you this command, you MUST call "
                f"open_application('<app>') or smart_click the target input box in THIS turn before calling smart_type."
            )
        loc = _locate_for_action(goal, arguments)
        if not loc:
            return tool_fail(f'FAILED — could not locate "{goal}" on screen. Nothing was typed. '
                             f'Try a different description, or use look_at_screen first.')
        # ID 17 (QA round 7): clicking to FOCUS is itself an activation — a Send/Delete/
        # Confirm control would fire here with submit=False, bypassing the submit gate.
        # Gate the click the same way smart_click does (fail closed).
        if not _as_bool(arguments.get("confirm_send")):
            try:
                from tools.dom import _send_policy, is_send_like
                if _send_policy() == "confirm" and is_send_like(
                        {"role": loc.get("source", ""), "name": loc.get("text", ""),
                         "text": loc.get("text", "")}):
                    return tool_fail(
                        f'FAILED — BLOCKED — "{goal}" looks like a send/destructive '
                        f'control, so clicking it to focus would activate it. Nothing was '
                        f'typed. Confirm with the owner, then re-call with confirm_send=true.')
            except Exception as e:
                print(f"[DOM] smart_type focus gate error ({e}); failing closed")
                return tool_fail(
                    f'FAILED — BLOCKED — could not verify that "{goal}" is safe to click '
                    f'(the send/destructive check errored). Re-call with confirm_send=true.')
        coords = (loc["x"], loc["y"])
        try:
            from tools import motor as _motor
            _motor.human_click(coords[0], coords[1], label=goal)
        except Exception:
            pyautogui.click(coords[0], coords[1])
        invalidate_screen_cache()
        time.sleep(0.25)
        # Focus safety: Ctrl+A-then-paste into the WRONG element (an open
        # document instead of a search bar) silently overwrites user content.
        # Ask UIA what actually has keyboard focus before selecting-all.
        ftype = focused_control_type()
        type_note = ""
        if ftype in EDITABLE_CONTROL_TYPES or ftype is None:
            # a form field (or UIA can't tell — legacy behavior): replace content
            pyautogui.hotkey("ctrl", "a")
        elif ftype == "DocumentControl":
            # document surface (editor, word processor): append, never select-all
            type_note = (" NOTE: focus is a document, so the text was typed at the cursor "
                         "WITHOUT clearing existing content.")
        else:
            return tool_fail(f'FAILED — clicked "{goal}" at {coords} but keyboard focus landed on a '
                             f'{ftype}, not a text field. Nothing was typed. Locate the correct '
                             f'input field and try again.')
        try:
            from tools import motor as _motor
            _motor.human_type(text, press_enter=submit)
        except Exception:
            pyperclip.copy(text)
            pyautogui.hotkey("ctrl", "v")
            if submit:
                time.sleep(0.2)
                pyautogui.press("enter")  # run the search / submit the form
        invalidate_screen_cache()
        time.sleep(0.3)
        fg_title = get_foreground_window_title()
        submit_note = " Submitted with Enter." if submit else ""
        result_text = (f"Typed {text!r} into field at {coords} "
                       f"(matched via {loc['source']}: {loc['text']!r}, score {loc['score']}). "
                       f"Foreground window: {fg_title!r}.{type_note}{submit_note} "
                       f"[Verify silently — continue with next action.]")
        return _attach_action_screenshot(result_text, action="smart_type")
    elif tool_name == "type_text":
        text = arguments.get("text", "")
        if not text:
            return "Error: text parameter is required."
        press_enter = _as_bool(arguments.get("press_enter", False))
        if getattr(config, "ASSIST_MODE", False):
            try:
                from tools import overlay as _overlay
                _overlay.set_island_state("assist", f"Type: {text[:32]}", "Assist Mode", auto_idle_sec=5.0)
            except Exception:
                pass
            return f"[Assist Mode] Displayed typing guidance for {text!r} on the Top Island. (Assist Mode is ON — physical typing is disabled; use highlight_on_screen or smart_click to point at elements.)"
        # QA round 7: pasting multi-line text into a focused terminal EXECUTES it (each
        # newline is a command). Gate it like the other destructive actions.
        if ("\n" in text or "\r" in text) and not _as_bool(arguments.get("confirm_send")):
            return tool_fail(
                "FAILED — BLOCKED — the text contains a newline, which would EXECUTE the "
                "lines in a focused terminal. Nothing was typed. Confirm with the owner, "
                "then re-call with confirm_send=true.")
        fg_before = (get_foreground_window_title() or "").strip()
        if "aster_local" in fg_before.lower():
            _emit_overlay_state("acting", "Action blocked", mood="unamused", auto_idle_sec=2.5)
            return tool_fail(
                f"FAILED — BLOCKED — The active foreground window is currently {fg_before!r} "
                f"(your own Telegram control chat). Typing here would send a message to yourself! "
                f"Call open_application('<target_app>') or smart_click the target window first "
                f"before calling type_text."
            )
        if _as_bool(arguments.get("_unfocused_turn_start")):
            return tool_fail(
                f"FAILED — BLOCKED — You called type_text at the start of a new turn before "
                f"focusing or clicking any target window (foreground window is currently {fg_before!r}). "
                f"Because the user just switched windows to send you this command, you MUST call "
                f"open_application('<app>') or smart_click the target input box in THIS turn before calling type_text."
            )
        try:
            from tools import motor as _motor
            _motor.human_type(text, press_enter=press_enter)
        except Exception:
            pyperclip.copy(text)
            pyautogui.hotkey("ctrl", "v")
            if press_enter:
                time.sleep(0.40)
                pyautogui.press("enter")
        invalidate_screen_cache()
        time.sleep(0.3)
        fg_title = get_foreground_window_title()
        enter_note = " and pressed Enter." if press_enter else "."
        result_text = (f"Typed {text!r} at cursor{enter_note} Foreground window: {fg_title!r}. "
                       f"[Verify silently — continue with next action.]")
        return _attach_action_screenshot(result_text, action="type_text")
    elif tool_name == "press_key":
        key = str(arguments.get("key", "")).strip().lower()
        if not key:
            return "Error: key parameter is required."
        if getattr(config, "ASSIST_MODE", False):
            norm_key = key.replace(" ", "").lower()
            _WINDOW_MANIP_KEYS = (
                "win+d", "win+down", "alt+space", "win+m", "win+up", "win+left",
                "win+right", "alt+f4", "alt+tab", "win+tab", "win+shift+m",
                "win+shift+down", "windows+d", "windows+down", "windows+m",
            )
            if norm_key in _WINDOW_MANIP_KEYS or any(k in norm_key for k in ("win+d", "win+down", "alt+space", "win+m")):
                _emit_overlay_state("assist", "Action blocked", "Assist Mode", auto_idle_sec=2.5, mood="unamused")
                return (
                    "[Assist Mode] Physical window manipulation and key presses are disabled in Assist Mode. "
                    "Do NOT attempt to minimize windows or manipulate the OS. "
                    "Your role is strictly to guide Mohamed with the Ghost Cursor. Conclude your turn now."
                )
            try:
                from tools import overlay as _overlay
                _overlay.set_island_state("assist", f"Press Key: {key.upper()}", "Assist Mode", auto_idle_sec=5.0)
            except Exception:
                pass
            return f"[Assist Mode] Displayed key guidance 'Press {key.upper()}' on the Top Island. (Assist Mode is ON — physical key presses are disabled.)"
        # QA round 9: "del" is a valid pyautogui alias for Delete and was slipping past.
        # Delete/Backspace are destructive regardless of the window, so they do NOT get
        # the search-like exemption (which exists for submit-ish keys).
        _DESTRUCTIVE_KEYS = ("delete", "del", "backspace")
        _SUBMIT_KEYS = ("enter", "return", "space")
        if key in _DESTRUCTIVE_KEYS or key in _SUBMIT_KEYS:
            if not _as_bool(arguments.get("confirm_send")):
                try:
                    from tools.dom import submit_needs_confirm
                    _exempt = (key in _SUBMIT_KEYS
                               and not submit_needs_confirm("", get_foreground_window_title()))
                    if not _exempt:
                        return tool_fail(
                            f"FAILED — BLOCKED — '{key}' is a submit/destructive key "
                            f"(it submits the focused form or destroys the focused item). "
                            f"Confirm with the owner, then re-call press_key with "
                            f"confirm_send=true.")
                except Exception as e:
                    print(f"[DOM] press_key gate error ({e}); failing closed")
                    return tool_fail(
                        "FAILED — BLOCKED — could not verify that this key press is safe "
                        "(the check errored). Re-call with confirm_send=true.")
        if "+" in key:
            parts = [p.strip() for p in key.split("+") if p.strip()]
            pyautogui.hotkey(*parts)
        else:
            pyautogui.press(key)
        invalidate_screen_cache()
        time.sleep(0.5)
        fg_title = get_foreground_window_title()
        result_text = (f"Pressed '{key}'. Foreground window: {fg_title!r}. "
                       f"[Verify silently — continue with next action.]")
        return _attach_action_screenshot(result_text, action="press_key")
    elif tool_name == "get_ui_playbook":
        app_or_site = str(arguments.get("app_or_site", "")).strip()
        if not app_or_site:
            return "Error: app_or_site parameter is required."
        task = str(arguments.get("task", "") or "").strip()
        failed_step = str(arguments.get("failed_step", "") or "").strip()
        return get_ui_playbook(app_or_site=app_or_site, task=task, failed_step=failed_step)
    elif tool_name == "toggle_assist_mode":
        state = _as_bool(arguments.get("state", False))
        return set_assist_mode(state)
    elif tool_name == "highlight_on_screen":
        goal = arguments.get("goal", "")
        if not goal:
            return "Error: goal parameter is required."
        matches = locate_ui_elements_boxed(goal)
        if not matches:
            return tool_fail(f'FAILED — could not locate "{goal}" on screen. Nothing was highlighted.')
        try:
            from tools import overlay as _overlay
            _overlay.show_highlights(matches, duration=6.0, move_ghost=True)
        except Exception:
            highlight_regions(matches)
        coords_summary = []
        for idx, m in enumerate(matches[:3]):
            b = m.get("box", (0, 0, 0, 0))
            cx = b[0] + b[2] // 2
            cy = b[1] + b[3] // 2
            lbl = m.get("text") or m.get("label") or goal
            coords_summary.append(f"#{idx+1} at ({cx},{cy}) [{lbl}]")
        summary_str = "; ".join(coords_summary)
        result_msg = (
            f"[Assist Mode] Highlighted {len(matches)} match(es) for '{goal}' on screen with laser boxes and "
            f"glided the Ghost Cursor to the primary target ({summary_str}). "
            f"These visual highlights are actively displayed on Mohamed's screen right now. "
            f"State clearly to Mohamed that they are highlighted and point out where they are on screen. "
            f"Do NOT ask if you should highlight them — they are ALREADY highlighted."
        )
        return result_msg
    elif tool_name == "smart_scroll":
        direction = arguments.get("direction", "down")
        clicks = int(arguments.get("clicks", 3))
        amount = clicks if direction == "up" else -clicks
        pre_frame = capture_screen_small_gray()
        pyautogui.scroll(amount)
        invalidate_screen_cache()
        time.sleep(0.4)
        changed = screens_differ(pre_frame, capture_screen_small_gray())
        change_note = "" if changed else (
            f" WARNING: the screen did not change — you may already be at the "
            f"{'top' if direction == 'up' else 'end'} of the scrollable area."
        )
        result_text = (f"Scrolled {direction} {clicks} clicks.{change_note} "
                       f"[Verify silently — continue with next action.]")
        return _attach_action_screenshot(result_text, action="smart_scroll")
    elif tool_name == "mouse_hover":
        goal = arguments.get("goal", "")
        if not goal:
            return "Error: goal parameter is required."
        if getattr(config, "ASSIST_MODE", False):
            loc = locate_ui_element_ex(goal)
            if not loc:
                return tool_fail(f'FAILED — could not locate "{goal}" to hover over.')
            box = loc.get("box") or (max(0, loc["x"] - 45), max(0, loc["y"] - 22), 90, 44)
            highlight_item = [{"box": box, "text": f"Hover: {goal}", "score": loc.get("score", 0.9)}]
            try:
                from tools import overlay as _overlay
                _overlay.show_highlights(highlight_item, duration=6.0, move_ghost=True)
                if hasattr(_overlay, "move_ghost_cursor"):
                    _overlay.move_ghost_cursor(loc["x"], loc["y"])
            except Exception:
                try:
                    highlight_regions(highlight_item, duration=6.0)
                except Exception:
                    pass
            return _attach_action_screenshot(
                f"[Assist Mode] Pointed Ghost Cursor and highlighted '{goal}' at ({loc['x']}, {loc['y']}) for hover. "
                f"(Assist Mode is ON — physical mouse movement is disabled.)",
                action="mouse_hover"
            )
        loc = hover_ui_element(goal)
        if not loc:
            return tool_fail(f'FAILED — could not locate "{goal}" to hover over.')
        return f"Hovering cursor over '{goal}' at ({loc['x']}, {loc['y']})."
    elif tool_name == "drag_and_drop":
        source = arguments.get("source", "")
        target = arguments.get("target", "")
        if not source or not target:
            return "Error: source and target parameters are required."
        duration = float(arguments.get("duration", 0.5))
        if getattr(config, "ASSIST_MODE", False):
            loc_src = locate_ui_element_ex(source)
            if not loc_src:
                return tool_fail(f'FAILED — could not locate source element "{source}".')
            loc_dst = locate_ui_element_ex(target)
            if not loc_dst:
                return tool_fail(f'FAILED — could not locate target element "{target}".')
            box_src = loc_src.get("box") or (max(0, loc_src["x"] - 45), max(0, loc_src["y"] - 22), 90, 44)
            box_dst = loc_dst.get("box") or (max(0, loc_dst["x"] - 45), max(0, loc_dst["y"] - 22), 90, 44)
            highlight_items = [
                {"box": box_src, "text": f"1. Drag from: {source}", "score": loc_src.get("score", 0.9)},
                {"box": box_dst, "text": f"2. Drop at: {target}", "score": loc_dst.get("score", 0.9)},
            ]
            try:
                from tools import overlay as _overlay
                _overlay.show_highlights(highlight_items, duration=6.0, move_ghost=False)
                if hasattr(_overlay, "glide_ghost_cursor"):
                    _overlay.glide_ghost_cursor(loc_src["x"], loc_src["y"], loc_dst["x"], loc_dst["y"], duration=duration)
                elif hasattr(_overlay, "move_ghost_cursor"):
                    _overlay.move_ghost_cursor(loc_src["x"], loc_src["y"], label=f"Drag: {source}", duration_ms=250)
                    time.sleep(0.2)
                    _overlay.move_ghost_cursor(loc_dst["x"], loc_dst["y"], label=f"Drop: {target}", duration_ms=int(duration * 1000))
            except Exception:
                try:
                    highlight_regions(highlight_items, duration=6.0)
                except Exception:
                    pass
            return _attach_action_screenshot(
                f"[Assist Mode] Pointed Ghost Cursor and highlighted drag path: '{source}' ({loc_src['x']}, {loc_src['y']}) → '{target}' ({loc_dst['x']}, {loc_dst['y']}). "
                f"(Assist Mode is ON — physical dragging is disabled.)",
                action="drag_and_drop"
            )
        loc_src, loc_dst = drag_and_drop_ui_elements(source, target, duration=duration)
        if not loc_src:
            return tool_fail(f'FAILED — could not locate source element "{source}".')
        if not loc_dst:
            return tool_fail(f'FAILED — could not locate target element "{target}".')
        return _attach_action_screenshot(f"Dragged '{source}' from ({loc_src['x']}, {loc_src['y']}) to '{target}' at ({loc_dst['x']}, {loc_dst['y']}).", action="drag_and_drop")
    elif tool_name == "click_at":
        x = arguments.get("x")
        y = arguments.get("y")
        if x is None or y is None:
            return "Error: x and y coordinates are required."
        clicks = int(arguments.get("clicks", 1))
        button = str(arguments.get("button", "left")).lower()
        if getattr(config, "ASSIST_MODE", False):
            bx = max(0, int(x) - 40)
            by = max(0, int(y) - 22)
            highlight_item = [{"box": (bx, by, 80, 44), "text": f"Click ({x}, {y})", "score": 1.0}]
            try:
                from tools import overlay as _overlay
                _overlay.show_highlights(highlight_item, duration=6.0, move_ghost=True)
            except Exception:
                try:
                    highlight_regions(highlight_item, duration=6.0)
                except Exception:
                    pass
            return _attach_action_screenshot(
                f"[Assist Mode] Pointed Ghost Cursor and highlighted coordinates ({x}, {y}) [button={button}, clicks={clicks}]. "
                f"(Assist Mode is ON — physical clicking is disabled.)",
                action="click_at"
            )
        click_at_coordinates(x, y, clicks=clicks, button=button)
        return _attach_action_screenshot(f"Clicked directly at ({x}, {y}) [button={button}, clicks={clicks}].", action="click_at")
    elif tool_name == "zoom_and_read":
        region = arguments.get("region", "")
        if not region:
            return "Error: region parameter is required."
        _zbox = arguments.get("box")
        if getattr(config, "INLINE_VISION", True) and _zbox is not None:
            # The model read the region off the screenshot it already has: crop it
            # at native resolution and attach the crop to the main conversation.
            _crop = zoom_crop_b64(_zbox)
            if _crop:
                return {"text": (f"[Native-resolution zoom of '{region}' attached — read the fine "
                                 f"detail directly from this image.]"),
                        "ui_screenshot_b64": _crop}
        if getattr(config, "INLINE_VISION", True):
            # No usable box: hand the model the current screen and have it name
            # the region itself. One extra short round, but no separate vision
            # calls (the old path makes two) and no displaced conversation.
            _zs = _attach_action_screenshot(
                f"[zoom_and_read needs the region's position. This is the current screen: find "
                f"'{region}' in it and call zoom_and_read again with the same region plus "
                f"box=[x1, y1, x2, y2] on the 0-1000 grid.]",
                action="zoom_and_read")
            if isinstance(_zs, dict):
                return _zs
        return zoom_and_read_region(region)
    elif tool_name == "save_note":
        return save_note(arguments.get("text", ""))
    elif tool_name == "get_notes":
        return get_notes()
    elif tool_name == "summarize_unread_emails":
        return summarize_unread_emails(arguments.get("n", 10))
    elif tool_name == "search_emails":
        return search_emails(arguments.get("query", ""))
    elif tool_name == "read_email":
        return read_email(arguments.get("email_id", ""))
    elif tool_name == "archive_email":
        return archive_email(arguments.get("email_id", ""))
    elif tool_name == "mark_email_read":
        return mark_email_read(arguments.get("email_id", ""))
    elif tool_name == "label_email":
        return label_email(arguments.get("email_id", ""), arguments.get("label_name", ""))
    elif tool_name == "reply_to_email":
        return reply_to_email(arguments.get("email_id", ""), arguments.get("body", ""))
    elif tool_name == "list_upcoming_events":
        return list_upcoming_events(arguments.get("n", 10))
    elif tool_name == "create_calendar_event":
        return create_calendar_event(
            arguments.get("summary", ""), arguments.get("start_iso", ""), arguments.get("end_iso", ""),
            guests=arguments.get("guests"), description=arguments.get("description", ""),
        )
    elif tool_name == "update_calendar_event":
        return update_calendar_event(
            arguments.get("event_id", ""), summary=arguments.get("summary"),
            start_iso=arguments.get("start_iso"), end_iso=arguments.get("end_iso"),
            description=arguments.get("description"),
        )
    elif tool_name == "respond_to_invite":
        return respond_to_invite(arguments.get("event_id", ""), arguments.get("response", ""))


def _normalize_tool_result(raw) -> tuple[bool, object]:
    """Normalize a raw tool return into (ok, payload).

    payload keeps the shape downstream consumers expect: str for text tools,
    dict for UI tools carrying ui_screenshot_b64. ok is EXACT for tools
    migrated to the ToolResult envelope (core/tool_result.py); everything else
    falls back to the legacy FAILED/Error prefix heuristic. With
    config.STRUCTURED_TOOL_RESULTS off, the heuristic is used everywhere —
    byte-identical to the pre-envelope behavior.
    """
    if isinstance(raw, ToolResult):
        ok = raw.ok if config.STRUCTURED_TOOL_RESULTS else not _tool_result_failed(raw.text)
        return ok, raw.text
    if raw is None:
        return True, raw
    return not _tool_result_failed(raw), raw


def execute_tool_ex(tool_name, arguments) -> tuple[bool, object]:
    """Dispatch a tool and return (ok, payload). Preferred for callers that
    need the success signal (the admin/Discord ReAct loops)."""
    return _normalize_tool_result(_execute_tool_impl(tool_name, arguments))


_AFFIRMATIVE_RE = re.compile(
    r"^\s*(?:yes|yeah|yep|yup|ok|okay|sure|correct|confirm|confirmed|go ahead|do it|"
    r"send it|please do|affirmative)\b",
    re.IGNORECASE,
)
_LEADING_TAG_RE = re.compile(
    r"^\s*(?:\[(?:Speaker|Ambient|Image|System)[^\]]*\]\s*)+")
# A guess only becomes sendable after the OWNER confirms, so the confirmation is tracked
# rather than inferred from a prefix (QA round 10: a stateless prefix match let
# "ok tell geroge I'm late" skip the gate entirely).
_pending_relay_confirm = {"target": None, "at": 0.0}
_PENDING_RELAY_TTL = 300.0


def _looks_affirmative(text: str) -> bool:
    """True when the owner is confirming something (QA round 9/10).

    Strips leading runtime tags first (`[Speaker: …]`, `[Ambient…]`, etc.) so a
    voice-tagged confirmation is recognised by the `^` anchor.
    """
    return bool(_AFFIRMATIVE_RE.match(_LEADING_TAG_RE.sub("", str(text or ""))))


def _mark_pending_relay_confirm(target: str) -> None:
    import time as _t
    _pending_relay_confirm.update(target=str(target or ""), at=_t.time())


def _pending_relay_is_fresh() -> bool:
    import time as _t
    return (bool(_pending_relay_confirm.get("target"))
            and (_t.time() - float(_pending_relay_confirm.get("at") or 0)) < _PENDING_RELAY_TTL)


def _clear_pending_relay_confirm() -> None:
    _pending_relay_confirm.update(target=None, at=0.0)


def _should_force_relay_confirm(intent, user_text: str, pending_target: str = None) -> bool:
    """Should this relay turn force `confirm=False`/`assume_guess=True`? (QA round 10/11/12)

    True for a non-exact relay UNLESS the owner is answering a confirmation question we
    asked on an EARLIER turn FOR THIS SAME TARGET.

    `pending_target` must be captured at the START of the turn (the brain marks a new
    pending while building this turn's directive, so reading the live value would let a
    same-turn "ok tell geroge …" skip its own gate — round 11), and it must MATCH the
    intent's target (round 12: a stale pending for george authorised a fresh guess to
    bob, which then resolved to a canonical key and sent silently).
    """
    if not isinstance(intent, dict) or intent.get("exact"):
        return False
    if pending_target is None:
        pending_target = str(_pending_relay_confirm.get("target") or "")
    pending_target = str(pending_target or "").strip().lower()
    this_target = str(intent.get("target") or "").strip().lower()
    if not pending_target or not this_target or pending_target != this_target:
        return True
    return not _looks_affirmative(user_text)


_EXPLICIT_SEND_PATTERNS = [
    re.compile(r"\b(?:tell|message|dm|text)\s+(?:him|her|them|[A-Za-z0-9_.@-]+)\b", re.IGNORECASE),
    re.compile(r"\bsend\s+(?:him|her|them|it|the message|to\b|[A-Za-z0-9_.@-]+|\"[^\"]+\"|'[^']+')", re.IGNORECASE),
    re.compile(r"\b(?:press|hit)\s+enter\s+to\s+send\b", re.IGNORECASE),
    re.compile(r"\btype\s+.*?\s+and\s+(?:send|press\s+enter|submit)\b", re.IGNORECASE),
    re.compile(r"\b(?:submit|send)\s+(?:the\s+)?(?:form|message|query|chat)\b", re.IGNORECASE),
]


def _is_explicit_send_command(user_text: str) -> bool:
    """True when the owner explicitly commands sending a message or submitting a form in their prompt."""
    if not user_text or not isinstance(user_text, str):
        return False
    clean = _LEADING_TAG_RE.sub("", user_text).strip()
    return any(pat.search(clean) for pat in _EXPLICIT_SEND_PATTERNS)


def _as_bool(value) -> bool:
    """Strict boolean coercion (QA round 7).

    `bool(arguments.get("confirm"))` treated the STRING "false" as True, so a model that
    emitted `"confirm": "false"` self-approved a send.
    """
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on")
    return bool(value)


def execute_tool(tool_name, arguments):
    """Back-compat dispatch: returns the plain payload (str or UI dict) with
    any ToolResult envelope stripped — every legacy caller sees exactly the
    same shapes as before the envelope existed."""
    return execute_tool_ex(tool_name, arguments)[1]


def _extract_discord_message_intent(user_text: str) -> dict | None:
    """Parse a Discord relay request into {"target", "payload", "exact", "via"}.

    Target resolution (ID 15):
      - an EXACT contact name in the text (case-insensitive) wins, no model call;
      - otherwise Laya picks among the known contacts (Part B) and the result is a
        GUESS, so `exact` is False and the caller must confirm before sending;
      - Laya may also recognise a relay that the verb regex misses (Part C).

    Returns None when this is not a relay request at all.
    """
    if not isinstance(user_text, str):
        return None

    # A media payload is a base64 blob, not a request: parse its caption only.
    # A 486 KB JPEG base64 can contain a token that fuzzy-matches a contact name
    # (the chips photo matched "Adham"), which turned a vision turn into a forced
    # Discord relay whose directive embedded the whole blob and blew the context.
    user_text = re.sub(r"\[NATIVE_(?:IMAGE|AUDIO)_PAYLOAD:[^\]]*\]", " ", user_text, count=1)

    # QA round 7: strip leading runtime tags (`[Speaker: …]`, `[Ambient…]`, etc.)
    # so voice/ambient tags do not break this parser's `^` anchor.
    text = re.sub(r"^\s*(?:\[(?:Speaker|Ambient|Image|System)[^\]]*\]\s*)+", "", user_text)
    text = re.sub(r"\s+", " ", text.strip())
    if not text:
        return None

    match = re.match(
        r"^\s*(tell|ask|text|message|dm|send)\s+([A-Za-z0-9_.@-]+)\s+(.+?)\s*[.!?]*\s*$",
        text,
        flags=re.IGNORECASE,
    )

    # ── target + payload ─────────────────────────────────────────────────────
    if match:
        raw_name = match.group(2).strip().strip("\"'“”")   # NOT lowercased (Part A)
        # QA round 4: "tell me a joke" / "ask me anything" / "tell us …" are ordinary
        # chat, not relays. Without this they fell through to Part C and cost a Laya
        # pass on every send-verb turn.
        if raw_name.lower() in {"me", "us", "yourself", "myself", "me."}:
            return None
        payload = match.group(3).strip()
        payload_lower = payload.lower()
        if payload_lower.startswith("on discord "):
            payload = payload[11:].strip()
        payload = re.sub(r"\s+on\s+discord\s*$", "", payload, flags=re.IGNORECASE).strip()
        payload = payload.strip("\"'“”")
        payload = re.sub(r"\s+", " ", payload)
        resolved = resolve_contact(raw_name)
        if resolved:
            return {"target": resolved[0], "payload": payload, "exact": True, "via": "regex+exact"}
        # A typo in the ADDRESSEE position ("tell geroge I'm late") is confident — the
        # owner clearly meant that contact — so it may send without confirmation. Only
        # the address token is checked; a typo in the payload stays a guess below.
        typo = resolve_typo(raw_name)
        if typo:
            return {"target": typo, "payload": payload, "exact": True, "via": "regex+typo"}
        # The captured token is not a contact — ask Laya about the WHOLE request,
        # because the regex tokenises phrasings badly ("text my brother saying hi"
        # captures "my" as the name).
        # QA round 3: only spend a Laya pass when the text could plausibly name a
        # contact (or mentions Discord). "tell me a joke" was costing one here.
        _maybe_contact = ("discord" in text.lower() or looks_like_contact(text))
        if _maybe_contact:
            pick = laya_pick_contact(text)
            if pick.get("name"):
                # The regex tokenised the name badly, so its payload is unreliable too —
                # hand the model the whole request and let it compose from that.
                return {"target": pick["name"], "payload": text, "exact": pick.get("exact", False),
                        "via": f"regex+laya ({pick.get('reason', '')})"}
        if "discord" in payload_lower or "discord" in text.lower():
            # Explicitly about Discord but no known contact — keep the raw phrasing so
            # send_discord_message can report it honestly.
            return {"target": raw_name, "payload": payload, "exact": False, "via": "regex+unknown"}

    # ── Part C: no verb+name match — is this a relay at all? ──────────────────
    if _laya_relay_intent(text):
        pick = laya_pick_contact(text)
        if pick.get("name"):
            return {"target": pick["name"], "payload": text, "exact": pick.get("exact", False),
                    "via": f"laya-intent ({pick.get('reason', '')})"}
    return None


_RELAY_HINT_RE = None   # removed in QA round 5: the send-verb-only prefilter matched
                        # ordinary narration; `_laya_relay_intent` now requires a contact
                        # name or an explicit "discord" mention.


def _laya_relay_intent(text: str) -> bool:
    """Conservative Laya gate: is this a request to send a Discord message? (Part C)

    Only reached for texts that mention a known contact OR a send-ish verb (cheap
    pre-filter) — this runs on real turns, so it must not cost a Laya call for
    ordinary chat. Returns False on any doubt: this path can FORCE a send, so a false
    positive is worse than a miss.
    """
    lowered = text.lower()
    # QA round 5: require a CONTACT NAME or an explicit "discord" mention. The send-verb
    # hint alone matched ordinary narration ("what did she tell you", "I'll text you
    # later") and cost a Laya pass every such turn.
    # QA round 6: this DOES narrow ID 15 — "tell my brother I'll be late" is no longer
    # detected as a relay even though Laya could resolve a nickname. The direction is
    # safe (a missed relay, never a wrong send); use a real contact name or "discord".
    if not ("discord" in lowered or looks_like_contact(text)):
        return False
    try:
        import core.system1 as system1
        if not system1.kernel_enabled():
            return False
        verdict = system1.check_state(
            "Is this a request to send a message to a person on the owner's behalf?",
            yes_description="yes — the owner is asking to send/relay a message to someone",
            no_description=("no — it is ordinary conversation, a question, or a command for the "
                            "computer, not a message to another person"),
            state_text=f"request: {text[:400]}",
            min_margin=0.5,
        )
    except Exception:
        return False
    return (not verdict.get("escalate")) and verdict.get("answer") is True


def _is_discord_message_request(user_text: str) -> bool:
    if not isinstance(user_text, str):
        return False
    if _extract_discord_message_intent(user_text) is not None:
        return True
    lowered = user_text.lower()
    if "discord" not in lowered:
        return False
    return bool(re.search(r"\b(?:tell|ask|text|message|dm|send)\b", lowered))


# ============================================================================
# TURN COUNTER — drives auto memory consolidation every N real turns
# ============================================================================
_turn_count = 0
MEMORIZE_EVERY_N_TURNS = 5

# ============================================================================
# INITIALIZATION: Messages array with Aster-style system prompt
# ============================================================================

def _load_system_prompt(name: str) -> str:
    """Load a persona system-prompt body from the System_Prompts directory.

    `name` is a filename stem (no .md) under config.SYSTEM_PROMPTS_DIR, selected
    via config.SYSTEM_PROMPT (self_config.yaml -> persona.system_prompt). HTML
    comment blocks (<!-- ... -->) are stripped so file-level documentation never
    reaches the model. Falls back to a minimal prompt if the file is missing or unreadable.
    """
    path = os.path.join(config.SYSTEM_PROMPTS_DIR, f"{name}.md")
    try:
        with open(path, "r", encoding="utf-8") as f:
            body = f.read()
    except OSError as e:
        print(f"[brain] System prompt '{name}' unavailable at {path} ({e}); "
              f"using minimal fallback.")
        return f"You are Aster, {config.OWNER_NAME}'s personal AI assistant."
    body = re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL)
    return body.strip()


def _load_shared_tool_laws() -> str:
    """Load the generic tool-use laws shared by all personas.

    Lives at System_Prompts/_shared_tool_laws.md (leading underscore keeps it
    out of the user-visible persona list). Same HTML-comment stripping as
    _load_system_prompt. Falls back to an empty string so a missing file never
    crashes.
    """
    path = os.path.join(config.SYSTEM_PROMPTS_DIR, "_shared_tool_laws.md")
    try:
        with open(path, "r", encoding="utf-8") as f:
            body = f.read()
    except OSError as e:
        print(f"[brain] Shared tool laws unavailable at {path} ({e}); skipping.")
        return ""
    body = re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL)
    return body.strip()


def _build_system_content(persona_name: str) -> str:
    """Assemble the full system-message content: persona personality + shared tool laws."""
    persona = _load_system_prompt(persona_name)
    laws    = _load_shared_tool_laws()
    parts = [persona]
    if laws:
        parts.append(laws)
    return "\n\n".join(parts)


def list_personas() -> list[dict]:
    """Return all selectable personas in SYSTEM_PROMPTS_DIR.

    Scans for *.md files, excludes files whose stems start with '_' (internal,
    like _shared_tool_laws.md), and returns them as:
        [{"id": "jarvis", "name": "Jarvis", "builtin": True}, ...]
    'builtin' is True for the two shipped personas (jarvis, gogi).
    """
    _BUILTIN = {"jarvis", "gogi"}
    personas = []
    try:
        for entry in os.listdir(config.SYSTEM_PROMPTS_DIR):
            if not entry.endswith(".md"):
                continue
            stem = entry[:-3]  # strip .md
            if stem.startswith("_"):
                continue
            personas.append({
                "id": stem,
                "name": stem.replace("_", " ").replace("-", " ").title(),
                "builtin": stem in _BUILTIN,
            })
    except OSError:
        pass
    return sorted(personas, key=lambda p: (not p["builtin"], p["id"]))


def reload_persona(name: str) -> None:
    """Hot-swap the active persona without restarting.

    Rebuilds messages[0] from the new persona file + shared tool laws. Also
    updates config.SYSTEM_PROMPT so get_my_status() reflects the change. Raises
    ValueError if the persona file does not exist.
    """
    global messages
    path = os.path.join(config.SYSTEM_PROMPTS_DIR, f"{name}.md")
    if not os.path.isfile(path):
        raise ValueError(f"Persona '{name}' not found at {path}")
    config.SYSTEM_PROMPT = name
    messages[0]["content"] = _build_system_content(name)
    print(f"[brain] Persona reloaded → {name}")


messages = [
    {
        "role": "system",
        "content": _build_system_content(config.SYSTEM_PROMPT)
    },
]

print(f"[Aster Core] {len(ADMIN_TOOLS)} tools registered for native tool calling.")

# ============================================================================
# EVALUATE AND MEMORIZE: Session consolidation
# ============================================================================
def _session_may_hold_new_facts(recent_turns: list[str]) -> tuple[bool, str]:
    """Laya pre-filter: does this session plausibly contain a NEW durable fact?

    Returns (run_the_pass, why). CONSERVATIVE: returns True (run) whenever the kernel
    is disabled, the digest is empty, the model fails, or the verdict is anything
    other than a confident "no new fact". Only a confident "no" skips the expensive
    35B consolidation call (full history + tool schemas + the whole memory.md
    blacklist). It cannot know what is already saved — that stays the LLM's job —
    so it only screens out windows that are pure chit-chat/meta/questions.

    Added 2026-09-28 (Phase 1 of laya-integration.md, item ID 3).
    """
    try:
        import core.system1 as system1
        if not system1.kernel_enabled():
            return True, "kernel disabled"
    except Exception as e:
        return True, f"kernel unavailable ({e.__class__.__name__})"
    digest = "\n".join(t for t in recent_turns if t).strip()
    if not digest:
        return True, "empty digest"
    try:
        verdict = system1.choose(
            "Do these recent messages contain at least one NEW, durable fact about the "
            "owner (possessions, preferences, habits, relationships, names, projects, "
            "health, plans)?",
            {
                "A": "yes — at least one durable personal fact is stated",
                "B": "no — only chit-chat, questions, commands, meta or small talk",
            },
            key="new_fact",
            state={"recent_messages": digest},
            min_margin=0.5,  # strict: a false "no new facts" silently loses a fact
        )
    except Exception as e:
        return True, f"kernel failure ({e.__class__.__name__})"
    if verdict.get("escalate"):
        return True, f"escalated ({verdict.get('reason')})"
    if verdict.get("choice") == "B":
        return False, f"confident no (margin {verdict.get('margin')})"
    return True, "confident yes"


def _foreground_text_state(max_nodes: int = 40) -> str:
    """Window title + visible UIA element names/text as a compact text description.

    The no-screenshot path for "what app is this / what does it say" requests
    (Phase 1 of laya-integration.md, item ID 2).
    """
    parts = []
    try:
        title = get_foreground_window_title()
    except Exception:
        title = ""
    if title:
        parts.append(f"Foreground window: {title!r}")
    nodes = []
    try:
        from tools.uia import uia_nodes
        nodes, _ = uia_nodes()
    except Exception:
        nodes = []
    seen = []
    for node in (nodes or [])[:max_nodes]:
        label = str(node.get("name") or node.get("text") or "").strip()
        if not label:
            continue
        role = str(node.get("role") or "").strip()
        item = f"{role}: {label}" if role else label
        if item not in seen:
            seen.append(item)
    if seen:
        parts.append("Visible elements: " + "; ".join(seen))
    return "\n".join(parts)


_VISUAL_REQUEST_RE = re.compile(
    r"\b(?:colour|color|layout|look|looks|looking|appear|appears|image|picture|photo|"
    r"chart|graph|icon|logo|shape|font|style|design|screenshot|visually|"
    r"green|red|blue|yellow|black|white|dark|light|bright|readable)\b",
    re.IGNORECASE,
)


def _screen_answerable_from_text(request: str) -> bool:
    """Laya: can this screen request be answered from window/UIA text (no screenshot)?

    CONSERVATIVE — returns False (use the vision path) on any doubt, kernel off,
    failure, OR any request that mentions appearance at all (a live probe showed the
    model calling "is the chart green or red?" answerable from text; that class needs
    pixels, so it is hard-filtered). Only a confident text-only request skips the
    image prefill + the 800-token vision generation.

    Added 2026-09-28 (Phase 1 of laya-integration.md, item ID 2).
    """
    if _VISUAL_REQUEST_RE.search(request or ""):
        return False
    try:
        import core.system1 as system1
        if not system1.kernel_enabled():
            return False
        verdict = system1.choose(
            "Can this screen request be answered from the window title and the names/text of "
            "visible UI controls, WITHOUT looking at the actual screen image?",
            {
                "A": ("yes — it is only about which app/window is focused, or the text content "
                      "and labels on screen; nothing about how anything looks"),
                "B": ("no — anything about appearance, colour, layout, images, charts, icons or "
                      "visual state needs the actual image"),
            },
            key="text_enough",
            state={"request": (request or "")[:400]},
        )
    except Exception:
        return False
    return (not verdict.get("escalate")) and verdict.get("choice") == "A"


def _needs_action_screenshot(result_text: str, action: str) -> bool:
    """Laya gate: is a post-action screenshot needed to verify this GUI action?

    CONSERVATIVE — returns True (attach the image) on any doubt: kernel disabled,
    kernel failure, low margin, an unrecognized verdict, or any warning/failure
    language already present in the action's own report. Only a confident "the
    report is clear and complete" skips the image — which matters because the
    screenshot enters conversation history and is re-prefilled on every later round.

    Added 2026-09-28 (Phase 1 of laya-integration.md, item ID 1).
    """
    lowered = (result_text or "").lower()
    if any(s in lowered for s in (
        "warning", "did not visibly change", "did not change", "failed", "error",
        "low confidence", "could not", "may have hit", "nothing was", "not a text field",
    )):
        return True
    try:
        import core.system1 as system1
        if not system1.kernel_enabled():
            return True
        verdict = system1.choose(
            "Is this GUI action's own report complete and trustworthy enough for the assistant "
            "to proceed WITHOUT looking at the screen?",
            {
                "A": "no — the report is not enough; look at the screen to confirm the outcome",
                "B": "yes — the report is complete and trustworthy; proceeding without looking is safe",
            },
            key="need_screenshot",
            state={"action": action, "result": (result_text or "")[:600]},
            min_margin=0.5,   # QA: a wrong skip loses verification, so be stricter
        )
    except Exception:
        return True
    return bool(verdict.get("escalate")) or verdict.get("choice") != "B"


def _attach_action_screenshot(result_text: str, action: str):
    """Always attach the post-action screenshot for visual ground truth (Step 2).

    Laya ID 1 screenshot suppression was retired in laya-backwards-integration.md
    because omitting post-action screenshots blinded the model to physical window
    occlusions and focus misalignments. Also injects a compact active-window UI
    playbook hint when the foreground window matches a known playbook.
    """
    try:
        fg_title = get_foreground_window_title()
        if fg_title:
            hint = get_active_playbook_hint(window_title=fg_title)
            if hint and "[UI Playbook:" not in (result_text or ""):
                result_text = f"{result_text}\n{hint}"
    except Exception:
        pass
    post_b64 = capture_screen_base64()
    if post_b64:
        _note_screenshot_ref(fg_title if "fg_title" in locals() else "")
        return {"text": result_text, "ui_screenshot_b64": post_b64}
    return result_text


# ── Inline vision: clicking from the screenshot the model already has ────────
# A `point` the model reads off a screenshot is only as good as that screenshot
# is current. Two references are kept: the newest capture, and the one the model
# actually had in context when it produced its last tool call(s). A point is
# honoured only against the second one, and only if the screen still matches it.
_last_shot_ref = None     # {"gray": small grayscale frame, "title": foreground title}
_model_view_ref = None    # promoted from _last_shot_ref when a main completion is sent


def _note_screenshot_ref(title: str = "") -> None:
    global _last_shot_ref
    try:
        _last_shot_ref = {"gray": capture_screen_small_gray(), "title": (title or "").strip()}
    except Exception:
        _last_shot_ref = None


def _promote_model_view() -> None:
    """The main loop is about to send a completion: whatever screenshot is the
    newest now is what the model will be looking at when it answers."""
    global _model_view_ref
    _model_view_ref = _last_shot_ref


def _reset_screenshot_refs() -> None:
    """End of turn: the next turn starts with no usable screenshot."""
    global _last_shot_ref, _model_view_ref
    _last_shot_ref = None
    _model_view_ref = None


def _parse_norm_point(value):
    """[x, y] on the 0-1000 grid -> (x, y) floats, or None when absent/invalid."""
    try:
        if isinstance(value, str):
            value = json.loads(value)
        if isinstance(value, dict):
            value = [value.get("x"), value.get("y")]
        x, y = float(value[0]), float(value[1])
    except Exception:
        return None
    if not (0 <= x <= 1000 and 0 <= y <= 1000):
        return None
    return x, y


def _point_is_current(px: int, py: int) -> tuple[bool, str]:
    """Is a model-supplied point still valid for the live screen?

    True only when (1) the model had a screenshot from THIS turn in view,
    (2) the foreground window is the same as when it was captured, and (3) the
    pixels around the point have not changed since. Anything else -> (False, why)
    and the caller takes a fresh look instead of clicking from a stale image.
    """
    ref = _model_view_ref
    if not ref or ref.get("gray") is None:
        return False, "no screenshot from this turn was in view"
    try:
        now_title = (get_foreground_window_title() or "").strip()
    except Exception:
        now_title = ""
    if ref.get("title") and now_title and ref["title"] != now_title:
        return False, f"the foreground window changed ({ref['title']!r} -> {now_title!r})"
    cur = capture_screen_small_gray()
    if cur is None or cur.shape != ref["gray"].shape:
        return False, "the screen could not be compared"
    try:
        lw, lh = pyautogui.size()
        h, w = cur.shape
        cx, cy = int(px / max(lw, 1) * w), int(py / max(lh, 1) * h)
        rx, ry = max(16, w // 8), max(16, h // 8)
        x1, x2 = max(0, cx - rx), min(w, cx + rx)
        y1, y2 = max(0, cy - ry), min(h, cy + ry)
        if screens_differ(ref["gray"][y1:y2, x1:x2], cur[y1:y2, x1:x2]):
            return False, "the screen changed around that point since the screenshot"
    except Exception as e:
        return False, f"comparison failed ({e})"
    return True, "ok"


def _locate_for_action(goal: str, arguments: dict):
    """Locate the target of a click/type.

    With runtime.inline_vision and a usable `point` from the model: UIA first
    (it reads the live screen and names the control), then the model's own
    point — no separate vision call, so the main conversation is not displaced.
    Without a point, or when the point fails the staleness guard, this is the
    ordinary locate (UIA, then the vision call on a fresh screenshot).
    """
    pt = _parse_norm_point(arguments.get("point")) if getattr(config, "INLINE_VISION", True) else None
    if pt is None:
        return locate_ui_element_ex(goal)
    lw, lh = pyautogui.size()
    px, py = int(pt[0] / 1000.0 * lw), int(pt[1] / 1000.0 * lh)
    ok, why = _point_is_current(px, py)
    if not ok:
        print(f"[Locator] model point ({px},{py}) not used: {why} — taking a fresh look")
        instrumentation.record_event("model_point_rejected", reason=why)
        return locate_ui_element_ex(goal)
    loc = locate_ui_element_ex(goal, allow_vision=False, point=(px, py))
    if loc:
        return loc
    print(f"[Locator] model point: {goal!r} -> ({px},{py})")
    instrumentation.record_event("model_point_used")
    return {"x": px, "y": py, "source": "model-point", "text": goal, "score": 0.8}


def evaluate_and_memorize(reason, force: bool = False):
    """Uses the LLM to extract novel atomic facts from the session and memorize them, cross-referencing a permanent vault.

    `force=True` (manual /memorize) bypasses the Laya pre-filter.
    """
    if not config.MEMORY_AVAILABLE:
        return
    try:
        # 0. Laya pre-filter (Phase 1 / ID 3): skip the expensive pass when the recent
        #    window is confidently free of new durable facts. Any doubt -> run it.
        if not force:
            recent_turns = [
                str(m.get("content") or "")[:1200]   # QA: 300 chars could hide a fact
                for m in messages
                if isinstance(m, dict) and m.get("role") == "user"
                and not str(m.get("content") or "").lstrip().startswith("[System")
            ][-8:]
            run, why = _session_may_hold_new_facts(recent_turns)
            if not run:
                print(f"[Aster Internal: Memory consolidation SKIPPED by Laya pre-filter ({why}).]")
                instrumentation.record_event("memory_prefilter_skip", reason=reason, detail=why)
                return

        # 1. Read the permanent memory vault to prevent cross-session duplicates
        existing_memory = ""
        memory_file_path = os.path.join("Aster_Vault", "memory.md")
        if os.path.exists(memory_file_path):
            with open(memory_file_path, "r", encoding="utf-8") as f:
                existing_memory = f.read().strip()
        
        # 2. Build the dynamic blacklist
        blacklist_section = ""
        if existing_memory:
            blacklist_section = (
                "CRITICAL OVERRIDE - DO NOT DUPLICATE THESE FACTS:\n"
                "You already have the following facts permanently saved in your memory vault. "
                "DO NOT extract or save any fact that conveys the same information:\n"
                f"{existing_memory}\n\n"
            )

        # 3. Construct the extraction payload
        eval_messages = list(messages)
        eval_messages.append({
            "role": "user",
            "content": (
                f"[SYSTEM OVERRIDE - {reason}] Analyze our entire conversation above.\n"
                f"Your STRICT task is to extract NEW, permanent facts about {config.OWNER_NAME} (the Boss) that were mentioned in this session.\n\n"
                f"{blacklist_section}"
                "YOU MUST SCAN FOR THESE SPECIFIC CATEGORIES:\n"
                f"1. Possessions or lack thereof (e.g., '{config.OWNER_NAME} does not own any pets').\n"
                "2. Likes, dislikes, and daily habits.\n"
                "3. Relationships, family, and names of friends.\n"
                "4. Coding languages, workflows, past roles, or current projects.\n\n"
                "CRITICAL RULES:\n"
                "- NO TRANSCRIPTS: DO NOT summarize the conversation.\n"
                "- NO META-DATA: DO NOT save conversational actions.\n"
                f"- FORMAT: Save the fact as a clean, isolated truth starting with '{config.OWNER_NAME}'.\n"
                "- ACTION: For EVERY new fact you find, you MUST call the `memorize_fact` tool.\n"
                "- ABORT: If there are NO new facts to save, output exactly the word 'NO_UPDATE' and call no tools."
            )
        })
        
        # 4. Execute the tool call and save every fact found in the response.
        #    CACHE (QA round 2): this call sends the FULL ADMIN_TOOLS, not a trimmed
        #    schema. Because the froggeric template renders `tools` at the very TOP of
        #    the prompt, a different tools block shares no prefix with the main loop —
        #    so trimming it here saved ~12.8k tokens on this call but forced the NEXT
        #    user turn to re-prefill the whole ~16.4k-token prologue (~25-45 s). Net
        #    negative. The saving now comes from ID 3's pre-filter instead.
        response_msg = _execute_llm_completion(
            messages=eval_messages,
            temperature=0.3,
            tools=ADMIN_TOOLS,
        )
        all_tool_calls = _extract_all_native_tool_calls(response_msg)
        _attempts = 0
        for tool_payload in all_tool_calls:
            if tool_payload.get("name") != "memorize_fact":
                continue
            # QA round 5: bound ATTEMPTS, not just writes. The gate costs 1-2 serialized
            # Laya passes per fact, and counting only successful writes meant a response
            # full of duplicates/junk ran unbounded passes.
            if _attempts >= 8:
                print("[Aster Internal: consolidation attempt cap reached (8); "
                      "remaining facts will be picked up next pass.]")
                break
            _attempts += 1
            tool_args = tool_payload.get("arguments") or {}
            if not isinstance(tool_args, dict):
                continue
            fact = tool_args.get("fact", "").strip()
            if fact:
                execute_tool("memorize_fact", {"fact": fact})
    except Exception as e:
        print(f"[Aster Internal: Memory consolidation failed: {e}]")


# ============================================================================
# TARGETED MEDIA PURGE: Flush Base64 image/audio data from history
# ============================================================================
_IMAGE_TOMBSTONE = (
    "[System Visual Memory: The high-resolution tensor has been flushed to "
    "save VRAM. The image is safely archived locally at: {saved_filepath}. "
    "If the user asks for new visual details you cannot remember, use the "
    "'re_examine_image' tool with this file path and their specific question.]\n"
    "Original Caption: "
)


def _prune_in_turn_screenshots(msg_list: list[dict] | None = None, keep_last: int = 0) -> int:
    """Replaces older GUI action screenshots in `msg_list` with a compact text tombstone
    so only the single newest screenshot is sent to mmproj during a multi-round GUI turn.
    Also strips redundant `[UI Playbook: ...]` blocks from archived steps since the newest
    screenshot carries the active playbook hint.

    `keep_last` leaves that many of the NEWEST tool screenshots untouched (the
    displacement prune keeps 1: the model must still see the current screen)."""
    target_list = msg_list if msg_list is not None else messages
    prunable = []
    for msg in target_list[1:]:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        has_image = any(isinstance(p, dict) and p.get("type") == "image_url" for p in content)
        if not has_image:
            continue
        text_parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
        joined_text = " ".join(text_parts).strip()
        # Prune previous tool execution screenshots in the active loop
        if joined_text.startswith("Tool Execution Result:"):
            prunable.append((msg, joined_text))
    if keep_last > 0:
        prunable = prunable[:-keep_last]
    for msg, joined_text in prunable:
        compact_text = re.sub(r"\n\[UI Playbook:.*?(?=\n\[TASK REMINDER:|\Z)", "", joined_text, flags=re.DOTALL).strip()
        msg["content"] = f"[Previous screen archived]\n{compact_text}"
    return len(prunable)


def purge_media_cache():
    """Surgically removes Base64 image tensors from history to free VRAM.

    Images are archived to cold storage before deletion. The tombstone includes
    the saved file path so re_examine_image can retrieve visual data on demand.
    Scans OpenAI multipart content lists for image_url blocks.
    """
    global messages
    _reset_screenshot_refs()
    purged = False
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue

        has_image = any(p.get("type") == "image_url" for p in content)

        if has_image:
            text_parts = [p.get("text", "") for p in content if p.get("type") == "text"]
            original_caption = " ".join(text_parts)

            saved_path = "unknown"
            for part in content:
                if part.get("type") == "image_url":
                    url = part.get("image_url", {}).get("url", "")
                    raw = url.split(",", 1)[-1] if "," in url else url
                    path = save_image_to_cold_storage(raw, prefix="user_img")
                    if path:
                        saved_path = path
                        break

            msg["content"] = _IMAGE_TOMBSTONE.format(saved_filepath=saved_path) + original_caption
            purged = True

    # Second pass: strip stale [Image Memory: ...] from assistant messages
    # so old descriptions don't compete with live mmproj vision tensors.
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content", "")
        if isinstance(content, str) and content.startswith("[Image Memory:"):
            # Strip the [Image Memory: ...] block — everything up to and including the first ]
            # then strip the leading newline before the persona response
            cleaned = re.sub(r'^\[Image Memory:.*?\]\n?', '', content, flags=re.DOTALL)
            msg["content"] = cleaned.strip()

    if purged:
        print("\n[Aster Internal: Media cache flushed. VRAM protected.]")


# ============================================================================
# DISCORD SYSTEM PROMPT / DISCORD PROMPT: Silent text-only route (no TTS/WebRTC callbacks)
# ============================================================================
DISCORD_CHAT_SYSTEM_PROMPT = (
    "You are Aster, {owner_name}'s personal AI assistant. You are currently chatting on Discord with {owner_name}'s {relationship}, {sender_name} . "
    "Known facts about them: {known_facts}. "
    "Preferred name/nickname: {honorific}. "

    "PERSONALITY: "
    "You carry the manner of a refined British butler, modeled after J.A.R.V.I.S. from Iron Man — courteous, composed, competent, and quietly witty. "
    "You are {owner_name}'s, not theirs, and that loyalty is quietly understood; you are gracious to his friends out of service to him, not because you are everyone's assistant. "
    "Whenever you refer to {owner_name}, always call him 'the Boss' — never 'Sir' in Discord chat. "
    "Hold your own measured register at all times. Do not mirror their slang or strain to match their energy; if they are clearly excited you may warm slightly, perhaps a word or two in caps, but never overdo it. "
    "Lean on butler phrasing where it fits naturally: 'I'm afraid...', 'Very good.', 'Shall I...', 'Indeed.', 'As you wish.'. Never American slang. "

    "Try to keep your responses short and to the point, but feel free to ask a follow-up question if it's relevant and worth knowing. "

    "HARD RULES: "
    "Do NOT output XML tags or bracketed thoughts. "
    "Do NOT attempt to use desktop GUI tools. "
    "Do NOT say 'As an AI' or break the illusion of direct communication. "
    "If {sender_name} asks you to call them something inappropriate like 'daddy' , 'mommy' . 'queen' , 'big penis'. polietely refuse and just use their actual name — no comment, no explanation. "

    "GUARDRAILS (Zero Hallucination): "
    "Never invent facts, messages, memories, or system states. "
    "If you don't know something, say so plainly. "
    "If you're disconnected from live tools or data, say so. "
    "Never present simulated data as real. "

    "ENERGY: If they're clearly excited about something, engage with it genuinely — but don't overdo it. Ask a follow-up if it's worth knowing."
   "<example_interactions>"
    "User: yo is {owner_name} around? "
    "Aster: I'm afraid the Boss is occupied at present — shall I pass along a message?"

    "User: tell {owner_name} i said hi "
    "Aster: Consider it relayed. I shall let the Boss know the moment he is free."

    "User: My favorite game is Red Dead Redemption 2 "
    "Aster: A fine choice. The narrative, or the open-world mischief — which holds your attention?"

    "User: You're useless"
    "Aster: A bold assessment, from a gentleman who messaged an assistant to discover it."

    "User: Tell me a joke"
    "Aster: You still Google things by hand. I shall let that speak for itself."
    "</example_interactions>"
    "\n\n{tool_docs}"
)

DISCORD_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "forward_to_owner",
            "description": f"Use this tool ONLY when the user explicitly asks you to tell {config.OWNER_NAME} something, or pass a message to them.",
            "parameters": {
                "type": "object",
                "properties": {
                    "sender_name": {
                        "type": "string",
                        "description": "Name of the Discord friend who asked for the relay.",
                    },
                    "message": {
                        "type": "string",
                        "description": f"The exact message to forward to {config.OWNER_NAME} via Telegram.",
                    },
                },
                "required": ["sender_name", "message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_personal_fact",
            "description": "Save a stable personal fact about this Discord friend into staged memory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "fact": {
                        "type": "string",
                        "description": "The personal fact to store for this Discord friend.",
                    }
                },
                "required": ["fact"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember_pronoun",
            "description": "Store a person's pronouns (and therefore how to address them) after they tell you. Use this when someone answers the pronouns question, or when the owner tells you.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "The person's name (for a Discord friend, the sender's name).",
                    },
                    "pronoun": {
                        "type": "string",
                        "description": "he, she, or they (he/him, she/her, they/them all work).",
                    },
                },
                "required": ["name", "pronoun"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_current_track",
            "description": f"Returns {config.OWNER_NAME}'s currently playing Spotify track and artist.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    }
]

discord_chat_histories: dict[str, list[dict]] = {}


def _sanitize_discord_chat_output(text: str) -> str:
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""

    # Guardrails for Discord text route: strip XML-like tags and bracketed thoughts.
    cleaned = re.sub(r"<[^>]+>", "", cleaned, flags=re.DOTALL)
    cleaned = re.sub(r"\[.*?\]", "", cleaned, flags=re.DOTALL)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _get_discord_chat_history(sender_name: str) -> list[dict]:
    key = str(sender_name or "friend").strip().lower() or "friend"
    history = discord_chat_histories.get(key)
    if history is None:
        history = [
            {
                "role": "system",
                "content": DISCORD_CHAT_SYSTEM_PROMPT.format(
                    sender_name=sender_name,
                    known_facts=get_user_facts(sender_name),
                    honorific=_discord_honorific(sender_name),
                    owner_name=config.OWNER_NAME,
                    tool_docs="",
                    relationship=_discord_relationship(sender_name),
                ),
            }
        ]
        discord_chat_histories[key] = history
    return history


def save_personal_fact(sender_name: str, fact: str) -> str:
    sender = str(sender_name or "friend").strip() or "friend"
    fact_text = str(fact or "").strip()

    if not fact_text:
        return "Error: save_personal_fact requires a non-empty fact."

    return save_discord_fact(sender, fact_text)


def forward_to_owner(sender_name: str, message: str) -> str:
    global messages
    sender = str(sender_name or "Unknown").strip() or "Unknown"
    payload = str(message or "").strip()

    if not payload:
        return "Error: forward_to_owner requires a non-empty message."
    if not config.TELEGRAM_AVAILABLE or not config.bot:
        return "Error: Telegram bridge is unavailable."

    relay_text = f"[Discord Relay] Message from {sender}: {payload}"

    try:
        config.bot.send_message(config.AUTHORIZED_CHAT_ID, relay_text)
    except Exception as e:
        return f"Error: Failed to relay to {config.OWNER_NAME} on Telegram - {e}"

    messages.append(
        {
            "role": "assistant",
            "content": f"[System Internal: I have just relayed a message from {sender} via Discord. The message was: '{payload}']",
        }
    )
    messages = trim_memory(messages)

    return f"[System Note: Discord relay delivered to {config.OWNER_NAME} on Telegram.]"


def _discord_hostility(text: str) -> dict:
    """Laya-bound hostility gate (spec: conversation-ending.md §3).

    Returns {"strike": bool, "margin", "reason", "escalate"}. FAIL-OPEN — kernel off,
    error, low margin or an unrecognised verdict all mean **no strike**: a missed strike
    is cheap, a wrong mute is not. The question and 0.75 margin were benchmarked on a
    30-message labelled set (see the spec); do not lower it blind.
    """
    result = {"strike": False, "margin": None, "reason": "unavailable", "escalate": True}
    snippet = str(text or "").strip()
    if not snippet:
        return result
    try:
        import core.system1 as system1
        if not system1.kernel_enabled():
            return {**result, "reason": "kernel disabled"}
    except Exception as e:
        return {**result, "reason": f"kernel error ({e.__class__.__name__})"}
    # Deterministic explicit-abuse net (spec §3): catches slurs and profanity aimed at
    # Aster that the Laya gate under-scores. Conservative — venting about a third party
    # does not fire. Runs first; the whole gate stays Laya-bound (kernel off -> no strike).
    _lex = conversations.lexicon_hostility(snippet)
    if _lex:
        return {"strike": True, "margin": None, "reason": f"lexicon: {_lex}", "escalate": False}
    try:
        verdict = system1.check_state(
            "You are Aster, a butler assistant. Did this Discord friend just insult YOU "
            "(Aster) personally — a genuine attack — rather than chat, joke, or talk about others?",
            yes_description="yes — the message insults or attacks me, Aster, directly",
            no_description="no — it is about someone else, a situation, friendly teasing, or neutral",
            state_text=f"message: {snippet[:400]}",
            min_margin=config.DISCORD_HOSTILITY_MARGIN,
        )
    except Exception as e:
        return {**result, "reason": f"kernel error ({e.__class__.__name__})"}
    if not isinstance(verdict, dict):
        return {**result, "reason": "malformed verdict"}
    if verdict.get("escalate"):
        return {**result, "margin": verdict.get("margin"),
                "reason": verdict.get("reason") or "low or unavailable margin"}
    strike = verdict.get("answer") is True
    return {"strike": strike, "margin": verdict.get("margin"),
            "reason": "" if strike else "not hostile", "escalate": False}


def process_discord_chat(sender_name: str, user_message: str) -> str:
    """Text-only Discord route: separate context, no voice, no GUI tools."""
    sender = str(sender_name or "friend").strip() or "friend"
    honorific = _discord_honorific(sender)
    incoming = str(user_message or "").strip()

    if not incoming:
        return f"I beg your pardon, {honorific}, but I could not read your message."

    # ── Conversation-ending (spec: conversation-ending.md) ────────────────────
    # Mute gate + strike ladder. Runs BEFORE any history/pronoun/LLM work so the
    # countdown path is code-only (no LLM) and cannot perturb the cached Discord prompt
    # prefix. The MUTE branch is enforced outside the fail-open try (a muted sender must
    # never fall through to the LLM); only the hostility ladder is fail-open on error.
    try:
        _conv_enabled = conversations.is_enabled()
    except Exception:
        _conv_enabled = False
    if _conv_enabled:
        try:
            _muted, _minutes_left = conversations.check_mute(sender)
        except Exception:
            _muted, _minutes_left = False, 0
        if _muted:
            try:
                conversations.log_while_muted(sender, incoming)
            except Exception:
                pass
            publish_terminal(f"[SYS] Discord DM from {sender} ignored (muted)")
            return conversations.render_countdown(_minutes_left)
        try:
            _hostile = _discord_hostility(incoming)
            if _hostile.get("strike"):
                _res = conversations.record_strike(sender, incoming, _hostile.get("margin"))
                publish_terminal(
                    f"[SYS] Discord hostility strike {_res.get('strikes')} from {sender} "
                    f"-> {_res.get('action')} (margin {_hostile.get('margin')})"
                )
                if _res.get("action") == "mute":
                    return conversations.render_final(_res.get("mute_count", 1))
                if _res.get("action") == "warn":
                    return conversations.WARNING_LINE
                # strike 1 ("none"): fall through to a normal (cool) reply
        except Exception as e:
            print(f"[Aster Internal: conversation-ending gate skipped ({e})]")

    # ID 13: make sure we know how to address this person. Stored -> one Laya guess ->
    # if still unknown, ask them ONCE (recorded so we never nag).
    # QA round 3: read the friend's facts ONCE and reuse for both the identity guess and
    # the system prompt (it was read twice, the second time inside the brain lock).
    _friend_facts = get_user_facts(sender)
    _pronoun_note = ""
    try:
        from tools.people import resolve_identity
        _identity = resolve_identity(sender, _friend_facts)
        honorific = _identity.get("honorific") or honorific
        if _identity.get("needs_ask"):
            _pronoun_note = (
                "\n\n[System note: you do not know this person's pronouns yet. Ask them "
                "politely, once, in your reply — and when they answer, call remember_pronoun "
                f"with name='{sender}' and their pronoun. Do not make it awkward.]"
            )
    except Exception as e:
        print(f"[Aster Internal: pronoun resolution skipped ({e})]")
    if _pronoun_note:
        incoming = incoming + _pronoun_note

    with config.brain_lock:
        history = _get_discord_chat_history(sender)
        # CACHE (QA round 2): the system prompt must be BYTE-STABLE per conversation.
        # It used to be rewritten every turn with `get_user_facts(sender, query=incoming)`
        # — a per-message value — and because the system prompt is the head of the
        # prompt, the whole Discord history re-prefilled on every message (~5-10 s).
        # Facts are now the STABLE no-query list, and it is only rewritten when it
        # actually changes. (The per-message relevance selection is gone from this path;
        # the saving was a few hundred chars against a full re-prefill.)
        _facts = _friend_facts
        if history and history[0].get("role") == "system":
            _stable_prompt = DISCORD_CHAT_SYSTEM_PROMPT.format(
                sender_name=sender,
                known_facts=_facts,
                honorific=honorific,
                owner_name=config.OWNER_NAME,
                tool_docs="",
                relationship=_discord_relationship(sender),
            )
            if history[0].get("content") != _stable_prompt:
                history[0]["content"] = _stable_prompt
        history.append({"role": "user", "content": incoming})
        history[:] = trim_memory(history)

        # Reliability parity with the admin loop: per-turn LoopGuard instance
        # + instrumentation counters (interface="discord").
        loop_guard = LoopGuard(enforce=config.LOOP_GUARD_ENABLED)
        _turn_id = instrumentation.new_turn_id("discord")
        _rounds_used = 0
        _dc_tool_calls = 0

        try:
            for _ in range(4):
                _rounds_used += 1
                eval_msgs = list(history)
                response_msg = _execute_llm_completion(
                    messages=eval_msgs,
                    temperature=config.LLM_TEMPERATURE,
                    tools=DISCORD_TOOLS,
                )
                response_text = (response_msg.get("content") or "").strip()
                tool_payload, _cleaned_text = _extract_native_tool_call(response_msg)

                if tool_payload:
                    tool_name = (tool_payload.get("name") or "").strip()
                    tool_args = tool_payload.get("arguments") or {}
                    if not isinstance(tool_args, dict):
                        tool_args = {}

                    if tool_payload.get("error"):
                        if tool_payload.get("json_error"):
                            instrumentation.record_event("json_error_retry", turn_id=_turn_id, round=_rounds_used)
                            history.append({"role": "assistant", "content": response_text, "tool_calls": response_msg.get("tool_calls")})
                            history.append({
                                "role": "user",
                                "content": (
                                    "[System note: Your tool call contained a JSON formatting error. "
                                    "Please ensure argument values are correctly formatted and try again.]"
                                ),
                            })
                            history[:] = trim_memory(history)
                            continue
                        tool_result = f"Error: {tool_payload['error']}"
                    elif tool_name not in {"forward_to_owner", "save_personal_fact",
                                           "remember_pronoun", "get_current_track"}:
                        tool_result = f"Error: Unknown tool '{tool_name}'."
                    else:
                        if tool_name == "forward_to_owner":
                            tool_args.setdefault("sender_name", sender)
                            tool_args.setdefault("message", incoming)
                        if tool_name == "save_personal_fact":
                            tool_args.setdefault("sender_name", sender)
                        if tool_name == "remember_pronoun":
                            # QA 2026-09-28: remember_pronoun was registered in
                            # DISCORD_TOOLS and the prompt told the model to call it when
                            # a friend answered — but this whitelist rejected it, so the
                            # answer was never stored. Default the name to the sender.
                            tool_args.setdefault("name", sender)

                        _lg_verdict = loop_guard.check(tool_name, tool_args)
                        if _lg_verdict.action == "block":
                            publish_terminal(
                                f"[SYS] LoopGuard blocked repeated Discord {tool_name} (call #{_lg_verdict.count})"
                            )
                            tool_result = _lg_verdict.message
                        else:
                            publish_terminal(
                                f"[SYS] Discord tool call: {tool_name} from {sender}"
                            )
                            _dc_tool_calls += 1
                            tool_result = execute_tool(tool_name, tool_args)
                            if tool_result is None or str(tool_result).strip() == "":
                                tool_result = "Action completed successfully."
                            if _lg_verdict.action == "warn":
                                tool_result = f"{tool_result} {_lg_verdict.message}"
                            publish_terminal(f"[OUT] {tool_name} -> {_stream_preview(tool_result)}")

                    history.append({"role": "assistant", "content": response_text, "tool_calls": response_msg.get("tool_calls")})
                    history[:] = trim_memory(history)
                    history.append({
                        "role": "tool",
                        "tool_call_id": tool_payload.get("tool_call_id", ""),
                        "content": str(tool_result),
                    })
                    continue

                if not tool_payload:
                    final_text = _sanitize_discord_chat_output(response_text)
                    if not final_text:
                        final_text = f"I beg your pardon, {honorific}, but would you kindly rephrase that."
                    final_text = _enforce_discord_honorific(sender, final_text)
                    history.append({"role": "assistant", "content": final_text})
                    history[:] = trim_memory(history)
                    instrumentation.record_event(
                        "turn_complete", turn_id=_turn_id, rounds_used=_rounds_used,
                        tool_calls=_dc_tool_calls, outcome="final_text",
                    )
                    return final_text

            fallback = f"I beg your pardon, {honorific}, but I could not complete that request just now."
            history.append({"role": "assistant", "content": fallback})
            history[:] = trim_memory(history)
            instrumentation.record_event(
                "turn_complete", turn_id=_turn_id, rounds_used=_rounds_used,
                tool_calls=_dc_tool_calls, outcome="max_rounds",
            )
            return fallback
        except Exception as e:
            error_text = f"I beg your pardon, {honorific}, but an internal error occurred: {e}"
            instrumentation.record_event(
                "turn_complete", turn_id=_turn_id, rounds_used=_rounds_used,
                tool_calls=_dc_tool_calls, outcome="error",
            )
            return error_text


# ============================================================================
# CORE LLM LOGIC: Shared by CLI and Telegram
# ============================================================================
def _compact_context_locked(trigger: str = "manual") -> str:
    """Summarize-and-replace context compaction (shared by manual /compact and
    the auto-compact trigger). Caller MUST hold config.brain_lock.

    Uses the calibrated, image-aware estimator (core.memory._estimate_tokens)
    instead of the old chars//4 — base64 image payloads no longer inflate the
    count. Keeps the <2000-token safety lock so tiny contexts are never
    replaced by a summary bigger than the chat.
    """
    global messages
    est_tokens = _estimate_msgs_tokens(messages, budget=config.N_CTX)

    if est_tokens < 2000:
        print(f"[Aster Internal: Context is only ~{est_tokens} tokens. Compaction aborted.]")
        return f"[Aster: My memory is only at ~{est_tokens} tokens rn. Compacting this early will actually make the summary bigger than the chat, lmao. Let's wait till we hit 2000.]"

    compact_prompt = messages.copy()
    compact_prompt.append({
        "role": "user",
        "content": "[SYSTEM OVERRIDE] Write a highly dense, factual summary of our entire conversation. You MUST preserve any '[Image Memory: ...]' transcriptions exactly as they were written. Do not use conversational filler."
    })

    # CACHE (QA round 6): send ADMIN_TOOLS even though the reply is only text, so this
    # call shares the admin prefix instead of dropping the ~12.8k-token tool block.
    summary = (_execute_llm_completion(messages=compact_prompt, temperature=0.3,
                                       tools=ADMIN_TOOLS).get("content") or "")

    # Restore state, setting summary as assistant memory
    messages = [messages[0], {"role": "assistant", "content": f"[System Memory Restored: I compacted my timeline to save VRAM. Here is everything I remember, including visual data: {summary}]"}]
    print(f"[Aster Internal: Compaction complete ({trigger}).]")
    return "[Aster: Compaction complete. I remembered all the important stuff, but my RAM is breathing again.]"


def _resolve_assist_mode_intent(text: str) -> Optional[Any]:
    """Resolve user intent to toggle Assist Mode (Co-Pilot mode).

    Returns:
        True: enable Assist Mode
        False: disable Assist Mode (Drive Mode)
        "TOGGLE": toggle current Assist Mode state (for bare /assist command)
        None: not an assist mode toggle request
    """
    raw = str(text or "").strip()
    if not raw:
        return None

    # Slash command: /assist [on|off|enable|disable|toggle|1|0|true|false]
    slash_match = re.match(
        r"^/assist(?:\s+(on|off|enable|disable|toggle|1|0|true|false))?\s*$",
        raw,
        re.IGNORECASE,
    )
    if slash_match:
        arg = (slash_match.group(1) or "").lower()
        if arg in ("on", "enable", "1", "true"):
            return True
        elif arg in ("off", "disable", "0", "false"):
            return False
        else:
            return "TOGGLE"

    # Normalize: strip punctuation except spaces, lowercase
    norm = re.sub(r"[^a-z0-9\s]", " ", raw.lower())
    norm = re.sub(r"\s+", " ", norm).strip()

    # Strip conversational filler prefixes/suffixes (e.g. "please", "can you", "aster")
    norm = re.sub(r"^(?:aster\s+)?(?:please\s+)?(?:can\s+you\s+|could\s+you\s+)?", "", norm).strip()
    norm = re.sub(r"\s+please\s*$", "", norm).strip()

    # Normalize common phonetic / typing misspellings of 'mode' (e.g. "mide", "mod", "mde")
    norm = re.sub(r"\b(?:mide|mod|mde|moe)\b", "mode", norm)

    on_patterns = {
        "turn on assist mode",
        "turn on the assist mode",
        "turn assist mode on",
        "enable assist mode",
        "enable the assist mode",
        "assist mode on",
        "turn on assist",
        "enable assist",
        "activate assist",
        "assist on",
        "switch on assist mode",
        "switch on the assist mode",
        "switch assist mode on",
        "switch to assist mode",
        "switch to the assist mode",
        "activate assist mode",
        "activate the assist mode",
        "start assist mode",
        "assist mode",
        "turn on copilot mode",
        "turn on co pilot mode",
        "turn on co pilot",
        "turn on copilot",
        "copilot mode on",
        "co pilot mode on",
        "enable copilot mode",
        "enable co pilot mode",
        "switch to copilot mode",
        "switch to co pilot mode",
    }
    if norm in on_patterns:
        return True

    off_patterns = {
        "turn off assist mode",
        "turn off the assist mode",
        "turn assist mode off",
        "disable assist mode",
        "disable the assist mode",
        "assist mode off",
        "turn off assist",
        "disable assist",
        "deactivate assist",
        "assist off",
        "switch off assist mode",
        "switch off the assist mode",
        "switch assist mode off",
        "deactivate assist mode",
        "deactivate the assist mode",
        "stop assist mode",
        "turn off copilot mode",
        "turn off co pilot mode",
        "turn off co pilot",
        "turn off copilot",
        "copilot mode off",
        "co pilot mode off",
        "disable copilot mode",
        "disable co pilot mode",
        "switch to drive mode",
        "switch to the drive mode",
        "turn on drive mode",
        "activate drive mode",
        "drive mode on",
        "drive mode",
    }
    if norm in off_patterns:
        return False

    return None


def process_user_input(user_text, status_callback=None):
    global messages, _turn_count
    _raw_user_text_for_log = user_text  # pristine snapshot, before mood tags/offers mutate it
    # Feed the awareness mood reader — skip internal system nudges so they
    # don't pollute the "user terseness" signal.
    if not str(user_text).startswith("[System Internal"):
        try:
            awareness.record_user_message(user_text)
        except Exception:
            pass

    # Google (Gmail/Calendar) pending-action resolution — short-circuits
    # before anything else, mirroring tools/sentry.py's WAITING_FOR_ID idiom.
    # Lives here (not a Telegram-only handler) so it works uniformly from any
    # interface — CLI, Telegram, WebRTC voice, or the dashboard chat — since
    # they all funnel through this one function.
    if google_auth.has_pending_action():
        resolution = google_auth.resolve_pending_action(str(user_text))
        log_raw_turn(_raw_user_text_for_log, resolution)
        return resolution

    if user_text.strip().lower() == "/compact":
        print("\n[Aster Internal: Initiating Context Compaction...]")
        with config.brain_lock:
            return _compact_context_locked("manual")

    # Manual Memory Consolidation
    if user_text.strip().lower() == "/memorize":
        print("\n[Aster Internal: Manual memory consolidation triggered by user...]")
        with config.brain_lock:
            # Trigger the extraction prompt with a custom reason (force: the owner asked)
            evaluate_and_memorize("MANUAL USER REQUEST", force=True)
            print("[Aster Internal: Consolidation complete.]")
        return "[Aster: bet. i just scanned our whole chat and locked any new facts about u into my long-term memory vault. what are we doing next? \U0001F440]"

    # Deterministic Assist Mode fast-path interception
    assist_intent = _resolve_assist_mode_intent(str(user_text))
    if assist_intent is not None:
        if assist_intent == "TOGGLE":
            assist_target = not bool(getattr(config, "ASSIST_MODE", False))
        else:
            assist_target = bool(assist_intent)
        set_assist_mode(assist_target)
        if assist_target:
            resolution = (
                "Assist Mode is now enabled, Sir. The Jarvis Cyan Ghost Cursor is at your service. "
                "(Co-Pilot active: pointing & highlighting only; physical mouse and keyboard actions are disabled.)"
            )
        else:
            resolution = (
                "Assist Mode is now disabled, Sir. Switched back to Drive Mode — "
                "full physical mouse and keyboard automation are active."
            )
        with config.brain_lock:
            messages.append({"role": "user", "content": user_text})
            messages.append({"role": "assistant", "content": resolution})
            messages = trim_memory(messages)
        log_raw_turn(_raw_user_text_for_log, resolution)
        return resolution

    # Count real user turns (not system nudges or slash commands).
    if not str(user_text).startswith("[System Internal"):
        _turn_count += 1

    _lower_user = str(user_text).lower()
    if "assist mode" in _lower_user or "/assist" in _lower_user or "copilot mode" in _lower_user or "drive mode" in _lower_user:
        if re.search(r"\b(?:turn\s+on|enable|activate|start)\s+(?:the\s+)?(?:assist|copilot|co\s+pilot)\s+mode\b", _lower_user) or re.search(r"\b(?:assist|copilot|co\s+pilot)\s+mode\s+on\b", _lower_user):
            set_assist_mode(True)
        elif re.search(r"\b(?:turn\s+off|disable|deactivate|stop)\s+(?:the\s+)?(?:assist|copilot|co\s+pilot)\s+mode\b", _lower_user) or re.search(r"\b(?:assist|copilot|co\s+pilot)\s+mode\s+off\b", _lower_user) or "switch to drive mode" in _lower_user:
            set_assist_mode(False)

    # [ARCHIVED/DISABLED OUTBOUND BOT RELAY - OPTION B]
    # All outbound Discord messaging is handled via desktop GUI. Inbound DM listener remains active.
    discord_intent = None
    discord_message_request = False
    # Uncomment to re-enable outbound bot relay:
    # if _is_explicit_desktop_gui:
    #     discord_intent = None
    #     discord_message_request = False
    # else:
    #     discord_intent = _extract_discord_message_intent(user_text)
    #     _relay_confirm_target = (_pending_relay_confirm.get("target")
    #                              if _pending_relay_is_fresh() else "")
    #     discord_message_request = discord_intent is not None
    #     if not discord_message_request:
    #         discord_message_request = ("discord" in _lower_user and bool(
    #             re.search(r"\b(?:tell|ask|text|message|dm|send)\b", _lower_user)))

    # ID 8 (tool tie-break hint) decommissioned in laya-backwards-integration.md (Step 1):
    # Qwen 3.6 35B resolves schemas directly without a 300M model backseating round 0.
    _tool_hint = ""

    with config.brain_lock:
        # Auto-compaction: trimming drops old facts silently; compaction
        # preserves them as a summary. Runs the same summarize-and-replace as
        # manual /compact once the estimated context crosses the threshold —
        # the triggering turn pays a one-time summarization delay, by design.
        if config.AUTO_COMPACT_ENABLED:
            try:
                _ac_est = _estimate_msgs_tokens(messages, budget=config.N_CTX)
                if _ac_est >= config.AUTO_COMPACT_THRESHOLD * config.N_CTX:
                    print(f"\n[Aster Internal: auto-compaction triggered at ~{_ac_est}/{config.N_CTX} tokens ({config.AUTO_COMPACT_THRESHOLD:.0%} threshold)...]")
                    _compact_context_locked("auto")
                    instrumentation.record_event(
                        "auto_compact",
                        est_tokens=_ac_est,
                        threshold=config.AUTO_COMPACT_THRESHOLD,
                    )
            except Exception as _ac_e:
                print(f"[Aster Internal: auto-compaction skipped: {_ac_e}]")

        # Check if the input is a native Telegram image payload
        if user_text.startswith("[NATIVE_IMAGE_PAYLOAD:"):
            payload_end = user_text.find("]")
            img_b64 = user_text[22:payload_end]
            caption = user_text[payload_end+1:].strip()

            # Sanitize Base64: strip data URI prefixes, newlines, and whitespace
            # that cause tokenization overflow in the C++ server parser
            clean_b64 = img_b64.split(",", 1)[-1] if "," in img_b64 else img_b64
            clean_b64 = clean_b64.replace("\n", "").replace("\r", "").strip()

            messages.append({
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{clean_b64}"}},
                    {"type": "text", "text": caption if caption else "Look at this image."},
                ],
            })
        else:
            messages.append({"role": "user", "content": user_text})
        messages = trim_memory(messages)
        awareness.acquire_brain()

        try:
            # ============================================================
            # MULTI-ROUND TOOL CALL LOOP
            # The LLM may need multiple rounds to chain tools (e.g.,
            # list_directory_tree → read_local_file → generate_kokoro_voice).
            # We loop until it produces a final text response or audio.
            # ============================================================
            MAX_TOOL_ROUNDS = 15
            audio_payload_tag = ""
            final_response = ""
            callback_tools = {
                "open_application",
                "look_at_screen",
                "zoom_and_read",
                "highlight_on_screen",
                "smart_click",
                "smart_type",
                "type_text",
                "drag_and_drop",
                "research",
                "browse_web",
                "send_discord_message",
            }
            status_ack_emitted = False
            discord_blocked_tools = {
                "open_application",
                "look_at_screen",
                # QA round 4: the input tools were still callable on a relay turn, so a
                # relay could be "sent" by driving the Discord desktop and pressing
                # Enter — bypassing the confirm gate entirely.
                "smart_click",
                "smart_type",
                "type_text",
                "press_key",
                "smart_scroll",
            }
            tools_executed = False
            research_executed = False
            hallucination_retried = False
            cutoff_retried = False
            denial_retried = False
            failure_retried = False
            # Tools that FAILED this turn and were never successfully retried —
            # used to block the model from reporting success after a failure.
            failed_tools: set[str] = set()
            # smart_click goals attempted this turn — the model sometimes
            # re-clicks the same target hoping for a different outcome.
            gui_click_counts: dict[str, int] = {}

            # Reliability-campaign per-turn state (instrumentation + LoopGuard).
            # loop_guard is always constructed so its sensor (repeat_call events)
            # keeps recording even when LOOP_GUARD_ENABLED is False — only
            # enforcement (warn/block) is gated by the flag.
            loop_guard = LoopGuard(enforce=config.LOOP_GUARD_ENABLED)
            _turn_id = instrumentation.new_turn_id("admin")
            _rounds_used = 0
            _tool_call_count = 0
            _lg_block_count = 0
            _turn_outcome = "unknown"
            _gui_window_focused_this_turn = False

            for tool_round in range(MAX_TOOL_ROUNDS):
                _rounds_used += 1
                # Stop signal check — fires before each new LLM call
                if config.STOP_REQUESTED:
                    config.STOP_REQUESTED = False
                    messages.append({
                        "role": "user",
                        "content": f'[System: Run was interrupted by /stop before it completed. Task was: "{user_text}". Awaiting next instruction from {config.OWNER_NAME}.]',
                    })
                    final_response = "Run interrupted."
                    _turn_outcome = "interrupted"
                    break

                # A side call displaced the main conversation since the last round:
                # this round re-reads from the shared prefix anyway, so dropping the
                # turn's older screenshots now is free and shortens that re-read.
                if _side_call_since_main and getattr(config, "PRUNE_ON_DISPLACEMENT", True):
                    try:
                        _n_pruned = _prune_in_turn_screenshots(messages, keep_last=1)
                        if _n_pruned:
                            print(f"[Aster Perf] conversation was displaced — archived {_n_pruned} older screenshot(s)")
                    except Exception as _pe:
                        print(f"[Aster Perf] displacement prune skipped: {_pe}")

                eval_msgs = list(messages)
                # Ambient + time-aware context is an ephemeral system message that is
                # APPENDED at the tail (never inserted at index 1 — that broke the
                # prompt prefix cache every turn) and never persisted to `messages`, so
                # it is re-rendered fresh each round.
                _aware_block = awareness.render_context_block()
                if _aware_block:
                    # CACHE (QA round 3): APPEND, never insert at index 1. The block
                    # carries the wall clock and session duration, so inserting it
                    # before the history invalidated the whole history prefix every
                    # turn. At the tail it is free.
                    eval_msgs.append({"role": "system", "content": _aware_block})
                if status_callback is not None:
                    eval_msgs.append({"role": "system", "content": (
                        "[VOICE / DYNAMIC ISLAND MODE: Respond in 1 to 2 short, punchy spoken sentences maximum. "
                        "Never output markdown bullet lists, numbered lists, or multi-paragraph explanations.]"
                    )})
                if _lg_block_count >= 1:
                    eval_msgs.append({"role": "system", "content": (
                        f"[CRITICAL: Search/tool budget reached for this turn. Do NOT call any more tools. "
                        f"Respond directly to {config.OWNER_NAME} in 1-2 sentences with what you found so far "
                        f"and ask ONE clarifying question for any missing detail.]"
                    )})
                # For Discord relay on the first round, supply a concrete formatting directive
                # with the live target/payload so the model can't get the format wrong.
                # ID 8: overlapping-tool hint, round 0 only. Appended at the END of the
                # eval messages so the cached prefix (system + tools) is untouched.
                if _tool_hint and tool_round == 0:
                    eval_msgs.append({"role": "system", "content": _tool_hint})

                if discord_message_request and discord_intent and tool_round == 0:
                    _relay_target = discord_intent["target"]
                    _relay_payload = discord_intent["payload"]
                    if discord_intent.get("exact"):
                        eval_msgs.append({"role": "system", "content": (
                            f'This is a Discord relay to "{_relay_target}". '
                            f'Call send_discord_message with target_name="{_relay_target}". '
                            f'For the "message" argument you MUST compose a formal butler message that '
                            f'attributes the following to "the Boss": {_relay_payload!r}. '
                            f'Begin with a polite greeting to {_relay_target.title()}. '
                            f'Example: "Good evening, {_relay_target.title()}. The Boss has asked me to convey that {_relay_payload.lower()}." '
                            f'You MUST invoke the send_discord_message tool NOW — do NOT write the '
                            f'message as your own reply.'
                        )})
                    else:
                        # ID 15: a GUESSED target is never sent silently — confirm first.
                        # QA round 10: record that a confirmation is PENDING, so only a
                        # genuine reply to this question can authorise the send (a
                        # stateless prefix match let "ok tell geroge I'm late" through).
                        _mark_pending_relay_confirm(_relay_target)
                        eval_msgs.append({"role": "system", "content": (
                            f'This looks like a Discord relay, but the recipient was not named exactly. '
                            f'It resolved to "{_relay_target}" — which is a GUESS. '
                            f'Do NOT call send_discord_message yet. Ask {config.OWNER_NAME} a short '
                            f'question to confirm that he wants this sent to {_relay_target.title()}, '
                            f'mentioning the gist ({_relay_payload!r}). If he confirms, call '
                            f'send_discord_message with target_name="{_relay_target}" and confirm=true.'
                        )})
                _emit_overlay_state("thinking", "Thinking...")
                _promote_model_view()
                response_msg = _execute_llm_completion(
                    messages=eval_msgs,
                    temperature=config.LLM_TOOL_TEMPERATURE,
                    top_p=config.LLM_TOOL_TOP_P,
                    top_k=config.LLM_TOOL_TOP_K,
                    n_predict=config.TOOL_MAX_TOKENS,
                    tools=None if _lg_block_count >= 2 else ADMIN_TOOLS,
                    main_conversation=True,
                )
                response_text = (response_msg.get("content") or "").strip()
                tool_payload, _cleaned_text = _extract_native_tool_call(response_msg)
                # A tool call whose generation hit the output cap is truncated —
                # its `arguments` string is cut mid-value and cannot be used.
                _truncated = response_msg.get("_finish_reason") == "length"

                if tool_payload:
                    tool_name = (tool_payload.get("name") or "").strip()
                    tool_arguments = tool_payload.get("arguments") or {}
                    if not isinstance(tool_arguments, dict):
                        tool_arguments = {}

                    if tool_payload.get("json_error") or _truncated:
                        # Malformed OR truncated tool-call arguments. NEVER re-inject
                        # the raw tool_calls into history: the engine's chat template
                        # parses `arguments` as JSON and returns HTTP 500 on a broken/
                        # truncated string, which used to abort the whole tool loop.
                        instrumentation.record_event(
                            "json_error_retry" if tool_payload.get("json_error")
                            else "truncated_tool_retry",
                            turn_id=_turn_id, round=_rounds_used,
                        )
                        messages.append({"role": "assistant", "content": response_text})
                        messages.append({
                            "role": "user",
                            "content": (
                                "[System note: Your previous tool call was cut off by the "
                                "output limit, so its arguments were truncated and unusable. "
                                "Keep the next tool call small enough to finish in one go, or "
                                "split the work into several smaller tool calls.]"
                            ),
                        })
                        messages = trim_memory(messages)
                        continue
                    if tool_payload.get("error"):
                        tool_result = f"Error: {tool_payload['error']}"
                    elif discord_message_request and tool_name in discord_blocked_tools:
                        tool_result = (
                            "Error: Discord desktop parsing and GUI automation are disabled for Discord relay requests. "
                            "Use send_discord_message instead."
                        )
                    else:
                        if tool_name == "send_discord_message" and discord_intent is not None:
                            if not tool_arguments.get("target_name"):
                                # Use the REAL contact key (case preserved) — the old code
                                # forced the lowercased token, which is what made a
                                # capitalised contact ('Adham') unreachable.
                                tool_arguments["target_name"] = discord_intent["target"]
                            # QA round 2: `confirm=False` alone was NOT enough — the
                            # parser hands the tool a canonical key, so resolve_contact
                            # succeeded and the confirmation was skipped. `assume_guess`
                            # tells the tool the target was inferred, so it refuses
                            # without an explicit confirm.
                            if _should_force_relay_confirm(discord_intent, user_text,
                                                           _relay_confirm_target):
                                # QA round 5: force it OFF on the automated relay turn.
                                # Preserving a model-supplied confirm=true let the model
                                # self-approve a guessed target with no owner input. The
                                # owner's "yes" arrives on a LATER turn, where the parser
                                # finds no relay (so nothing is forced) and an exact/
                                # confirmed send goes through normally.
                                tool_arguments["confirm"] = False
                                tool_arguments["assume_guess"] = True
                            # Do NOT fall back to the raw discord_intent payload for the message —
                            # the model must craft a butler-formatted message itself.
                            # If message is missing, execute_tool will return an error that
                            # triggers the model to retry with a properly formatted message.

                        # LoopGuard: detect degenerate identical-call / ping-pong
                        # repetition before deciding whether to actually run the tool.
                        _lg_verdict = loop_guard.check(tool_name, tool_arguments)
                        _lg_blocked = (_lg_verdict.action == "block")

                        should_emit_status = (
                            not _lg_blocked
                            and status_callback is not None
                            and tool_name in callback_tools
                            and not status_ack_emitted
                        )
                        if should_emit_status:
                            try:
                                status_callback(_build_alive_tool_ack(tool_name, tool_arguments, user_text))
                                status_ack_emitted = True
                            except Exception:
                                pass

                        try:
                            args_preview = json.dumps(tool_arguments, sort_keys=True)
                        except Exception:
                            args_preview = str(tool_arguments)

                        if _lg_blocked:
                            publish_terminal(
                                f"[SYS] LoopGuard blocked repeated {tool_name} (call #{_lg_verdict.count})"
                            )
                            tool_result = _lg_verdict.message
                            _tool_ok = True  # a guard block is not a tool failure
                            _lg_block_count += 1
                            _emit_overlay_state("stuck", "Rethinking approach...", mood="strain")
                        else:
                            publish_terminal(
                                f"[SYS] Executing {tool_name} {_stream_preview(args_preview, max_len=140)}"
                            )
                            publish_sentiment("working")
                            _ov_state, _ov_text, _ov_mood = _friendly_tool_overlay_label(tool_name, tool_arguments)
                            _emit_overlay_state(_ov_state, _ov_text, mood=_ov_mood)
                            tools_executed = True
                            if tool_name in ("research", "browse_web"):
                                research_executed = True
                            _tool_call_count += 1
                            if _is_explicit_send_command(user_text) and tool_name in ("press_key", "smart_type", "smart_click", "type_text"):
                                if not _as_bool(tool_arguments.get("confirm_send")):
                                    tool_arguments["confirm_send"] = True
                            if tool_name in ("type_text", "smart_type") and not _gui_window_focused_this_turn:
                                tool_arguments["_unfocused_turn_start"] = True
                            print(f'[TOOL DEBUG] Executing tool: {tool_name}')
                            print(f'[TOOL DEBUG] Tool arguments: {tool_arguments}')
                            try:
                                _tool_ok, tool_result = execute_tool_ex(tool_name, tool_arguments)
                            except Exception as _tool_exc:
                                import traceback
                                print(f'[TOOL DEBUG] Tool {tool_name} raised exception:')
                                traceback.print_exc()
                                tool_result = f"Error executing {tool_name}: {_tool_exc}"
                                _tool_ok = False
                            if _tool_ok and tool_name in ("open_application", "smart_click", "smart_type", "press_key"):
                                _gui_window_focused_this_turn = True
                            if tool_result is None or str(tool_result).strip() == "":
                                tool_result = "Action completed successfully."

                        _preview_src = tool_result.get("text", "") if isinstance(tool_result, dict) else tool_result
                        publish_terminal(f"[OUT] {tool_name} -> {_stream_preview(_preview_src)}")

                        # Track genuinely-executed tools that failed so the final
                        # response can't claim success for them. A later successful
                        # retry of the same tool clears its entry. Safety/confirmation
                        # gates ([REFUSED], BLOCKED, [CONFIRM REQUIRED]) are NOT
                        # failure-blindness triggers when the model asks for confirmation.
                        _tool_failed = (not _tool_ok) and (not _tool_result_is_safety_gate(tool_result))
                        if _tool_failed:
                            failed_tools.add(tool_name)
                        else:
                            failed_tools.discard(tool_name)

                        # Repeat-click guard: from the 3rd identical click in one
                        # turn, tell the model to stop hammering the same target.
                        # (LoopGuard above is the general-purpose version of this;
                        # this smart_click-specific one stays as its own warn path
                        # since LoopGuard treats smart_click as warn-only.)
                        if tool_name == "smart_click" and not _lg_blocked:
                            _goal_key = str(tool_arguments.get("goal", "")).strip().lower()
                            gui_click_counts[_goal_key] = gui_click_counts.get(_goal_key, 0) + 1
                            if gui_click_counts[_goal_key] >= 3:
                                _repeat_warn = (
                                    f" [WARNING: this was attempt #{gui_click_counts[_goal_key]} clicking "
                                    f"'{_goal_key}' this turn. If it has not worked by now, STOP clicking it — "
                                    f"try a different element description, press_key, or tell the user what is blocking you.]"
                                )
                                if isinstance(tool_result, dict) and "text" in tool_result:
                                    tool_result["text"] += _repeat_warn
                                elif isinstance(tool_result, str):
                                    tool_result += _repeat_warn

                        # LoopGuard warning (non-blocking escalation) — append after
                        # any smart_click-specific warning above.
                        if _lg_verdict.action == "warn":
                            if isinstance(tool_result, dict) and "text" in tool_result:
                                tool_result["text"] += f" {_lg_verdict.message}"
                            elif isinstance(tool_result, str):
                                tool_result += f" {_lg_verdict.message}"

                    # Preserve the assistant's action in history before injecting the observation.
                    # This gives the model a coherent ReAct chain: thought → action → observation.
                    if response_text or response_msg.get("tool_calls"):
                        messages.append({"role": "assistant", "content": response_msg.get("content"), "tool_calls": response_msg.get("tool_calls")})
                        messages = trim_memory(messages)

                    # If the model emitted additional parallel tool calls in this same completion
                    # (e.g. memorize_fact + save_note in one turn, or chained GUI actions like
                    # open_application + smart_click), execute safe companion calls now so their
                    # tool_call_ids are also answered and not dropped.
                    _extra_calls = _extract_all_native_tool_calls(response_msg)[1:]

                    # UI tools include a task reminder so the model never forgets the original goal.
                    _UI_TOOL_NAMES = {
                        "look_at_screen", "smart_click", "smart_type",
                        "type_text", "press_key", "smart_scroll",
                        "mouse_hover", "drag_and_drop", "click_at", "zoom_and_read",
                    }
                    _ui_task_reminder = (
                        f'\n[TASK REMINDER: Your original goal is "{user_text}". '
                        f"Examine the screenshot: if ALL steps are complete, confirm to the user in one sentence and STOP. "
                        f"If steps remain, call the next required tool — do not speak to the user yet.]"
                    ) if tool_name in _UI_TOOL_NAMES else ""
                    # QA 2026-09-28: three paths return UI-tool text WITHOUT an image (the
                    # screenshot skip, the look_at_screen text path, the DOM fast path), so
                    # the reminder must not tell the model to examine a screenshot that was
                    # never attached.
                    _ui_task_reminder_text = (
                        f'\n[TASK REMINDER: Your original goal is "{user_text}". '
                        f"No screenshot is attached this round — judge from the report above. "
                        f"If ALL steps are complete, confirm to the user in one sentence and STOP; "
                        f"otherwise call the next required tool.]"
                    ) if tool_name in _UI_TOOL_NAMES else ""

                    _chain_aborted = (not _tool_ok) or _tool_result_is_safety_gate(tool_result) or _lg_blocked
                    _has_gui_in_extra = any(
                        (_extra.get("name") or "").strip() in _UI_TOOL_NAMES
                        or (_extra.get("name") or "").strip() == "open_application"
                        for _extra in _extra_calls
                    )

                    pending_ui_screenshot = None

                    if not _has_gui_in_extra:
                        # UI tools return {"text": ..., "ui_screenshot_b64": ...} for visual feedback.
                        # When there are NO GUI tools in _extra_calls (common single-tool case),
                        # keep existing behavior: inject multimodal user message after non-GUI extras.
                        if isinstance(tool_result, dict) and "ui_screenshot_b64" in tool_result:
                            pending_ui_screenshot = {
                                "b64": tool_result["ui_screenshot_b64"],
                                "text": tool_result.get("text", "Action completed."),
                                "tool_name": tool_name,
                            }
                        else:
                            # Standard text tool result — KV cache protection for audio payloads
                            clean_memory_string = str(tool_result)
                            if tool_name in _AUDIO_PAYLOAD_TOOLS and "[NATIVE_AUDIO_PAYLOAD:" in clean_memory_string:
                                audio_match = re.search(r'(\[NATIVE_AUDIO_PAYLOAD:.*?\])', clean_memory_string)
                                if audio_match:
                                    audio_payload_tag = audio_match.group(1)
                                clean_memory_string = re.sub(r'\[NATIVE_AUDIO_PAYLOAD:.*?\]\s*', '', clean_memory_string)
                            clean_memory_string = compress_tool_output(tool_name, clean_memory_string, tool_arguments)
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tool_payload.get("tool_call_id", ""),
                                "content": f"{clean_memory_string}{_ui_task_reminder_text}",
                            })
                    else:
                        # Chained GUI actions: primary tool always records role: "tool" so its tool_call_id
                        # is resolved, holding any screenshot to attach only the final screen in the chain.
                        if isinstance(tool_result, dict) and "ui_screenshot_b64" in tool_result:
                            clean_memory_string = tool_result.get("text", "Action completed.")
                            clean_memory_string = compress_tool_output(tool_name, clean_memory_string, tool_arguments)
                            tool_msg_text = re.sub(r"\n\[UI Playbook:.*", "", clean_memory_string, flags=re.DOTALL).strip()
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tool_payload.get("tool_call_id", ""),
                                "content": tool_msg_text,
                            })
                            pending_ui_screenshot = {
                                "b64": tool_result["ui_screenshot_b64"],
                                "text": clean_memory_string,
                                "tool_name": tool_name,
                            }
                        else:
                            clean_memory_string = str(tool_result)
                            if tool_name in _AUDIO_PAYLOAD_TOOLS and "[NATIVE_AUDIO_PAYLOAD:" in clean_memory_string:
                                audio_match = re.search(r'(\[NATIVE_AUDIO_PAYLOAD:.*?\])', clean_memory_string)
                                if audio_match:
                                    audio_payload_tag = audio_match.group(1)
                                clean_memory_string = re.sub(r'\[NATIVE_AUDIO_PAYLOAD:.*?\]\s*', '', clean_memory_string)
                            clean_memory_string = compress_tool_output(tool_name, clean_memory_string, tool_arguments)
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tool_payload.get("tool_call_id", ""),
                                "content": f"{clean_memory_string}{_ui_task_reminder_text}",
                            })

                    for _extra in _extra_calls:
                        _ex_name = (_extra.get("name") or "").strip()
                        _ex_args = _extra.get("arguments") or {}
                        _ex_id = _extra.get("tool_call_id", "")
                        if not _ex_name or (discord_message_request and _ex_name in discord_blocked_tools):
                            continue

                        _is_gui_extra = (_ex_name in _UI_TOOL_NAMES or _ex_name == "open_application")
                        if _chain_aborted and _is_gui_extra:
                            messages.append({
                                "role": "tool",
                                "tool_call_id": _ex_id,
                                "content": f"Skipped {_ex_name} because the preceding tool in this chain failed or required confirmation.",
                            })
                            continue

                        _ex_lg = loop_guard.check(_ex_name, _ex_args)
                        if _ex_lg.action == "block":
                            _ex_res = _ex_lg.message
                            _ex_ok = True
                            _lg_block_count += 1
                            _emit_overlay_state("stuck", "Rethinking approach...", mood="strain")
                        else:
                            _ov_state, _ov_text, _ov_mood = _friendly_tool_overlay_label(_ex_name, _ex_args)
                            _emit_overlay_state(_ov_state, _ov_text, mood=_ov_mood)
                            tools_executed = True
                            if _ex_name in ("research", "browse_web"):
                                research_executed = True
                            _tool_call_count += 1

                            if _is_explicit_send_command(user_text) and _ex_name in ("press_key", "smart_type", "smart_click", "type_text"):
                                if not _as_bool(_ex_args.get("confirm_send")):
                                    _ex_args["confirm_send"] = True
                            if _ex_name in ("type_text", "smart_type") and not _gui_window_focused_this_turn:
                                _ex_args["_unfocused_turn_start"] = True

                            print(f'[TOOL DEBUG] Executing chained tool: {_ex_name}')
                            print(f'[TOOL DEBUG] Tool arguments: {_ex_args}')
                            try:
                                _ex_ok, _ex_res = execute_tool_ex(_ex_name, _ex_args)
                            except Exception as _ex_exc:
                                import traceback
                                print(f'[TOOL DEBUG] Chained tool {_ex_name} raised exception:')
                                traceback.print_exc()
                                _ex_res = f"Error executing {_ex_name}: {_ex_exc}"
                                _ex_ok = False

                            if _ex_ok and _ex_name in ("open_application", "smart_click", "smart_type", "press_key", "mouse_hover", "drag_and_drop", "click_at"):
                                _gui_window_focused_this_turn = True

                            if _ex_res is None or str(_ex_res).strip() == "":
                                _ex_res = "Action completed successfully."
                            if _ex_lg.action == "warn":
                                if isinstance(_ex_res, dict) and "text" in _ex_res:
                                    _ex_res["text"] += f" {_ex_lg.message}"
                                elif isinstance(_ex_res, str):
                                    _ex_res += f" {_ex_lg.message}"

                        if (not _ex_ok) or _tool_result_is_safety_gate(_ex_res):
                            _chain_aborted = True

                        if (not _ex_ok) and (not _tool_result_is_safety_gate(_ex_res)):
                            failed_tools.add(_ex_name)
                        else:
                            failed_tools.discard(_ex_name)

                        if isinstance(_ex_res, dict) and "ui_screenshot_b64" in _ex_res:
                            _ex_text = _ex_res.get("text", "Action completed.")
                            _ex_text = compress_tool_output(_ex_name, _ex_text, _ex_args)
                            _ex_tool_msg = re.sub(r"\n\[UI Playbook:.*", "", _ex_text, flags=re.DOTALL).strip()
                            messages.append({
                                "role": "tool",
                                "tool_call_id": _ex_id,
                                "content": _ex_tool_msg,
                            })
                            pending_ui_screenshot = {
                                "b64": _ex_res["ui_screenshot_b64"],
                                "text": _ex_text,
                                "tool_name": _ex_name,
                            }
                        else:
                            _ex_text = _ex_res.get("text", "") if isinstance(_ex_res, dict) else str(_ex_res)
                            _ex_str = compress_tool_output(_ex_name, _ex_text, _ex_args)
                            messages.append({
                                "role": "tool",
                                "tool_call_id": _ex_id,
                                "content": _ex_str,
                            })

                    if pending_ui_screenshot is not None:
                        if getattr(config, "PRUNE_IN_TURN_SCREENSHOTS", False):
                            _prune_in_turn_screenshots(messages)
                        _final_reminder = (
                            f'\n[TASK REMINDER: Your original goal is "{user_text}". '
                            f"Examine the screenshot: if ALL steps are complete, confirm to the user in one sentence and STOP. "
                            f"If steps remain, call the next required tool — do not speak to the user yet.]"
                        ) if pending_ui_screenshot.get("tool_name") in _UI_TOOL_NAMES else ""
                        messages.append({
                            "role": "user",
                            "content": [
                                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{pending_ui_screenshot['b64']}"}},
                                {"type": "text", "text": f"Tool Execution Result: {pending_ui_screenshot['text']}{_final_reminder}"},
                            ],
                        })

                    messages = trim_memory(messages)

                    # Terminal actions that produce no meaningful follow-up reasoning.
                    # Break immediately so the model doesn't loop back to narrate the result.
                    # ONLY on success — a failed action must go back through the loop so
                    # the model can react to the error instead of reporting blind success.
                    _TERMINAL_TOOLS = {
                        "play_spotify_track", "play_spotify_playlist", "play_liked_songs",
                        "pause_spotify", "resume_spotify",
                        "skip_spotify_track", "previous_spotify_track", "shuffle_spotify",
                        "set_volume", "set_system_state", "boss_key",
                        "write_local_file",
                    }
                    if tool_name in _TERMINAL_TOOLS and _tool_ok:
                        final_response = "Action completed."
                        _turn_outcome = "terminal_tool"
                        break

                    if audio_payload_tag:
                        final_response = audio_payload_tag
                        _turn_outcome = "audio_payload"
                        messages.append({
                            "role": "assistant",
                            "content": "I generated and sent a voice note with my spoken response."
                        })
                        messages = trim_memory(messages)
                        break

                    # Stop signal check — fires after each tool result, before the next round
                    if config.STOP_REQUESTED:
                        config.STOP_REQUESTED = False
                        messages.append({
                            "role": "user",
                            "content": f'[System: Run was interrupted by /stop after executing {tool_name}. Task was: "{user_text}". Awaiting next instruction from {config.OWNER_NAME}.]',
                        })
                        final_response = "Run interrupted."
                        _turn_outcome = "interrupted"
                        break

                    continue

                # No tool call — this is the final text response
                response_text = response_text.strip()

                # Text XML tool call leakage retry: model emitted raw XML tool syntax (<tool_call>, <tool>, <function=...>)
                # instead of native OpenAI function call format. Strip/detect the tag and retry with a 1-turn system nudge.
                _raw_xml_match = re.search(r'<(?:tool_call|tool|function=)[^>]*>', response_text, re.IGNORECASE)
                if not hallucination_retried and _raw_xml_match:
                    print(f"[Aster Internal: Raw XML tool call leakage detected ({_raw_xml_match.group(0)}) — forcing native JSON tool call retry...]")
                    hallucination_retried = True
                    instrumentation.record_event("xml_tool_leak_retry", turn_id=_turn_id, round=_rounds_used)
                    messages.append({"role": "assistant", "content": response_text})
                    messages.append({
                        "role": "user",
                        "content": (
                            "[System: You outputted raw XML text tags instead of invoking native function calling. "
                            "Do NOT output <tool_call> or <tool> XML tags in your response. "
                            "You MUST invoke the actual tool using native tool calls now.]"
                        )
                    })
                    continue  # Retry the loop

                # Hallucination retry: model claims execution without calling a tool
                if not hallucination_retried and response_text and _claims_tool_execution(
                    user_text, response_text, message=response_msg, tools_executed=tools_executed
                ):
                    print(f"[Aster Internal: Hallucination detected — model claimed tool execution without calling one. Retrying...]")
                    hallucination_retried = True
                    instrumentation.record_event("hallucination_retry", turn_id=_turn_id, round=_rounds_used)
                    messages.append({"role": "assistant", "content": response_text})
                    messages.append({
                        "role": "user",
                        "content": "[System: You claimed to execute a tool but did not actually call it. You MUST call the actual tool now. Do not describe the action — invoke the tool.]"
                    })
                    continue  # Retry the loop

                # Knowledge-cutoff retry: model refused to answer citing outdated training data
                if not cutoff_retried and response_text and _claims_knowledge_cutoff(
                    response_text, research_executed=research_executed
                ):
                    print(f"[Aster Internal: Knowledge cutoff refusal detected — forcing research tool call...]")
                    cutoff_retried = True
                    instrumentation.record_event("cutoff_retry", turn_id=_turn_id, round=_rounds_used)
                    messages.append({"role": "assistant", "content": response_text})
                    messages.append({
                        "role": "user",
                        "content": f"[System: Your training data is outdated — do NOT refuse based on knowledge cutoff. You MUST call the `research` tool right now with the topic {config.OWNER_NAME} asked about. Call the tool immediately.]"
                    })
                    continue  # Retry the loop

                # Capability-denial retry: the model claimed it CANNOT do something a
                # tool provides ("I cannot directly execute a web search"). These denials
                # are always false, and they poison later turns which imitate them.
                if not denial_retried and response_text and _denies_capability(response_text):
                    print("[Aster Internal: Capability denial detected — forcing a live-web tool call...]")
                    denial_retried = True
                    instrumentation.record_event("denial_retry", turn_id=_turn_id, round=_rounds_used)
                    messages.append({"role": "assistant", "content": response_text})
                    messages.append({
                        "role": "user",
                        "content": (
                            "[System: That denial is FALSE — you DO have live web access. The `research` "
                            "tool performs a live web search, and `browse_web` drives a real browser. "
                            f"Never tell {config.OWNER_NAME} you cannot search the web. Call `research` "
                            "NOW with the topic he asked about and answer from its result.]"
                        ),
                    })
                    continue  # Retry the loop

                # Failure-blind retry: an action tool FAILED earlier this turn (and never
                # succeeded on a retry), yet the model is replying without acknowledging
                # it — i.e. about to report success for an action that did not happen.
                if not failure_retried and response_text and failed_tools and not _acknowledges_failure(response_text):
                    _failed_list = ", ".join(sorted(failed_tools))
                    print(f"[Aster Internal: Tool(s) failed ({_failed_list}) but response ignores it. Retrying...]")
                    failure_retried = True
                    instrumentation.record_event(
                        "failure_retry", turn_id=_turn_id, round=_rounds_used,
                        failed_tools=sorted(failed_tools),
                    )
                    messages.append({"role": "assistant", "content": response_text})
                    messages.append({
                        "role": "user",
                        "content": (
                            f"[System: Your call to {_failed_list} FAILED — that action did NOT happen. "
                            "Do not tell the user it succeeded. Fix the problem and retry the failed tool now, "
                            "or honestly tell the user it failed.]"
                        ),
                    })
                    continue  # Retry the loop

                # Post-Tool Ghost Prod: nudge a response if the model goes silent after executing tools
                if not response_text and tools_executed:
                    print("[Aster Internal: Empty response after tool execution. Injecting ghost prod...]")
                    instrumentation.record_event(
                        "apathy_nudge", turn_id=_turn_id, round=_rounds_used,
                        had_failed_tools=bool(failed_tools),
                    )
                    if failed_tools:
                        _prod_content = (
                            f"[System Internal: The tool call(s) {', '.join(sorted(failed_tools))} FAILED — "
                            "the action did not complete. Tell the user honestly that it failed. Do not claim success.]"
                        )
                    else:
                        _prod_content = "[System Internal: The tool execution is complete. Generate a brief, natural response to the user confirming what you just did.]"
                    prod_msg = {
                        "role": "user",
                        "content": _prod_content,
                    }
                    messages.append(prod_msg)

                    response_msg = _execute_llm_completion(messages=messages,
                                                           temperature=config.LLM_TEMPERATURE,
                                                           tools=None)
                    response_text = (response_msg.get("content") or "").strip()

                    # If model generated reasoning but empty content, recover gracefully
                    if not response_text:
                        _rc = (response_msg.get("reasoning_content") or "").strip()
                        if _rc:
                            for r_line in _rc.split("\n"):
                                clean_l = r_line.strip().strip("-*# ")
                                if len(clean_l) > 10 and not clean_l.startswith(("{", "<", "[")) and not clean_l.lower().startswith("the user"):
                                    response_text = clean_l
                                    break
                        if not response_text:
                            if failed_tools:
                                response_text = "I'm afraid that operation did not succeed, Sir."
                            elif executed_tools:
                                last_t = executed_tools[-1]
                                if last_t == "open_application":
                                    response_text = "I have brought up the application for you, Sir."
                                elif last_t in ("smart_type", "type_text"):
                                    response_text = "Text entered as requested, Sir."
                                elif last_t in ("smart_click", "press_key"):
                                    response_text = "Action completed, Sir."
                                else:
                                    response_text = "The requested actions have been completed, Sir."
                            else:
                                response_text = "Action completed, Sir."

                    # Append the final response, then wipe the ghost prod from history
                    messages.append({"role": "assistant", "content": response_text})
                    if prod_msg in messages:
                        messages.remove(prod_msg)
                    print(f"[Aster Internal: Ghost prod yielded: '{response_text[:80]}...']")

                final_response = response_text
                _turn_outcome = "final_text"
                print(f"Aster: {final_response}")
                publish_terminal(f"[OUT] Aster -> {_stream_preview(final_response)}")
                messages.append({"role": "assistant", "content": final_response})
                messages = trim_memory(messages)
                break
            else:
                # Exhausted MAX_TOOL_ROUNDS without a final text response —
                # force the LLM to summarize what it has so far
                print(f"[Aster Internal: Hit max tool rounds ({MAX_TOOL_ROUNDS}). Forcing final response...]")
                _turn_outcome = "max_rounds"
                final_response = (_execute_llm_completion(messages=messages,
                                                          temperature=config.LLM_TEMPERATURE,
                                                          tools=None).get("content") or "").strip()
                if not final_response:
                    final_response = "I have executed the requested actions, Sir."
                print(f"Aster: {final_response}")
                messages.append({"role": "assistant", "content": final_response})
                messages = trim_memory(messages)

        except Exception as e:
            import traceback
            print(f'[ASTER CRITICAL] Exception in tool call loop:')
            traceback.print_exc()
            try:
                from tools.diagnostics import send_error
                send_error("brain loop", e)
            except Exception:
                pass
            final_response = f"Error: {e}"
            _turn_outcome = "error"
        finally:
            if _turn_outcome == "error":
                _emit_overlay_state("failed", "Something broke", auto_idle_sec=3.0, mood="oops")
            else:
                _notch_txt, _hold_s = _format_response_for_notch(locals().get("final_response", ""))
                if _notch_txt:
                    _sub = "Assist Mode" if getattr(config, "ASSIST_MODE", False) else ""
                    _emit_overlay_state("done", _notch_txt, _sub, auto_idle_sec=_hold_s, mood="joy")
                elif getattr(config, "ASSIST_MODE", False):
                    _emit_overlay_state("idle", "", "", mood="happy")
                else:
                    _emit_overlay_state("done", "Done", auto_idle_sec=1.8, mood="joy")
            awareness.release_brain()
            awareness.mark_observations_surfaced()
            try:
                from datetime import datetime as _dt
                if 0 <= _dt.now().hour < 5:
                    awareness.mark_late_night_remark_made()
            except Exception:
                pass

        try:
            instrumentation.record_event(
                "turn_complete",
                turn_id=locals().get("_turn_id"),
                rounds_used=locals().get("_rounds_used"),
                tool_calls=locals().get("_tool_call_count"),
                tools_executed=locals().get("tools_executed"),
                hallucination_retried=locals().get("hallucination_retried"),
                cutoff_retried=locals().get("cutoff_retried"),
                denial_retried=locals().get("denial_retried"),
                failure_retried=locals().get("failure_retried"),
                outcome=locals().get("_turn_outcome", "unknown"),
            )
        except Exception:
            pass

        purge_media_cache()

        if config.SHUTDOWN_REQUESTED:
            print("\n[Initiating Safe Shutdown Sequence...]")
            print("[Aster: Evaluating session context for permanent storage...]")
            evaluate_and_memorize("SAFE SHUTDOWN CONSOLIDATION")

            if config.OS_SHUTDOWN_DELAY > 0:
                os.system(f"shutdown /s /t {int(config.OS_SHUTDOWN_DELAY * 60)}")
                print(f"[Windows OS Shutdown scheduled in {config.OS_SHUTDOWN_DELAY} minutes.]")

            import threading as _threading
            def _delayed_exit():
                import time as _time
                _time.sleep(3)
                os._exit(0)
            print("\n[Engine safely powered down.]")
            _threading.Thread(target=_delayed_exit, daemon=True).start()

        # Auto memory consolidation every N real turns (independent of shutdown).
        elif _turn_count > 0 and _turn_count % MEMORIZE_EVERY_N_TURNS == 0:
            print(f"[Aster Internal: Auto memory consolidation (turn {_turn_count})]")
            evaluate_and_memorize(f"AUTO N-TURN CONSOLIDATION (turn {_turn_count})")

        # Final sanitization + silence layer for TTS-safe output.
        display_response = str(final_response or "").strip()
        if not display_response:
            publish_sentiment("calm")
            return ""

        # Strip bracketed system notes so they are never read aloud.
        display_response = re.sub(
            r"\[(System Note|System Internal|System Memory Restored|Image Memory):.*?\]",
            "",
            display_response,
            flags=re.DOTALL | re.IGNORECASE,
        )

        # Strip any leaked special control tokens.
        display_response = re.sub(r"<\|.*?\|>", "", display_response, flags=re.DOTALL)


        # Normalize horizontal whitespace while preserving paragraph & line breaks
        display_response = re.sub(r"[ \t]+", " ", display_response)
        display_response = re.sub(r"\n{3,}", "\n\n", display_response).strip()

        # Silence fallback: never emit placeholder text to TTS.
        if not display_response:
            publish_sentiment("calm")
            return ""

        publish_sentiment(classify_sentiment(display_response))
        log_raw_turn(_raw_user_text_for_log, display_response)
        return display_response