"""Tests for the UIA descriptive-goal matcher (tools/locator_common.descriptive_match)
and its wiring into tools/uia.uia_locate_candidates. Pure functions on synthetic
element lists — no UIA, no screen, no LLM server."""
import pytest

import config
from tools import uia
from tools.locator_common import descriptive_match, parse_descriptive_goal

DESK = (1920, 1080)


def el(name, typ, rect, source="window"):
    return {"name": name, "type": typ, "rect": rect, "source": source}


# A Discord-like DM window: root document, a 'Direct Messages' list with rows,
# a chat area that also mentions the contact, and the message box.
DISCORD = [
    el("@ALEX", "DocumentControl", (14, 29, 1916, 1051)),
    el("Direct Messages", "ListControl", (87, 111, 381, 12392)),
    el("Direct Messages", "TextControl", (103, 305, 203, 323)),
    el("Friends", "ListItemControl", (95, 119, 381, 159)),
    el("ALEX", "ListItemControl", (95, 328, 381, 372)),
    el("ALEX (direct message)", "HyperlinkControl", (95, 329, 377, 371)),
    el("ALEX", "TextControl", (147, 339, 202, 360)),
    el("Ob, ALEX (group message), 3 Members", "HyperlinkControl", (95, 725, 377, 767)),
    el("ALEX, صديق", "TextControl", (147, 684, 236, 705)),
    el("ALEX", "ButtonControl", (461, 115, 516, 136)),          # message author
    el("ALEX", "HyperlinkControl", (616, 636, 672, 658)),       # mention in chat
    el("Message @ALEX", "EditControl", (461, 986, 1703, 1042)),
    el("Send a gift", "ButtonControl", (1720, 995, 1752, 1027)),
]
TITLE_DISCORD = "@ALEX - Discord"

SETTINGS = [
    el("System", "ListItemControl", (16, 183, 296, 219)),
    el("System", "TextControl", (60, 192, 104, 211)),
    el("System", "ButtonControl", (610, 51, 744, 95)),            # breadcrumb
    el("Sound", "ButtonControl", (760, 51, 860, 95)),
    el("Display", "ListItemControl", (607, 221, 1613, 292)),
    el("Display", "TextControl", (669, 239, 714, 258)),
    el("Monitors, brightness, night light, display profile", "TextControl", (669, 258, 926, 274)),
    el("Minimize Settings", "ButtonControl", (1780, 0, 1826, 32)),
    el("Settings", "TextControl", (48, 8, 110, 28)),
]

CALC = [
    el("Calculator", "TextControl", (40, 8, 120, 28)),
    el("Clear entry", "ButtonControl", (1347, 395, 1469, 493)),
    el("Clear", "ButtonControl", (1471, 395, 1593, 493)),
    el("One", "ButtonControl", (1223, 796, 1345, 895)),
    el("Minimize Calculator", "ButtonControl", (1700, 0, 1746, 32)),
]

NOTEPAD = [
    el("Text editor", "DocumentControl", (586, 217, 1727, 905)),
    el("Edit", "MenuItemControl", (640, 190, 680, 214)),
    el("Bold (Ctrl+B)", "ButtonControl", (900, 190, 930, 214)),
]


def match(goal, cands, title=""):
    cand, score, reason = descriptive_match(goal, cands, DESK, title)
    return (cand["name"], cand["type"]) if cand else None, reason


# ── hits ────────────────────────────────────────────────────────────────────

def test_long_goal_names_the_input_box():
    got, _ = match("the Message @ALEX input box at the bottom of the chat", DISCORD, TITLE_DISCORD)
    assert got == ("Message @ALEX", "EditControl")


def test_quoted_label_wins():
    got, _ = match('the message input box at the bottom of the Discord chat that says "Message @ALEX"',
                   DISCORD, TITLE_DISCORD)
    assert got == ("Message @ALEX", "EditControl")


def test_nested_label_and_row_are_one_target_and_row_is_picked():
    got, _ = match("System in the left navigation sidebar", SETTINGS[:2] + SETTINGS[4:], "Settings")
    assert got == ("System", "ListItemControl")


def test_context_after_preposition_is_not_the_target():
    got, _ = match("Display settings card in the System page main pane", SETTINGS, "Settings")
    assert got == ("Display", "ListItemControl")


def test_type_hint_breaks_a_same_name_tie():
    got, _ = match("the System breadcrumb at the top of the main pane (to the left of the Sound header)",
                   SETTINGS, "Settings")
    assert got == ("System", "ButtonControl")


def test_named_container_breaks_a_same_name_tie():
    got, _ = match("ALEX entry in the Direct Messages sidebar (no group member subtitle)",
                   DISCORD, TITLE_DISCORD)
    assert got is not None and got[0] in ("ALEX", "ALEX (direct message)")
    assert got[1] in ("ListItemControl", "HyperlinkControl")


def test_short_parenthetical_is_an_alias():
    got, _ = match("the CE (Clear Entry) button in Calculator", CALC, "Calculator")
    assert got == ("Clear entry", "ButtonControl")


def test_digit_matches_spelled_out_name():
    got, _ = match("the digit 1 button", CALC, "Calculator")
    assert got == ("One", "ButtonControl")


def test_more_specific_name_beats_its_subset():
    got, _ = match("the text editing area of Notepad", NOTEPAD, "Untitled - Notepad")
    assert got == ("Text editor", "DocumentControl")


def test_shortcut_suffix_in_element_name_is_ignored():
    got, _ = match("the Bold button in the formatting toolbar", NOTEPAD, "Untitled - Notepad")
    assert got == ("Bold (Ctrl+B)", "ButtonControl")


# ── refusals ────────────────────────────────────────────────────────────────

def test_same_name_in_separate_places_is_ambiguous():
    got, reason = match("System", SETTINGS, "Settings")
    assert got is None and reason.startswith("ambiguous")


def test_bare_contact_name_is_ambiguous():
    got, reason = match("ALEX", DISCORD, TITLE_DISCORD)
    assert got is None and reason.startswith("ambiguous")


def test_scattered_words_do_not_name_an_element():
    # A chat message, not the input box — 'message' and 'ALEX' are not one phrase.
    got, _ = match("the message from ALEX that says bro in the chat", DISCORD, TITLE_DISCORD)
    assert got is None


def test_app_name_alone_is_never_a_target():
    assert match("the calculator entry field", CALC, "Calculator")[0] is None
    assert match("Calculator window title bar", CALC, "Calculator")[0] is None


def test_partial_name_is_not_enough():
    # 'Send a gift' is not a Send button.
    got, _ = match("the Send button next to the message box", DISCORD, TITLE_DISCORD)
    assert got is None


def test_unreadable_script_counts_as_part_of_the_name():
    only = [el("ALEX, صديق", "ListItemControl", (95, 680, 381, 724))]
    assert match("the ALEX row in the sidebar", only, TITLE_DISCORD)[0] is None


def test_negated_words_penalise_instead_of_matching():
    dp = parse_descriptive_goal("ALEX entry in the Direct Messages sidebar (no group member subtitle)")
    assert "group" in dp["negated"] and "alex" in dp["target"]
    only = [el("ALEX (group message), 3 Members", "ListItemControl", (95, 725, 377, 767))]
    assert match("ALEX entry in the sidebar (no group member subtitle)", only, TITLE_DISCORD)[0] is None


def test_nothing_named_returns_none():
    assert match("the red notification badge on the Minecraft server icon", DISCORD, TITLE_DISCORD)[0] is None
    assert match("", DISCORD, TITLE_DISCORD)[0] is None


# ── wiring into tools/uia.uia_locate_candidates ─────────────────────────────

@pytest.fixture
def _wired(monkeypatch):
    monkeypatch.setattr(uia, "get_foreground_window_title", lambda: TITLE_DISCORD)
    import pyautogui
    monkeypatch.setattr(pyautogui, "size", lambda: DESK)


def test_uia_locate_uses_descriptive_fallback(_wired, monkeypatch):
    monkeypatch.setattr(config, "UIA_DESCRIPTIVE_MATCH", True, raising=False)
    res = uia.uia_locate_candidates("the Message @ALEX input box at the bottom of the chat", DISCORD, DESK)
    assert res and res["text"] == "Message @ALEX" and res["source"] == "uia"
    assert res["match"] == "descriptive"
    assert (res["x"], res["y"]) == (1082, 1014)


def test_flag_off_restores_old_behaviour(_wired, monkeypatch):
    monkeypatch.setattr(config, "UIA_DESCRIPTIVE_MATCH", False, raising=False)
    assert uia.uia_locate_candidates(
        "the Message @ALEX input box at the bottom of the chat", DISCORD, DESK) is None


def test_terse_goal_still_takes_the_coverage_path(_wired, monkeypatch):
    monkeypatch.setattr(config, "UIA_DESCRIPTIVE_MATCH", True, raising=False)
    res = uia.uia_locate_candidates("Friends", DISCORD, DESK)
    assert res and res["text"] == "Friends" and "match" not in res


def test_desktop_goal_never_uses_descriptive_fallback(_wired, monkeypatch):
    monkeypatch.setattr(config, "UIA_DESCRIPTIVE_MATCH", True, raising=False)
    assert uia.uia_locate_candidates(
        "the Message @ALEX shortcut on the desktop wallpaper", DISCORD, DESK) is None


# ── regressions found in the live scenario pass (2026-12-08) ────────────────

AMAZON = [
    el("Address and search bar", "EditControl", (194, 51, 1425, 75)),
    el("Search in", "ComboBoxControl", (291, 131, 539, 166)),      # department picker
    el("Search Amazon", "EditControl", (342, 132, 1441, 170)),     # the real search field
    el("Add to cart", "ButtonControl", (665, 603, 955, 633)),
    el("Add to cart", "ButtonControl", (665, 889, 955, 919)),
    el("0 items in cart", "HyperlinkControl", (1806, 126, 1890, 176)),
    el("Search", "ButtonControl", (719, 1040, 939, 1072), source="taskbar"),
]
TITLE_AMAZON = "Amazon.com : usb c cable - Google Chrome"


def test_name_ending_in_a_preposition_is_not_its_first_word():
    # Live wrong pick: 'Search in' (department picker) was taken for "the search input field".
    got, _ = match("the search input field in the Amazon header (next to the search button)",
                   AMAZON, TITLE_AMAZON)
    assert got is None or got[0] != "Search in"


def test_label_words_may_appear_in_either_order():
    got, _ = match("the Amazon search box in the header", AMAZON, TITLE_AMAZON)
    assert got == ("Search Amazon", "EditControl")


def test_repeated_control_is_ambiguous_without_an_ordinal():
    got, reason = match('the yellow "Add to cart" button under the Anker USB C cable product',
                        AMAZON, TITLE_AMAZON)
    assert got is None and reason.startswith("ambiguous")


def test_ordinal_picks_among_identical_controls():
    cand, _, _ = descriptive_match('the yellow "Add to cart" button for the first product (Anker cable)',
                                   AMAZON, DESK, TITLE_AMAZON)
    assert cand is not None and cand["name"] == "Add to cart" and cand["rect"][1] == 603
    cand, _, _ = descriptive_match('the "Add to cart" button for the second product', AMAZON, DESK, TITLE_AMAZON)
    assert cand is not None and cand["rect"][1] == 889


def test_trailing_annotation_in_a_name_is_optional():
    tree = [el("Documents (pinned)", "TreeItemControl", (63, 304, 128, 336)),
            el("Downloads (pinned)", "TreeItemControl", (63, 272, 128, 304))]
    got, _ = match("Documents in the left navigation pane of File Explorer", tree, "Home - File Explorer")
    assert got == ("Documents (pinned)", "TreeItemControl")


def test_row_is_preferred_over_its_own_subtitle():
    rows = [el("Colors", "ListItemControl", (607, 424, 1613, 495)),
            el("Colors", "TextControl", (669, 442, 709, 461)),
            el("Accent color, transparency effects, color theme", "TextControl", (669, 461, 950, 477))]
    got, _ = match("the Colors item in the Personalization page (Accent color, transparency effects, color theme)",
                   rows, "Settings")
    assert got == ("Colors", "ListItemControl")


def test_taskbar_elements_do_not_answer_in_app_goals(_wired, monkeypatch):
    monkeypatch.setattr(config, "UIA_DESCRIPTIVE_MATCH", True, raising=False)
    only_taskbar = [el("Search", "ButtonControl", (719, 1040, 939, 1072), source="taskbar"),
                    el("Unrelated", "ButtonControl", (10, 10, 60, 40))]
    assert uia._descriptive_fallback("the Search glyph button next to the results header",
                                     only_taskbar, DESK, False) is None
