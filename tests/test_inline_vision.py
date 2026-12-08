"""Tests for inline vision (runtime.inline_vision) and the displacement prune
(runtime.prune_on_displacement): the model clicks from the screenshot it already
has, screen reads stay in the main conversation, and a model-supplied point is
only used while that screenshot is still current. No LLM server, no real screen."""
import numpy as np
import pytest

import config
import core.brain as brain
from tools.locator_common import descriptive_match

DESK = (1920, 1080)


def img_msg(text):
    return {"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
        {"type": "text", "text": text},
    ]}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(config, "INLINE_VISION", True, raising=False)
    monkeypatch.setattr(config, "PRUNE_ON_DISPLACEMENT", True, raising=False)
    monkeypatch.setattr(brain.pyautogui, "size", lambda: DESK)
    brain._reset_screenshot_refs()
    yield
    brain._reset_screenshot_refs()


# ── displacement prune ──────────────────────────────────────────────────────

def test_prune_keeps_the_newest_screenshot():
    msgs = [{"role": "system", "content": "sys"},
            img_msg("Tool Execution Result: clicked A"),
            {"role": "assistant", "content": None},
            img_msg("Tool Execution Result: clicked B"),
            img_msg("Tool Execution Result: clicked C")]
    assert brain._prune_in_turn_screenshots(msgs, keep_last=1) == 2
    assert isinstance(msgs[1]["content"], str) and msgs[1]["content"].startswith("[Previous screen archived]")
    assert isinstance(msgs[3]["content"], str)
    assert isinstance(msgs[4]["content"], list)          # newest still an image


def test_prune_default_archives_everything_as_before():
    msgs = [{"role": "system", "content": "sys"}, img_msg("Tool Execution Result: x"),
            img_msg("Tool Execution Result: y")]
    assert brain._prune_in_turn_screenshots(msgs) == 2
    assert all(isinstance(m["content"], str) for m in msgs[1:])


def test_prune_never_touches_user_images():
    msgs = [{"role": "system", "content": "sys"}, img_msg("look at this photo"),
            img_msg("Tool Execution Result: x")]
    assert brain._prune_in_turn_screenshots(msgs, keep_last=0) == 1
    assert isinstance(msgs[1]["content"], list)


def test_side_call_flag_tracks_who_spoke_last(monkeypatch):
    class R:
        status_code = 200
        text = "{}"
        def raise_for_status(self): pass
        def json(self): return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
    monkeypatch.setattr(brain._LLM_SESSION, "post", lambda *a, **k: R())
    brain._execute_llm_completion(messages=[{"role": "user", "content": "hi"}])
    assert brain._side_call_since_main is True
    brain._execute_llm_completion(messages=[{"role": "user", "content": "hi"}], main_conversation=True)
    assert brain._side_call_since_main is False


# ── point parsing ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("value,expected", [
    ([500, 250], (500.0, 250.0)),
    ("[10, 990]", (10.0, 990.0)),
    ({"x": 1, "y": 2}, (1.0, 2.0)),
    ([1200, 5], None),
    ([-1, 5], None),
    ("nonsense", None),
    (None, None),
    ([5], None),
])
def test_parse_norm_point(value, expected):
    assert brain._parse_norm_point(value) == expected


# ── staleness guard ─────────────────────────────────────────────────────────

def _frame(fill=50):
    return np.full((135, 240), fill, dtype=np.uint8)


def _view(monkeypatch, ref_frame, now_frame, ref_title="App", now_title="App"):
    monkeypatch.setattr(brain, "capture_screen_small_gray", lambda *a, **k: ref_frame)
    brain._note_screenshot_ref(ref_title)
    brain._promote_model_view()
    monkeypatch.setattr(brain, "capture_screen_small_gray", lambda *a, **k: now_frame)
    monkeypatch.setattr(brain, "get_foreground_window_title", lambda: now_title)


def test_point_rejected_without_a_screenshot_this_turn():
    ok, why = brain._point_is_current(960, 540)
    assert not ok and "no screenshot" in why


def test_point_rejected_until_the_model_has_seen_the_screenshot(monkeypatch):
    monkeypatch.setattr(brain, "capture_screen_small_gray", lambda *a, **k: _frame())
    brain._note_screenshot_ref("App")           # captured, but no main completion sent yet
    assert brain._point_is_current(960, 540)[0] is False


def test_point_accepted_when_screen_unchanged(monkeypatch):
    _view(monkeypatch, _frame(), _frame())
    assert brain._point_is_current(960, 540) == (True, "ok")


def test_point_rejected_when_foreground_window_changed(monkeypatch):
    _view(monkeypatch, _frame(), _frame(), ref_title="Chrome", now_title="Discord")
    ok, why = brain._point_is_current(960, 540)
    assert not ok and "foreground window changed" in why


def test_point_rejected_when_screen_changed_around_it(monkeypatch):
    now = _frame()
    now[60:76, 112:128] = 250                    # a popup appeared right where the point is
    _view(monkeypatch, _frame(), now)
    ok, why = brain._point_is_current(960, 540)
    assert not ok and "changed around that point" in why


def test_point_survives_a_change_elsewhere_on_screen(monkeypatch):
    now = _frame()
    now[0:8, 0:8] = 250                          # a clock ticking in the far corner
    _view(monkeypatch, _frame(), now)
    assert brain._point_is_current(960, 540)[0] is True


def test_end_of_turn_clears_the_reference(monkeypatch):
    _view(monkeypatch, _frame(), _frame())
    brain._reset_screenshot_refs()
    assert brain._point_is_current(960, 540)[0] is False


# ── locate decision ─────────────────────────────────────────────────────────

def test_no_point_means_the_ordinary_locate(monkeypatch):
    seen = {}
    monkeypatch.setattr(brain, "locate_ui_element_ex", lambda goal, **k: seen.setdefault("k", k) or {"x": 1, "y": 2})
    brain._locate_for_action("the Save button", {})
    assert seen["k"] == {}                       # vision allowed, no point


def test_current_point_tries_uia_then_uses_the_point(monkeypatch):
    _view(monkeypatch, _frame(), _frame())
    calls = []
    monkeypatch.setattr(brain, "locate_ui_element_ex", lambda goal, **k: calls.append(k) or None)
    loc = brain._locate_for_action("the blue banner", {"point": [500, 500]})
    assert calls == [{"allow_vision": False, "point": (960, 540)}]
    assert loc == {"x": 960, "y": 540, "source": "model-point", "text": "the blue banner", "score": 0.8}


def test_uia_wins_over_the_point_when_it_names_the_control(monkeypatch):
    _view(monkeypatch, _frame(), _frame())
    uia_hit = {"x": 10, "y": 20, "source": "uia", "text": "Save", "score": 1.0}
    monkeypatch.setattr(brain, "locate_ui_element_ex", lambda goal, **k: uia_hit)
    assert brain._locate_for_action("the Save button", {"point": [500, 500]}) is uia_hit


def test_stale_point_falls_back_to_a_fresh_look(monkeypatch):
    _view(monkeypatch, _frame(), _frame(), ref_title="Chrome", now_title="Discord")
    calls = []
    monkeypatch.setattr(brain, "locate_ui_element_ex", lambda goal, **k: calls.append(k) or {"x": 5, "y": 6})
    assert brain._locate_for_action("the Save button", {"point": [500, 500]}) == {"x": 5, "y": 6}
    assert calls == [{}]                         # full locate, vision allowed, point dropped


def test_flag_off_ignores_the_point(monkeypatch):
    monkeypatch.setattr(config, "INLINE_VISION", False, raising=False)
    _view(monkeypatch, _frame(), _frame())
    calls = []
    monkeypatch.setattr(brain, "locate_ui_element_ex", lambda goal, **k: calls.append(k) or None)
    assert brain._locate_for_action("x", {"point": [500, 500]}) is None
    assert calls == [{}]


# ── the point as a tie-breaker between same-named UIA elements ──────────────

def _el(name, typ, rect):
    return {"name": name, "type": typ, "rect": rect, "source": "window"}


def test_hint_point_picks_among_identical_controls():
    two = [_el("Add to cart", "ButtonControl", (665, 603, 955, 633)),
           _el("Add to cart", "ButtonControl", (665, 889, 955, 919))]
    goal = 'the yellow "Add to cart" button under the Anker cable'
    assert descriptive_match(goal, two, DESK, "Shop")[0] is None
    cand, _, _ = descriptive_match(goal, two, DESK, "Shop", hint_point=(800, 900))
    assert cand is not None and cand["rect"][1] == 889


def test_hint_point_off_every_element_stays_ambiguous():
    two = [_el("Add to cart", "ButtonControl", (665, 603, 955, 633)),
           _el("Add to cart", "ButtonControl", (665, 889, 955, 919))]
    cand, _, reason = descriptive_match('the "Add to cart" button', two, DESK, "Shop", hint_point=(100, 100))
    assert cand is None and reason.startswith("ambiguous")


# ── screen reads stay in the main conversation ──────────────────────────────

def test_look_at_screen_attaches_instead_of_calling_the_llm(monkeypatch):
    monkeypatch.setattr(brain, "capture_screen_base64", lambda *a, **k: "QUJD")
    monkeypatch.setattr(brain, "capture_screen_small_gray", lambda *a, **k: _frame())
    monkeypatch.setattr(brain, "get_foreground_window_title", lambda: "App")
    monkeypatch.setattr(brain, "get_active_playbook_hint", lambda **k: "")

    def boom(*a, **k):
        raise AssertionError("look_at_screen must not make a separate completion")
    monkeypatch.setattr(brain, "_execute_llm_completion", boom)
    out = brain._execute_tool_impl("look_at_screen", {})
    assert isinstance(out, dict) and out["ui_screenshot_b64"] == "QUJD"


def test_zoom_with_box_attaches_the_crop(monkeypatch):
    monkeypatch.setattr(brain, "zoom_crop_b64", lambda box: "Q1JPUA==")
    monkeypatch.setattr(brain, "zoom_and_read_region",
                        lambda r: (_ for _ in ()).throw(AssertionError("no side call expected")))
    out = brain._execute_tool_impl("zoom_and_read", {"region": "the clock", "box": [900, 950, 1000, 1000]})
    assert isinstance(out, dict) and out["ui_screenshot_b64"] == "Q1JPUA=="


def test_zoom_without_box_asks_for_one_instead_of_a_side_call(monkeypatch):
    monkeypatch.setattr(brain, "capture_screen_base64", lambda *a, **k: "U0NS")
    monkeypatch.setattr(brain, "capture_screen_small_gray", lambda *a, **k: _frame())
    monkeypatch.setattr(brain, "get_foreground_window_title", lambda: "App")
    monkeypatch.setattr(brain, "get_active_playbook_hint", lambda **k: "")
    monkeypatch.setattr(brain, "zoom_and_read_region",
                        lambda r: (_ for _ in ()).throw(AssertionError("no side call expected")))
    out = brain._execute_tool_impl("zoom_and_read", {"region": "the clock"})
    assert isinstance(out, dict) and out["ui_screenshot_b64"] == "U0NS" and "box=" in out["text"]


def test_zoom_without_box_keeps_the_old_path_when_flag_is_off(monkeypatch):
    monkeypatch.setattr(config, "INLINE_VISION", False, raising=False)
    monkeypatch.setattr(brain, "zoom_and_read_region", lambda r: "12:45")
    assert brain._execute_tool_impl("zoom_and_read", {"region": "the clock"}) == "12:45"


def test_coverage_match_of_the_wrong_kind_is_rejected(monkeypatch):
    # Live wrong pick: "Google search box" matched the BUTTON 'Ask AI Mode in Google Search'.
    from tools import uia
    monkeypatch.setattr(uia, "get_foreground_window_title", lambda: "New Tab - Google Chrome")
    page = [_el("Ask AI Mode in Google Search", "ButtonControl", (1230, 359, 1323, 395)),
            _el("Search by voice", "ButtonControl", (1147, 359, 1174, 395)),
            _el("Address and search bar", "EditControl", (158, 51, 1600, 75))]
    assert uia.uia_locate_candidates("Google search box", page, DESK) is None
    # an exact name is still trusted even when the kind word differs
    exact = [_el("Search", "ButtonControl", (100, 100, 200, 130))]
    res = uia.uia_locate_candidates("Search box", exact, DESK)
    assert res and res["text"] == "Search"


def test_zoom_crop_rejects_bad_boxes():
    from tools.vision import zoom_crop_b64
    assert zoom_crop_b64([0, 0, 2000, 10]) is None
    assert zoom_crop_b64("garbage") is None
    assert zoom_crop_b64(None) is None
