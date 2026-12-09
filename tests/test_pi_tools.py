"""pi-backed file tools (tools/pi_tools.py) and the audio-tag fix in the ReAct loop."""

import shutil

import pytest

import config
import core.brain as brain
from tools import pi_tools


PI_AVAILABLE = shutil.which("node") is not None and pi_tools._pi_package_dir() is not None


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------
def test_admin_tools_offer_pi_tools_instead_of_legacy_ones():
    names = [t["function"]["name"] for t in brain.ADMIN_TOOLS]
    for n in pi_tools.PI_TOOL_NAMES:
        assert names.count(n) == 1
    for old in ("read_local_file", "write_local_file", "list_directory_tree"):
        assert old not in names


def test_schemas_are_valid_function_tools():
    for s in pi_tools.tool_schemas():
        f = s["function"]
        assert s["type"] == "function" and f["name"] in pi_tools.PI_TOOL_NAMES
        assert f["parameters"]["type"] == "object"
        for req in f["parameters"]["required"]:
            assert req in f["parameters"]["properties"]


# ---------------------------------------------------------------------------
# Guards and defaults (no sidecar needed)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("tool,args", [
    ("read", {"path": "secrets.yaml"}),
    ("read", {"path": "Aster_Vault/google_token.json"}),
    ("write", {"path": "secrets.yaml", "content": "x"}),
    ("edit", {"path": ".env.local", "edits": []}),
    ("write", {"path": ".git/config", "content": "x"}),
])
def test_guard_refuses_secrets_and_git(tool, args, monkeypatch):
    monkeypatch.setattr(pi_tools._SIDECAR, "call", lambda *a: pytest.fail("sidecar must not be called"))
    out = pi_tools.run_pi_tool(tool, args)
    assert out.startswith("FAILED")


def test_guard_allows_reading_inside_git_but_not_writing():
    assert pi_tools._guard("read", {"path": ".git/HEAD"}) is None
    assert pi_tools._guard("edit", {"path": ".git/HEAD"}) is not None


def test_default_windows_applied_only_when_absent():
    assert pi_tools._with_defaults("read", {"path": "a"})["limit"] == config.PI_READ_DEFAULT_LINES
    assert pi_tools._with_defaults("read", {"path": "a", "limit": 10})["limit"] == 10
    assert pi_tools._with_defaults("grep", {"pattern": "x"})["limit"] == 50
    assert pi_tools._with_defaults("find", {"pattern": "*"})["limit"] == 200
    assert pi_tools._with_defaults("read", {"path": "a", "offset": "12"})["offset"] == 12


def test_error_reply_becomes_failed(monkeypatch):
    monkeypatch.setattr(pi_tools._SIDECAR, "call", lambda t, a: {"ok": False, "text": "Could not find the exact text"})
    assert pi_tools.run_pi_tool("edit", {"path": "x.txt", "edits": []}).startswith("FAILED — Could not find")


def test_timeout_on_write_warns_to_reread(monkeypatch):
    def boom(t, a):
        raise TimeoutError("slow")
    monkeypatch.setattr(pi_tools._SIDECAR, "call", boom)
    out = pi_tools.run_pi_tool("write", {"path": "x.txt", "content": "y"})
    assert out.startswith("FAILED") and "Re-read" in out


def test_fallback_when_pi_unavailable(tmp_path, monkeypatch):
    f = tmp_path / "f.txt"
    f.write_text("\n".join(f"l{i}" for i in range(1, 11)), encoding="utf-8")

    def unavailable(t, a):
        raise RuntimeError("Node.js is not installed")
    monkeypatch.setattr(pi_tools._SIDECAR, "call", unavailable)
    out = pi_tools.run_pi_tool("read", {"path": str(f), "offset": 3, "limit": 2})
    assert out.startswith("l3\nl4") and "offset=5" in out and "unavailable" in out
    assert pi_tools.run_pi_tool("grep", {"pattern": "x"}).startswith("FAILED")


def test_legacy_names_route_to_pi(monkeypatch):
    seen = []
    monkeypatch.setattr(brain, "run_pi_tool", lambda t, a: seen.append((t, a)) or "ok")
    brain._execute_tool_impl("read_local_file", {"file_path": "main.py"})
    brain._execute_tool_impl("write_local_file", {"file_path": "n.txt", "content": "c"})
    brain._execute_tool_impl("list_directory_tree", {})
    assert seen == [("read", {"path": "main.py"}),
                    ("write", {"path": "n.txt", "content": "c"}),
                    ("ls", {"path": "."})]


# ---------------------------------------------------------------------------
# Audio-tag fix: file text that mentions the tag must not become a voice note
# ---------------------------------------------------------------------------
def test_only_audio_tools_can_produce_audio_payload():
    assert brain._AUDIO_PAYLOAD_TOOLS == {"generate_kokoro_voice"}
    assert "read" not in brain._AUDIO_PAYLOAD_TOOLS


def test_reading_source_with_audio_tag_text_still_gets_a_reply(monkeypatch):
    """Live bug 2026-12-09: reading brain.py (whose regexes contain the tag) ended the
    turn as a bogus voice note and Mohamed got no reply."""
    source = 'm = re.search(r"\\[NATIVE_AUDIO_PAYLOAD:(.*?)\\]", text)'
    calls = iter([
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "read", "arguments": '{"path": "core/brain.py"}'}}]},
        {"role": "assistant", "content": "It is in core/brain.py, Sir."},
    ])
    monkeypatch.setattr(brain, "_execute_llm_completion", lambda *a, **k: next(calls))
    monkeypatch.setattr(brain, "run_pi_tool", lambda t, a: source)
    monkeypatch.setattr(brain, "_session_may_hold_new_facts", lambda *a, **k: False, raising=False)
    out = brain.process_user_input("where is the audio regex?")
    assert "NATIVE_AUDIO_PAYLOAD" not in str(out)
    assert "core/brain.py" in str(out)


# ---------------------------------------------------------------------------
# Live sidecar (real pi package) — skipped when Node or pi is missing
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not PI_AVAILABLE, reason="Node or the pi package is not installed")
def test_live_sidecar_round_trip(tmp_path):
    f = tmp_path / "note.txt"
    f.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    p = str(f)
    try:
        assert pi_tools.run_pi_tool("read", {"path": p, "limit": 1}).startswith("alpha")
        ok = pi_tools.run_pi_tool("edit", {"path": p, "edits": [{"oldText": "beta", "newText": "BETA"}]})
        assert not ok.startswith("FAILED")
        assert "BETA" in f.read_text(encoding="utf-8")
        miss = pi_tools.run_pi_tool("edit", {"path": p, "edits": [{"oldText": "zeta", "newText": "x"}]})
        assert miss.startswith("FAILED")
        assert "note.txt:2" in pi_tools.run_pi_tool("grep", {"pattern": "BETA", "path": str(tmp_path)})
        assert "note.txt" in pi_tools.run_pi_tool("find", {"pattern": "*.txt", "path": str(tmp_path)})
        w = pi_tools.run_pi_tool("write", {"path": str(tmp_path / "sub" / "new.txt"), "content": "hi"})
        assert not w.startswith("FAILED") and (tmp_path / "sub" / "new.txt").read_text() == "hi"
        assert pi_tools.run_pi_tool("read", {"path": str(tmp_path / "nope.txt")}).startswith("FAILED")
    finally:
        pi_tools._SIDECAR.stop()
