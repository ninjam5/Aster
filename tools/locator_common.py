"""Shared goal-parsing and scoring for the UI element locator tracks.

Used by tools/uia.py (Track 0, accessibility tree) and tools/vision.py
(Track 1 OCR, Track 2 YOLO+caption). Kept dependency-free (stdlib only) so
either side can import it without pulling in cv2/torch/uiautomation.
"""
import difflib
import re

# Words that describe the *kind* or *position* of an element rather than its
# label. They dilute fuzzy matching ("the search bar at the top" should match
# a box labeled "Search", not a random line containing "the" and "at").
FILLER_WORDS = {
    "the", "a", "an", "of", "to", "in", "on", "at", "for", "with", "from", "by", "my",
    "button", "icon", "menu", "field", "bar", "box", "link", "tab", "option",
    "item", "element", "control", "text", "input", "area", "section",
    "screen", "window", "page", "side", "corner", "upper", "lower",
    "top", "bottom", "left", "right", "center", "middle",
    "app", "application", "shortcut", "launcher", "desktop",
    "open", "launch", "click", "find", "select", "press",
}

# Element-kind hints → UIA ControlTypeName(s) they correspond to.
TYPE_HINTS = {
    "button": {"ButtonControl", "SplitButtonControl"},
    "menu": {"MenuItemControl", "MenuControl", "MenuBarControl"},
    "tab": {"TabItemControl", "TabControl"},
    "link": {"HyperlinkControl"},
    "checkbox": {"CheckBoxControl"},
    "field": {"EditControl", "ComboBoxControl"},
    "bar": {"EditControl", "ComboBoxControl"},   # "search bar"
    "box": {"EditControl", "ComboBoxControl", "CheckBoxControl"},
    "input": {"EditControl", "ComboBoxControl"},
    "icon": {"ListItemControl", "ButtonControl"},
    "app": {"ListItemControl", "ButtonControl"},
    "application": {"ListItemControl", "ButtonControl"},
    "shortcut": {"ListItemControl", "ButtonControl"},
    "launcher": {"ListItemControl", "ButtonControl"},
}

_SPATIAL_WORDS = {
    "top": "top", "upper": "top",
    "bottom": "bottom", "lower": "bottom",
    "left": "left", "right": "right",
    "center": "center", "middle": "center",
}


def parse_goal(goal: str) -> dict:
    """Split a natural-language goal into matchable text + hints.

    Returns {raw, clean, tokens, spatial, type_hints}:
      raw              — lowercased original
      clean            — original minus filler words (falls back to raw if empty)
      tokens           — set of non-filler tokens (falls back to all tokens)
      spatial          — set like {"top", "right"} parsed from position words
      type_hints       — set of UIA ControlTypeNames implied by kind words
    """
    raw = (goal or "").lower().strip()
    words = re.findall(r"[a-z0-9']+", raw)

    spatial = {_SPATIAL_WORDS[w] for w in words if w in _SPATIAL_WORDS}
    type_hints: set = set()
    for w in words:
        type_hints |= TYPE_HINTS.get(w, set())

    content = [w for w in words if w not in FILLER_WORDS]
    if not content:  # goal was ALL filler ("the top bar") — keep everything
        content = words

    is_desktop = bool(re.search(r"\b(?:desktop|wallpaper)\b", raw))

    return {
        "raw": raw,
        "clean": " ".join(content),
        "tokens": set(content),
        "spatial": spatial,
        "type_hints": type_hints,
        "is_desktop": is_desktop,
    }


def score_text(candidate: str, parsed: dict, cand_type: str = "", cand_source: str = "") -> float:
    """Fuzzy-match a candidate label against a parsed goal → 0.0-1.0.

    Scores candidate text against the filler-stripped goal. Uses strict token
    coverage so generic container labels never hijack goals that name a specific subject.
    Prioritizes authentic desktop shortcuts and penalizes active window controls for desktop goals.
    """
    text = (candidate or "").lower().strip()
    if not text:
        return 0.0

    clean = parsed.get("clean", "")
    tokens = parsed.get("tokens", set())

    cand_words_list = re.findall(r"[a-z0-9']+", text)
    cand_clean = " ".join([w for w in cand_words_list if w not in FILLER_WORDS])

    if text == clean or (cand_clean and cand_clean == clean):
        score = 1.0
    else:
        cand_words = set(cand_words_list)
        overlap = len(cand_words & tokens) / max(len(tokens), 1)
        seq = difflib.SequenceMatcher(None, text, clean).ratio()

        # Case 2: Entire goal contained in candidate (e.g. "save" in "save as", "ob" in "ob the_ob")
        substr = 0.95 if (clean and (clean in text or clean in cand_clean)) else 0.0

        # Case 3: Candidate is a substring of goal (e.g. "Search" in "the search bar")
        if (text and text in clean and len(text) >= 2) or (cand_clean and cand_clean in clean and len(cand_clean) >= 2):
            if overlap >= 0.75:
                substr = max(substr, 0.90)
            else:
                substr = 0.0

        if overlap < 0.75 and not (clean and (clean in text or clean in cand_clean)):
            seq = min(seq, overlap * 0.70)
            token_score = overlap * 0.70
        else:
            token_score = overlap * 0.85

        score = max(seq, token_score, substr)

    # Penalize non-interactive container control types unless specifically asked for
    if cand_type in ("GroupControl", "WindowControl", "PaneControl") and not (
        parsed.get("type_hints") and cand_type in parsed["type_hints"]
    ):
        score = max(0.0, score - 0.30)

    # Control Type Disambiguation: when goal names an 'icon', 'app', 'application',
    # 'shortcut', 'launcher', or 'button', generic TextControl body text inside
    # chat/document windows must be penalized (-0.45 or rejected) so passive text
    # messages never outscore real launcher controls (ListItemControl on desktop,
    # ButtonControl/ToolBarControl on taskbar).
    raw_goal = parsed.get("raw", "")
    goal_words = set(re.findall(r"[a-z0-9']+", raw_goal.lower())) if raw_goal else set()
    if not goal_words:
        goal_words = set(re.findall(r"[a-z0-9']+", parsed.get("clean", "").lower())) | set(parsed.get("tokens", set()))

    disambig_words = {"icon", "app", "application", "shortcut", "launcher", "button"}
    if cand_type in ("TextControl", "DocumentControl", "Text") and (goal_words & disambig_words):
        score = max(0.0, score - 0.45)

    # Desktop Target Prioritization: when goal queries a desktop icon ('desktop',
    # 'on the desktop', 'desktop icon', 'desktop shortcut'), strictly prioritize
    # candidates from source == 'desktop', and heavily penalize or exclude internal
    # application window controls (such as Electron/Telegram chat text, buttons,
    # and listitems from Antigravity/Chrome/Telegram) so open application windows
    # cannot hijack desktop goals.
    is_desktop = parsed.get("is_desktop") or bool(re.search(r"\b(?:desktop|wallpaper)\b", raw_goal))
    if is_desktop:
        if cand_source == "desktop":
            score = min(1.0, score + 0.15)
        elif cand_source in ("window", "app", "taskbar") or (cand_source and cand_source != "desktop"):
            score = max(0.0, score - 0.60)

    return score


# ── Descriptive-goal matcher ────────────────────────────────────────────────
# score_text() asks "how much of the GOAL does this element name cover?". That
# works for terse goals ("Save", "the search bar") and fails for the long
# descriptions Qwen4 writes ("the Message @ALEX input box at the bottom of
# the chat"): the right element ('Message @ALEX') covers 2 of ~5 goal tokens
# and never reaches the threshold (measured 2026-12-08: 0 UIA hits in 25
# attempts, while the right element was in the tree for 13 of 16 of them).
#
# descriptive_match() asks the reverse question, conservatively:
#   precision — is the element's WHOLE name mentioned by the goal?
#   recall    — does the name cover the goal's TARGET phrase (the words before
#               the first "in/on/at/with/(..."), not just its context?
# and refuses to answer when two different on-screen elements qualify.

_DESC_STOPWORDS = {
    "the", "a", "an", "of", "to", "in", "on", "at", "for", "with", "from", "by", "my", "its",
    "and", "or", "that", "this", "is", "it", "as", "near", "into", "which", "where",
    "say", "says", "saying", "label", "labeled", "labelled", "named", "called", "show", "shows",
    "first", "second", "third", "last", "one's",
}
# Words naming the KIND of element. Never required of an element's name, but
# still count as "mentioned" when a name happens to contain them.
_DESC_KIND_WORDS = FILLER_WORDS | {
    "tile", "card", "row", "rows", "entry", "result", "results", "pane", "panel",
    "sidebar", "header", "breadcrumb", "dropdown", "list", "navigation", "nav", "main",
    "dm", "digit", "number", "key", "letter", "toggle", "switch", "checkbox", "label",
    "title", "heading", "subtitle", "avatar", "photo", "picture", "image",
    "sign", "symbol", "glyph", "arrow", "gear", "cog",
}
# A trailing parenthetical in an element NAME is an annotation, not the label:
# 'Bold (Ctrl+B)', 'Documents (pinned)', 'Alex (direct message)'.
_DESC_NAME_SUFFIX_RE = re.compile(r"\s*\([^)]*\)\s*$")
_DESC_ORDINALS = {"first": 0, "1st": 0, "topmost": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2,
                  "last": -1, "bottommost": -1}
_DESC_TYPE_HINTS = {
    "breadcrumb": {"ButtonControl", "HyperlinkControl"},
    "dm": {"ListItemControl", "HyperlinkControl"},
    "row": {"ListItemControl", "HyperlinkControl", "DataItemControl", "TreeItemControl"},
    "entry": {"ListItemControl", "HyperlinkControl", "DataItemControl", "TreeItemControl"},
    "card": {"ListItemControl", "ButtonControl", "HyperlinkControl"},
    "tile": {"ListItemControl", "ButtonControl", "HyperlinkControl"},
    "toggle": {"ButtonControl", "CheckBoxControl"},
    "switch": {"ButtonControl", "CheckBoxControl"},
}
_DESC_ARTICLES = {"the", "a", "an"}
_DESC_SPLIT_RE = re.compile(
    r"\b(?:in|on|at|inside|within|under|below|above|near|beside|next to|from|of|with|that|which|where)\b")
_DESC_NEG_RE = re.compile(r"\b(?:no|not|without|except|excluding|isn't|aren't)\b")
_DESC_RELATIONAL_RE = re.compile(
    r"\b(?:to the )?(?:left|right) of\b|\b(?:above|below|beneath|under|next to|beside)\b[^,;]*")
_DESC_DIGITS = {"0": "zero", "1": "one", "2": "two", "3": "three", "4": "four",
                "5": "five", "6": "six", "7": "seven", "8": "eight", "9": "nine"}
_DESC_CONTAINER_TYPES = {"GroupControl", "WindowControl", "PaneControl"}
_DESC_CONTEXT_CONTAINER_TYPES = {
    "ListControl", "GroupControl", "PaneControl", "ToolBarControl", "TabControl", "TreeControl",
    "MenuBarControl", "MenuControl", "TableControl", "DataGridControl",
}
_DESC_ACTIONABLE_TYPES = {
    "ButtonControl", "SplitButtonControl", "HyperlinkControl", "MenuItemControl", "TabItemControl",
    "ListItemControl", "TreeItemControl", "CheckBoxControl", "RadioButtonControl",
    "EditControl", "ComboBoxControl",
}
_DESC_PASSIVE_TYPES = {"TextControl", "Text", "ImageControl", "GroupControl", "PaneControl", "WindowControl"}
DESC_THRESHOLD = 0.75      # precision x recall the best element must reach
DESC_RIVAL_MARGIN = 0.15   # another on-screen element this close => ambiguous
_DESC_MAX_NAME_TOKENS = 8  # longer names are body text, not labels


def _desc_stem(w: str) -> str:
    w = _DESC_DIGITS.get(w, w)
    if w.endswith("'s"):
        w = w[:-2]
    # plural first, so "messages" and "message" meet at the same stem
    if w.endswith("ies") and len(w) > 4:
        w = w[:-3] + "y"
    elif w.endswith(("ses", "xes", "zes", "ches", "shes")) and len(w) > 4:
        w = w[:-2]
    elif w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        w = w[:-1]
    for suf in ("ing", "ed", "er", "or"):
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[: -len(suf)]
    return w


def _desc_tokens(text: str) -> list[str]:
    return [_desc_stem(w) for w in re.findall(r"[a-z0-9']+", (text or "").lower())]


def parse_descriptive_goal(goal: str, window_title: str = "") -> dict:
    """Split a long goal into target / alias / context / negated token sets."""
    raw = (goal or "").lower().strip()
    quoted = re.findall(r'["“]([^"”]{2,})["”]', raw)
    parens = re.findall(r"\(([^)]*)\)", raw)
    main = re.sub(r"\([^)]*\)", " ", raw)

    # Negated tokens: everything after no/not/without up to the clause end.
    negated: set = set()
    alias: set = set()
    for chunk in parens + re.split(r"[,;]", main):
        m = _DESC_NEG_RE.search(chunk)
        if m:
            negated |= set(_desc_tokens(chunk[m.end():]))
    # A SHORT parenthetical is a gloss of the label ("the CE (Clear Entry) button");
    # a long or relational one ("(to the left of the Sound header)") is context.
    for chunk in parens:
        if _DESC_NEG_RE.search(chunk) or _DESC_SPLIT_RE.search(chunk) or _DESC_RELATIONAL_RE.search(chunk):
            continue
        gloss = {t for t in _desc_tokens(chunk) if t not in _DESC_STOPWORDS}
        if 1 <= len(gloss) <= 3:
            alias |= gloss

    m = _DESC_SPLIT_RE.search(main)
    head = main[: m.start()] if (m and m.start() > 0) else main
    head = re.sub(r'["“”]', " ", head)
    drop = _DESC_STOPWORDS | {_desc_stem(k) for k in _DESC_KIND_WORDS} | _DESC_KIND_WORDS
    if quoted:
        target_list = [t for q in quoted for t in _desc_tokens(q) if t not in _DESC_STOPWORDS]
    else:
        target_list = [t for t in _desc_tokens(head) if t not in drop]
    if not target_list and m:  # the head was all kind-words — fall back to the whole main clause
        target_list = [t for t in _desc_tokens(main) if t not in drop]

    # The app's own name ("Calculator", the last " - " segment of a title) is
    # context, not a label: down-weighted, and never a target on its own.
    # Any other word of the window title (the site or page: "YouTube", a chat's
    # name) is context as well — "the YouTube search box" is labelled 'Search' —
    # but it may still be a target by itself ("the Alex row").
    app_tokens = set(_desc_tokens(re.split(r"\s[-–—|]\s", window_title or "")[-1]))
    title_tokens = set(_desc_tokens(window_title))
    weights = {t: (0.25 if t in title_tokens else 1.0) for t in target_list}
    target = set(target_list)
    if target and target <= app_tokens:
        target, weights = set(), {}
    negated -= target
    alias = alias - negated
    mentioned = (set(_desc_tokens(raw)) - negated)

    # Position words: only absolute ones, only outside parentheses.
    spatial_text = _DESC_RELATIONAL_RE.sub(" ", main)
    spatial = {_SPATIAL_WORDS[w] for w in re.findall(r"[a-z]+", spatial_text) if w in _SPATIAL_WORDS}
    words = set(re.findall(r"[a-z0-9']+", main))
    type_hints: set = set()
    for w in words:
        type_hints |= TYPE_HINTS.get(w, set()) | _DESC_TYPE_HINTS.get(w, set())

    seq = [t for t in _desc_tokens(raw) if t not in _DESC_ARTICLES]
    return {"target": target, "weights": weights, "alias": alias, "negated": negated,
            "mentioned": mentioned, "seq": seq, "spatial": spatial, "type_hints": type_hints}


def _desc_contiguous(needle: list, haystack: list) -> bool:
    """True when the needle's words sit next to each other in the haystack, in
    any order ("Amazon search box" names 'Search Amazon')."""
    n = len(needle)
    if not n:
        return False
    want = sorted(needle)
    return any(sorted(haystack[i:i + n]) == want for i in range(len(haystack) - n + 1))


def _desc_name_tokens(name: str) -> list[str]:
    """An element name's words: trailing '(annotation)' and articles removed.
    Prepositions STAY — 'Search in' (a department picker) is not 'Search'."""
    core = _DESC_NAME_SUFFIX_RE.sub("", name or "")
    toks = [t for t in _desc_tokens(core) if t not in _DESC_ARTICLES]
    return toks or [t for t in _desc_tokens(name) if t not in _DESC_ARTICLES]


def descriptive_score(name: str, cand_type: str, dparsed: dict) -> float:
    """precision x recall of one element name against a parsed descriptive goal."""
    phrase = _desc_name_tokens(name)
    if not phrase or len(phrase) > _DESC_MAX_NAME_TOKENS:
        return 0.0
    cand = set(phrase)
    # Precision: the goal must NAME the element — every word of its label
    # mentioned, and next to each other ("Message @ALEX input box"), not
    # scattered across the goal ("the message from ALEX that says...", which is
    # a chat message, not the input box). Scattered mentions are capped below
    # threshold. Words in a script the tokenizer cannot read (Arabic, CJK...)
    # are part of the name too: counted as unmatched so 'ALEX, <Arabic name>'
    # is never mistaken for plain 'ALEX'.
    unreadable = len(re.findall(r"[^\W\d_a-zA-Z]+", name or ""))
    precision = len(cand & dparsed["mentioned"]) / (len(cand) + unreadable)
    if not _desc_contiguous(phrase, dparsed["seq"]):
        precision *= 0.7
    weights = dparsed["weights"]
    total = sum(weights.values())
    if total <= 0:
        return 0.0
    # Recall may use the annotation too: 'Alex (direct message)' answers
    # "the Alex Direct Messages row" even though only 'Alex' is its label.
    # The annotation only ADDS to a label that already hits the target; it never
    # earns a match alone (a "(direct message)" row is not "the message from Alex").
    hit = sum(weights[t] for t in cand & dparsed["target"])
    if hit > 0:
        full = cand | {t for t in _desc_tokens(name) if t not in _DESC_ARTICLES}
        hit = sum(weights[t] for t in full & dparsed["target"])
    if hit > 0:
        recall = min(1.0, hit / total)
    elif dparsed["alias"] and cand <= dparsed["alias"]:
        # "the CE (Clear Entry) button": the label is the parenthetical gloss
        recall = len(cand) / len(dparsed["alias"])
    else:
        return 0.0
    score = precision * recall
    if cand & dparsed["negated"]:
        score *= 0.4
    if cand_type in _DESC_CONTAINER_TYPES and cand_type not in dparsed["type_hints"]:
        score = max(0.0, score - 0.30)
    return score


def descriptive_match(goal: str, candidates: list, desktop_size, window_title: str = "", hint_point=None):
    """Pick the element a long descriptive goal names, or None.

    `candidates` are uia-style dicts {name, type, rect, source}. Returns
    (candidate, score, reason); candidate is None on no-match or ambiguity
    (reason says which). Pure function — no UIA, no screen access.
    """
    dp = parse_descriptive_goal(goal, window_title)
    if not dp["target"]:
        return None, 0.0, "no target phrase"
    dw, dh = desktop_size if desktop_size else (0, 0)
    scored = []
    for c in candidates:
        s = descriptive_score(c.get("name", ""), c.get("type", ""), dp)
        if s <= 0:
            continue
        x1, y1, x2, y2 = c["rect"]
        s *= spatial_weight((x1 + x2) / 2, (y1 + y2) / 2, dw, dh, dp["spatial"])
        # The goal names a kind ("... box", "... menu") and this element is a
        # different actionable kind: a mild handicap, enough to lose a tie.
        if dp["type_hints"] and c.get("type") not in dp["type_hints"] and c.get("type") in _DESC_ACTIONABLE_TYPES:
            s *= 0.85
        scored.append((s, c))
    if not scored:
        return None, 0.0, "no candidate"
    scored.sort(key=lambda t: -t[0])
    best = scored[0][0]
    if best < DESC_THRESHOLD:
        return None, best, "below threshold"

    # Rivals: every element close to the best.
    rivals = [(s, c) for s, c in scored if s >= best - DESC_RIVAL_MARGIN]

    def name_set(c):
        return frozenset(_desc_name_tokens(c.get("name", "")))

    # Nested elements (a label inside its list item) are the same target;
    # separate ones make the goal ambiguous. A large container (document, pane,
    # window) never absorbs what it contains.
    max_outer = 0.06 * dw * dh if dw and dh else float("inf")

    def area(c):
        return max(1, (c["rect"][2] - c["rect"][0]) * (c["rect"][3] - c["rect"][1]))

    def inside(inner, outer):
        cx = (inner["rect"][0] + inner["rect"][2]) / 2
        cy = (inner["rect"][1] + inner["rect"][3]) / 2
        return (area(outer) <= max_outer
                and outer["rect"][0] - 4 <= cx <= outer["rect"][2] + 4
                and outer["rect"][1] - 4 <= cy <= outer["rect"][3] + 4)

    def same_target(a, b):
        return inside(a, b) or inside(b, a)

    clusters: list[list] = []
    for s, c in rivals:
        for cl in clusters:
            if any(same_target(c, o) for _, o in cl):
                cl.append((s, c))
                break
        else:
            clusters.append([(s, c)])

    # A separate element whose name is a strict subset of another's fully
    # mentioned name is the less specific reading ('Edit' menu vs 'Text editor'
    # for "the text editing area") — drop it. Only ACROSS elements: a row and
    # the subtitle inside it stay together.
    if len(clusters) > 1:
        csets = [{name_set(c) for _, c in cl} for cl in clusters]
        keep = []
        for i, cl in enumerate(clusters):
            dominated = all(any(a < b for j, other in enumerate(csets) if j != i for b in other)
                            for a in csets[i])
            if not dominated:
                keep.append(cl)
        if keep:
            clusters = keep
    if len(clusters) > 1 and dp["type_hints"]:
        hinted = [cl for cl in clusters if any(c.get("type") in dp["type_hints"] for _, c in cl)]
        if len(hinted) == 1:
            clusters = hinted
    if len(clusters) > 1:
        # "X in the Y": keep the reading that sits inside an on-screen container
        # the goal names as context (the 'Direct Messages' list, a toolbar...).
        containers = []
        for c in candidates:
            if c.get("type") not in _DESC_CONTEXT_CONTAINER_TYPES:
                continue
            ph = _desc_name_tokens(c.get("name", ""))
            if not ph or set(ph) & dp["target"] or not _desc_contiguous(ph, dp["seq"]):
                continue
            containers.append(c["rect"])

        def in_context(cl):
            for _, c in cl:
                cx = (c["rect"][0] + c["rect"][2]) / 2
                cy = (c["rect"][1] + c["rect"][3]) / 2
                if any(r[0] <= cx <= r[2] and r[1] <= cy <= r[3] for r in containers):
                    return True
            return False

        if containers:
            ctx = [cl for cl in clusters if in_context(cl)]
            if len(ctx) == 1:
                clusters = ctx
    if len(clusters) > 1:
        # The same control repeated down a list ('Add to cart' on every result):
        # an ordinal in the goal ("for the first product") picks by reading order.
        ordinal = next((_DESC_ORDINALS[w] for w in re.findall(r"[a-z0-9]+", (goal or "").lower())
                        if w in _DESC_ORDINALS), None)
        names = {name_set(c) for cl in clusters for _, c in cl}
        if ordinal is not None and len(names) == 1:
            ordered = sorted(clusters, key=lambda cl: (min(c["rect"][1] for _, c in cl),
                                                       min(c["rect"][0] for _, c in cl)))
            if -len(ordered) <= ordinal < len(ordered):
                clusters = [ordered[ordinal]]
    if len(clusters) > 1 and hint_point is not None:
        # The caller knows roughly WHERE the target is (the model read a point off
        # its screenshot): of several elements that all carry the right name, take
        # the one that point is on. Two independent signals have to agree.
        hx, hy = hint_point
        on = [cl for cl in clusters
              if any(c["rect"][0] - 12 <= hx <= c["rect"][2] + 12 and c["rect"][1] - 12 <= hy <= c["rect"][3] + 12
                     for _, c in cl)]
        if len(on) == 1:
            clusters = on
    if len(clusters) > 1:
        return None, best, f"ambiguous ({len(clusters)} separate elements)"

    def pick_key(item):
        s, c = item
        hinted = c.get("type") in dp["type_hints"]
        active = c.get("type") not in _DESC_PASSIVE_TYPES
        return (hinted, active, s)

    # Rivals within the margin only decide whether the goal is ambiguous; the
    # element actually returned must clear the threshold on its own score.
    qualified = [(s, c) for s, c in clusters[0] if s >= DESC_THRESHOLD]
    if not qualified:
        return None, max(s for s, _ in clusters[0]), "below threshold"
    s, c = max(qualified, key=pick_key)
    return c, min(1.0, s), "ok"


def spatial_weight(cx: float, cy: float, screen_w: int, screen_h: int, spatial: set) -> float:
    """Soft position prior: 1.0 when the point agrees with every spatial hint
    in the goal, 0.8 when it contradicts one. No hints → always 1.0."""
    if not spatial or screen_w <= 0 or screen_h <= 0:
        return 1.0
    checks = {
        "top": cy < screen_h / 3,
        "bottom": cy > screen_h * 2 / 3,
        "left": cx < screen_w / 3,
        "right": cx > screen_w * 2 / 3,
        "center": (screen_w / 4 < cx < screen_w * 3 / 4) and (screen_h / 4 < cy < screen_h * 3 / 4),
    }
    return 1.0 if all(checks.get(h, True) for h in spatial) else 0.8
