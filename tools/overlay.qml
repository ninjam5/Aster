import QtQuick
import QtQuick.Controls

Item {
    id: rootOverlay
    anchors.fill: parent

    // =========================================================================
    // COLOR PALETTE — OpenCharm Coal / True Black + Legacy Cyan Compatibility
    // =========================================================================
    readonly property color colNeonCyan: "#00F0FF"
    readonly property color colElectricBlue: "#38BDF8"
    readonly property color colDeepBlue: "#0EA5E9"
    readonly property color colDarkGlass: "#EB050506"
    readonly property color colBorderCyan: "#6600F0FF"
    readonly property color colFillCyan: "#1A00F0FF"
    readonly property color colTextWhite: "#F4F3EE"
    readonly property color colTextMuted: "#8A8A8A"

    readonly property color colTrueBlack: "#000000"
    readonly property color colCoalBorder: "#2B2C30"
    readonly property color colWarmWhite: "#F4F3EE"
    readonly property color colSignalOrange: "#FF5A1F"

    readonly property var charmPalettes: ({
        "coal":   { shell: "#2B2C30", glyph: "#F4F3EE", accent: "#FF5A1F", fill: "#22F4F3EE", text: "#F4F3EE" },
        "white":  { shell: "#FFFFFF", glyph: "#F4F3EE", accent: "#F4F3EE", fill: "#22F4F3EE", text: "#F4F3EE" },
        "cobalt": { shell: "#4574FF", glyph: "#9DB6FF", accent: "#4574FF", fill: "#224574FF", text: "#F4F3EE" },
        "lime":   { shell: "#BDEB4E", glyph: "#D6F78A", accent: "#BDEB4E", fill: "#22BDEB4E", text: "#F4F3EE" },
        "lilac":  { shell: "#B39BFA", glyph: "#D2C4FF", accent: "#B39BFA", fill: "#22B39BFA", text: "#F4F3EE" },
        "sun":    { shell: "#FFCD5C", glyph: "#FFDF93", accent: "#FFCD5C", fill: "#22FFCD5C", text: "#F4F3EE" },
        "cyan":   { shell: "#00F0FF", glyph: "#00F0FF", accent: "#38BDF8", fill: "#1A00F0FF", text: "#F8FAFC" }
    })

    // =========================================================================
    // STATE PROPERTIES (isIdle stays within top 40 lines per test contract)
    // =========================================================================
    property string islandState: "idle"     // "idle", "listening", "thinking", "locating", "acting", "speaking", "assist", "needs_you", "done", "stuck", "failed", "noted", "learned", "asleep"
    readonly property bool isIdle: (islandState === "idle")
    property string statusText: ""
    property string subText: ""
    property bool assistModeActive: false
    property bool idleAutoHide: false       // Sleek mini-pill stays docked at top by default
    property int idleAutoHideMs: 15000      // 15 seconds grace period when idle auto-hide is enabled
    property bool islandHidden: false

    // OpenCharm identity & procedural face properties
    property string charmMood: "neutral"
    property string charmColorId: "coal"
    property real voiceLevel: 0.0
    property bool mouseNearNotch: false
    property real mouseNotchX: 960
    property real mouseNotchY: 0
    property string notchShelfText: ""
    property string clockString: Qt.formatTime(new Date(), "hh:mm")

    readonly property var activePalette: charmPalettes[charmColorId] ? charmPalettes[charmColorId] : charmPalettes.coal
    readonly property color colActiveGlyph: activePalette.glyph
    readonly property color colActiveAccent: activePalette.accent
    readonly property color colActiveBorder: activePalette.shell
    readonly property color colActiveFill: activePalette.fill
    readonly property color colHudGlass: (charmColorId === "cyan") ? "#E8080D16" : "#EB050506"

    readonly property color colListeningBlue: "#3B82F6"
    readonly property color colListeningBlueSoft: "#60A5FA"

    readonly property bool isListeningBlue: (islandState === "listening")
    readonly property bool isAskRing: (charmMood === "ask" || islandState === "needs_you" || (islandState === "assist" && highlightModel.count > 0))
    readonly property bool isOrangeMode: (!isListeningBlue && (assistModeActive || isAskRing))
    readonly property bool isAlertOrDoneState: (
        (islandState === "done" && statusText !== "") ||
        islandState === "needs_you" ||
        islandState === "failed" ||
        islandState === "stuck"
    )
    readonly property bool isExpanded: (mouseNearNotch || notchShelfText !== "" || isAlertOrDoneState)

    // OpenCharm 22 Moods Definition
    readonly property var charmFaces: ({
        "neutral":   { t: "Neutral",   l: "o", r: "o", m: "",  gx: 0,    gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: 0,  fx: "" },
        "happy":     { t: "Happy",     l: "^", r: "^", m: "",  gx: 0,    gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: 0,  fx: "" },
        "joy":       { t: "Joy",       l: "^", r: "^", m: "v", gx: 0,    gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1.06, sr: 1.06, tilt: 0,  fx: "" },
        "cute":      { t: "Cute",      l: "^", r: "^", m: "w", gx: 0,    gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: 0,  fx: "" },
        "wink":      { t: "Wink",      l: "^", r: "−", m: "",  gx: 0,    gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: -5, fx: "" },
        "loved":     { t: "Loved",     l: "♥", r: "♥", m: "",  gx: 0,    gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 0.9,  sr: 0.9,  tilt: 0,  fx: "" },
        "listening": { t: "Listening", l: "O", r: "O", m: "",  gx: 0,    gy: -0.03, dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: 0,  fx: "" },
        "thinking":  { t: "Thinking",  l: "o", r: "o", m: "_", gx: 0.05, gy: -0.04, dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: 5,  fx: "cursor" },
        "focused":   { t: "Focused",   l: "−", r: "−", m: "",  gx: 0,    gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 9, rr: -9, sl: 1,    sr: 1,    tilt: 0,  fx: "" },
        "curious":   { t: "Curious",   l: "o", r: "•", m: "",  gx: 0.02, gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1.15, sr: 1,    tilt: -8, fx: "" },
        "confused":  { t: "Confused",  l: "o", r: "O", m: "",  gx: 0,    gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: 7,  fx: "" },
        "surprised": { t: "Surprised", l: "O", r: "O", m: "o", gx: 0,    gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: 0,  fx: "" },
        "doubtful":  { t: "Doubtful",  l: "¬", r: "¬", m: "",  gx: 0.06, gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: 0,  fx: "" },
        "unamused":  { t: "Unamused",  l: "−", r: "−", m: "_", gx: 0,    gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: 0,  fx: "" },
        "strain":    { t: "Strain",    l: ">", r: "<", m: "",  gx: 0,    gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: 0,  fx: "" },
        "sad":       { t: "Sad",       l: "T", r: "T", m: "",  gx: 0,    gy: 0.02,  dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: 0,  fx: "" },
        "oops":      { t: "Oops",      l: "x", r: "x", m: "",  gx: 0,    gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: 0,  fx: "" },
        "dizzy":     { t: "Dizzy",     l: "@", r: "@", m: "",  gx: 0,    gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: 10, fx: "spin" },
        "sleepy":    { t: "Sleepy",    l: "−", r: "−", m: "",  gx: 0,    gy: 0,     dy: 0.04, dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: 0,  fx: "z" },
        "learned":   { t: "Learned",   l: "*", r: "*", m: "v", gx: 0,    gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1.1,  sr: 1.1,  tilt: 0,  fx: "" },
        "money":     { t: "Money",     l: "$", r: "$", m: "",  gx: 0,    gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: 0,  fx: "" },
        "ask":       { t: "Needs you", l: "o", r: "o", m: "?", gx: 0,    gy: 0,     dy: 0,    dl: 0, dr: 0, rl: 0, rr: 0,  sl: 1,    sr: 1,    tilt: 0,  fx: "ask" }
    })

    readonly property var currentFace: charmFaces[charmMood] ? charmFaces[charmMood] : charmFaces.neutral
    readonly property var mouthFlapFrames: ["o", "−", "O", "o", "−"]

    // Procedural "Alive" Animation State
    property bool isBlinking: false
    property bool doubleBlinkPending: false
    property real lookTargetX: 0.0
    property real lookTargetY: 0.0
    property real lookX: lookTargetX
    property real lookY: lookTargetY
    property real breathPhase: 0.0
    property real breathOffset: 0.0
    property real popScale: 1.0
    property real squishX: 1.0
    property real squishY: 1.0
    property real spinAngle: 0.0
    property real zPhase: 0.0
    property bool cursorBlinkOn: true
    property string activeMouthFlap: ""
    property int mouthFlapIdx: 0
    property string fullTypeTarget: ""
    property string typedStatusText: ""
    property int typeCharIndex: 0

    Behavior on lookX { NumberAnimation { duration: 150; easing.type: Easing.OutQuad } }
    Behavior on lookY { NumberAnimation { duration: 150; easing.type: Easing.OutQuad } }

    // Ghost cursor properties
    property real ghostX: width > 0 ? width / 2 : 960
    property real ghostY: 28
    property real ghostTargetX: -100
    property real ghostTargetY: -100
    property string ghostLabel: ""
    property real ghostOpacity: 0.0
    property int ghostDurationMs: 380
    property bool ghostPulseOnArrival: false

    Component.onCompleted: {
        ghostX = width > 0 ? width / 2 : 960;
        ghostY = 28;
        if (islandState === "idle" && idleAutoHide && !assistModeActive) {
            idleAutoHideTimer.restart();
        }
    }

    // Pulse target properties
    property real pulseX: 0
    property real pulseY: 0
    property string pulseLabel: ""

    // =========================================================================
    // HIGHLIGHT MODEL
    // =========================================================================
    ListModel {
        id: highlightModel
    }

    // =========================================================================
    // TIMERS & PROCEDURAL LIFE ENGINE (tokens.json timings)
    // =========================================================================
    // Auto-idle timer (for transitions back to idle after auto_idle_sec)
    Timer {
        id: autoIdleTimer
        repeat: false
        onTriggered: {
            setIsland("idle", "", "", 0);
        }
    }

    // Auto-hide timer for Top Dynamic Island when idle
    Timer {
        id: idleAutoHideTimer
        interval: idleAutoHideMs
        repeat: false
        onTriggered: {
            // NEVER hide the island when Assist Mode is active, hovered, or auto-hide is disabled!
            if (islandState === "idle" && !assistModeActive && !mouseNearNotch && idleAutoHide) {
                islandHidden = true;
            }
        }
    }

    // Live clock update (every 15s)
    Timer {
        id: clockTimer
        interval: 15000
        repeat: true
        running: true
        onTriggered: {
            clockString = Qt.formatTime(new Date(), "hh:mm");
        }
    }

    // Procedural Blink Timer (120ms quick, occasional double or 320ms slow blink)
    Timer {
        id: blinkTriggerTimer
        interval: 2800
        repeat: false
        running: true
        onTriggered: {
            if (currentFace.fx !== "z" && currentFace.fx !== "spin") {
                var r = Math.random() * 100;
                var dur = (r >= 22 && r < 32) ? 320 : 120;
                doubleBlinkPending = (!doubleBlinkPending && r < 22);
                isBlinking = true;
                blinkEndTimer.interval = dur;
                blinkEndTimer.restart();
            } else {
                blinkTriggerTimer.interval = 2600;
                blinkTriggerTimer.restart();
            }
        }
    }

    Timer {
        id: blinkEndTimer
        interval: 120
        repeat: false
        onTriggered: {
            isBlinking = false;
            if (doubleBlinkPending) {
                doubleBlinkPending = false;
                blinkTriggerTimer.interval = 140;
            } else {
                blinkTriggerTimer.interval = 2400 + Math.random() * 3400;
            }
            blinkTriggerTimer.restart();
        }
    }

    // Procedural Breathing (~25 fps sine wave; deeper/slower asleep)
    Timer {
        id: breathTimer
        interval: 40
        repeat: true
        running: true
        onTriggered: {
            var period = (currentFace.fx === "z") ? 6400.0 : 4200.0;
            breathPhase = (breathPhase + 40.0) % 640000;
            var amp = (currentFace.fx === "z") ? 0.55 : 0.35;
            breathOffset = Math.sin((2.0 * Math.PI * breathPhase) / period) * amp * 4.0;
            if (currentFace.fx === "spin") {
                spinAngle = (spinAngle + (360.0 * 40.0 / 1100.0)) % 360.0;
            } else if (spinAngle !== 0.0) {
                spinAngle = 0.0;
            }
            if (currentFace.fx === "z") {
                zPhase = ((breathPhase % 2400.0) / 2400.0);
            }
        }
    }

    // Procedural Glance & Cursor Gaze Tracker
    Timer {
        id: glanceTimer
        interval: 1800
        repeat: false
        running: true
        onTriggered: {
            updateGazeTarget();
            var ponder = (charmMood === "thinking");
            glanceTimer.interval = ponder ? (1600 + Math.random() * 1600) : (1100 + Math.random() * 2200);
            glanceTimer.restart();
        }
    }

    // Thinking Cursor Blink Timer (500ms)
    Timer {
        id: cursorBlinkTimer
        interval: 500
        repeat: true
        running: currentFace.fx === "cursor" || isTypingActive
        onTriggered: {
            cursorBlinkOn = !cursorBlinkOn;
        }
    }

    readonly property bool isTypingActive: (isExpanded && fullTypeTarget !== "" && typedStatusText.length < fullTypeTarget.length)

    // Typewriter Text & Mouth Flap Timer (22ms per char, 110ms mouth flap)
    Timer {
        id: typewriterTimer
        interval: 22
        repeat: true
        running: false
        onTriggered: {
            if (typeCharIndex < fullTypeTarget.length) {
                typeCharIndex += 1;
                typedStatusText = fullTypeTarget.slice(0, typeCharIndex);
                if (islandState === "speaking" || islandState === "done" || islandState === "assist" || islandState === "needs_you") {
                    mouthFlapIdx = (Math.floor((typeCharIndex * 22) / 110)) % mouthFlapFrames.length;
                    activeMouthFlap = mouthFlapFrames[mouthFlapIdx];
                }
            } else {
                typewriterTimer.stop();
                activeMouthFlap = "";
            }
        }
    }

    // Pop Animation on Mood Change (320ms OutBack)
    SequentialAnimation {
        id: popAnim
        NumberAnimation { target: rootOverlay; property: "popScale"; from: 0.72; to: 1.0; duration: 320; easing.type: Easing.OutBack }
    }

    // Squish Squash-and-Bounce Animation (520ms damped spring)
    SequentialAnimation {
        id: squishAnim
        ParallelAnimation {
            NumberAnimation { target: rootOverlay; property: "squishX"; to: 1.12; duration: 90; easing.type: Easing.OutQuad }
            NumberAnimation { target: rootOverlay; property: "squishY"; to: 0.78; duration: 90; easing.type: Easing.OutQuad }
        }
        ParallelAnimation {
            NumberAnimation { target: rootOverlay; property: "squishX"; to: 0.96; duration: 150; easing.type: Easing.InOutQuad }
            NumberAnimation { target: rootOverlay; property: "squishY"; to: 1.07; duration: 150; easing.type: Easing.InOutQuad }
        }
        ParallelAnimation {
            NumberAnimation { target: rootOverlay; property: "squishX"; to: 1.0; duration: 240; easing.type: Easing.OutElastic }
            NumberAnimation { target: rootOverlay; property: "squishY"; to: 1.0; duration: 240; easing.type: Easing.OutElastic }
        }
    }

    // Auto-fade timer for Ghost Cursor
    Timer {
        id: ghostAutoHideTimer
        interval: 4000
        repeat: false
        onTriggered: {
            if (highlightModel.count === 0) {
                ghostOpacity = 0.0;
                updateGazeTarget();
            }
        }
    }

    // Auto-clear timer for Highlights
    Timer {
        id: highlightTimer
        repeat: false
        onTriggered: {
            clearHighlights();
        }
    }

    // =========================================================================
    // PUBLIC API / CONTROL FUNCTIONS
    // =========================================================================
    function updateGazeTarget() {
        var sw = rootOverlay.width > 0 ? rootOverlay.width : 1920;
        var sh = rootOverlay.height > 0 ? rootOverlay.height : 1080;
        if (ghostOpacity > 0.05 && ghostTargetX >= 0) {
            var gxNorm = ((ghostTargetX / sw) - 0.5) * 2.8;
            var gyNorm = (ghostTargetY / sh) * 2.2;
            lookTargetX = Math.max(-1.4, Math.min(1.4, gxNorm));
            lookTargetY = Math.max(-1.4, Math.min(1.4, gyNorm));
            return;
        }
        if (mouseNearNotch) {
            var mxNorm = ((mouseNotchX - (sw / 2)) / 180.0) * 1.2;
            var myNorm = (mouseNotchY / 110.0) * 0.9;
            lookTargetX = Math.max(-1.2, Math.min(1.2, mxNorm));
            lookTargetY = Math.max(-0.4, Math.min(1.2, myNorm));
            return;
        }
        if (charmMood === "thinking") {
            lookTargetX = (lookTargetX > 0 ? -0.6 : 0.6) * (0.6 + Math.random() * 0.4);
            lookTargetY = -0.9 + Math.random() * 0.4;
            return;
        }
        lookTargetX = (Math.random() * 2.0) - 1.0;
        lookTargetY = (Math.random() * 2.0) - 1.0;
    }

    function resolveMoodForState(stateName) {
        var s = (stateName || "idle").toLowerCase();
        var map = {
            "idle": "neutral",
            "greeting": "happy",
            "listening": "listening",
            "thinking": "thinking",
            "locating": "curious",
            "acting": "focused",
            "working": "focused",
            "speaking": "happy",
            "assist": "ask",
            "needs_you": "ask",
            "done": "joy",
            "stuck": "strain",
            "failed": "oops",
            "learned": "learned",
            "noted": "wink",
            "cost": "money",
            "asleep": "sleepy"
        };
        if (map[s]) return map[s];
        if (charmFaces[s]) return s;
        return "neutral";
    }

    function startTypewriter(target) {
        var str = target || "";
        if (str === fullTypeTarget && typedStatusText === str) {
            return;
        }
        fullTypeTarget = str;
        // Live speech streams word-for-word; never wipe and replay from index 0
        if (islandState === "listening") {
            typewriterTimer.stop();
            activeMouthFlap = "";
            typedStatusText = str;
            typeCharIndex = str.length;
            return;
        }
        // Pure prefix extension (e.g. same string kept across state transitions)
        if (typedStatusText !== "" && str.indexOf(typedStatusText) === 0) {
            typeCharIndex = typedStatusText.length;
            if (typeCharIndex < str.length) {
                typewriterTimer.restart();
            } else {
                typewriterTimer.stop();
                activeMouthFlap = "";
            }
            return;
        }
        typeCharIndex = 0;
        typedStatusText = "";
        activeMouthFlap = "";
        if (str.length > 0) {
            typewriterTimer.restart();
        } else {
            typewriterTimer.stop();
        }
    }

    function setCharmMood(moodName) {
        var m = (moodName || "neutral").toLowerCase();
        if (!charmFaces[m]) m = "neutral";
        if (m !== charmMood) {
            charmMood = m;
            popAnim.restart();
            updateGazeTarget();
        }
    }

    function setCharmColor(colorName) {
        var c = (colorName || "coal").toLowerCase();
        charmColorId = charmPalettes[c] ? c : "coal";
    }

    function setVoiceLevel(level) {
        voiceLevel = Math.max(0.0, Math.min(1.0, level || 0.0));
    }

    function squishCharm() {
        squishAnim.restart();
    }

    function setNotchShelf(text) {
        notchShelfText = text || "";
    }

    function setMouseNotch(near, mx, my) {
        var wasNear = mouseNearNotch;
        mouseNearNotch = !!near;
        if (mx !== undefined) mouseNotchX = mx;
        if (my !== undefined) mouseNotchY = my;
        if (mouseNearNotch) {
            islandHidden = false;
            idleAutoHideTimer.stop();
            updateGazeTarget();
            if (!wasNear) {
                squishCharm();
            }
        } else if (wasNear) {
            updateGazeTarget();
            if (islandState === "idle" && idleAutoHide && !assistModeActive) {
                idleAutoHideTimer.restart();
            }
        }
    }

    function setIsland(stateName, primary, secondary, autoIdleSec) {
        islandState = stateName || "idle";
        statusText = primary || "";
        subText = secondary || "";

        setCharmMood(resolveMoodForState(islandState));
        startTypewriter(statusText);

        // Waking up from auto-hide
        islandHidden = false;
        idleAutoHideTimer.stop();

        if (islandState === "idle") {
            if (idleAutoHide && !assistModeActive && !mouseNearNotch) {
                idleAutoHideTimer.restart();
            }
        } else {
            if (autoIdleSec && autoIdleSec > 0) {
                autoIdleTimer.interval = Math.round(autoIdleSec * 1000) + (statusText.length * 22);
                autoIdleTimer.restart();
            } else {
                autoIdleTimer.stop();
            }
        }
    }

    function setAssistBadge(active) {
        assistModeActive = !!active;
        if (assistModeActive) {
            islandHidden = false;
            idleAutoHideTimer.stop();
            squishCharm();
        } else if (islandState === "idle" && idleAutoHide && !mouseNearNotch) {
            idleAutoHideTimer.restart();
        }
    }

    function moveGhost(tx, ty, label, durationMs, pulse) {
        var samePos = (Math.abs(ghostX - tx) < 1 && Math.abs(ghostY - ty) < 1);
        ghostTargetX = tx;
        ghostTargetY = ty;
        ghostLabel = label || "";
        ghostDurationMs = durationMs > 0 ? durationMs : 380;
        ghostPulseOnArrival = !!pulse;

        ghostOpacity = 1.0;
        ghostAutoHideTimer.interval = 4000;
        ghostAutoHideTimer.restart();

        // Trigger movement from current position (or Top Island on first show) to (tx, ty)
        ghostX = tx;
        ghostY = ty;
        updateGazeTarget();
        if (samePos && ghostPulseOnArrival) {
            ghostRippleAnim.restart();
        }
    }

    function hideGhost() {
        ghostOpacity = 0.0;
        ghostTargetX = -100;
        ghostTargetY = -100;
        ghostAutoHideTimer.stop();
        updateGazeTarget();
    }

    function displayHighlights(boxes, duration, moveGhostToFirst) {
        highlightModel.clear();
        if (!boxes || boxes.length === 0) {
            highlightTimer.stop();
            return;
        }

        var firstBox = null;
        for (var i = 0; i < boxes.length; ++i) {
            var b = boxes[i];
            var bx = 0, by = 0, bw = 0, bh = 0, blabel = "";
            if (b.x !== undefined) {
                bx = b.x; by = b.y; bw = b.width; bh = b.height;
                blabel = b.label || b.text || "";
            } else if (b.left !== undefined) {
                bx = b.left; by = b.top; bw = b.width; bh = b.height;
                blabel = b.label || b.text || "";
            } else if (b.box) {
                bx = b.box[0]; by = b.box[1]; bw = b.box[2]; bh = b.box[3];
                blabel = b.label || b.text || "";
            }
            highlightModel.append({
                boxX: bx,
                boxY: by,
                boxW: bw,
                boxH: bh,
                boxLabel: blabel
            });
            if (i === 0) {
                firstBox = { x: bx, y: by, w: bw, h: bh, label: blabel };
            }
        }

        if (duration && duration > 0) {
            highlightTimer.interval = duration * 1000;
            highlightTimer.restart();
        }

        if (moveGhostToFirst && firstBox) {
            var cx = firstBox.x + Math.round(firstBox.w / 2);
            var cy = firstBox.y + Math.round(firstBox.h / 2);
            moveGhost(cx, cy, firstBox.label, 360, true);
        }
    }

    function clearHighlights() {
        highlightModel.clear();
        highlightTimer.stop();
        ghostAutoHideTimer.interval = 1200;
        ghostAutoHideTimer.restart();
    }

    function triggerPulse(px, py, plabel) {
        pulseX = px;
        pulseY = py;
        pulseLabel = plabel || "";
        pulseAnim.restart();
    }

    // =========================================================================
    // QOBJECT BRIDGE CONNECTIONS (if bridge is provided via context)
    // =========================================================================
    Connections {
        target: (typeof overlayBridge !== "undefined") ? overlayBridge : null
        ignoreUnknownSignals: true
        function onSigIslandState(stateName, primary, secondary, autoIdleSec) {
            setIsland(stateName, primary, secondary, autoIdleSec);
        }
        function onSig_island_state(stateName, primary, secondary, autoIdleSec) {
            setIsland(stateName, primary, secondary, autoIdleSec);
        }
        function onSigAssistBadge(active) {
            setAssistBadge(active);
        }
        function onSig_assist_badge(active) {
            setAssistBadge(active);
        }
        function onSigGhostMove(x, y, label, durationMs, pulse) {
            moveGhost(x, y, label, durationMs, pulse);
        }
        function onSig_ghost_move(x, y, label, durationMs, pulse) {
            moveGhost(x, y, label, durationMs, pulse);
        }
        function onSigGhostHide() {
            hideGhost();
        }
        function onSig_ghost_hide() {
            hideGhost();
        }
        function onSigShowHighlights(boxes, duration, moveG) {
            displayHighlights(boxes, duration, moveG);
        }
        function onSig_show_highlights(boxes, duration, moveG) {
            displayHighlights(boxes, duration, moveG);
        }
        function onSigClearHighlights() {
            clearHighlights();
        }
        function onSig_clear_highlights() {
            clearHighlights();
        }
        function onSigPulse(x, y, label) {
            triggerPulse(x, y, label);
        }
        function onSig_pulse(x, y, label) {
            triggerPulse(x, y, label);
        }
        function onSigCharmMood(moodName) {
            setCharmMood(moodName);
        }
        function onSig_charm_mood(moodName) {
            setCharmMood(moodName);
        }
        function onSigCharmColor(colorName) {
            setCharmColor(colorName);
        }
        function onSig_charm_color(colorName) {
            setCharmColor(colorName);
        }
        function onSigVoiceLevel(level) {
            setVoiceLevel(level);
        }
        function onSig_voice_level(level) {
            setVoiceLevel(level);
        }
        function onSigSquish() {
            squishCharm();
        }
        function onSig_squish() {
            squishCharm();
        }
        function onSigMouseNotch(near, mx, my) {
            setMouseNotch(near, mx, my);
        }
        function onSig_mouse_notch(near, mx, my) {
            setMouseNotch(near, mx, my);
        }
        function onSigNotchShelf(text) {
            setNotchShelf(text);
        }
        function onSig_notch_shelf(text) {
            setNotchShelf(text);
        }
    }

    // =========================================================================
    // 1. LASER TARGET HIGHLIGHTS LAYER
    // =========================================================================
    Item {
        id: highlightsLayer
        anchors.fill: parent

        Repeater {
            model: highlightModel
            delegate: Item {
                id: boxDelegate
                x: model.boxX
                y: model.boxY
                width: Math.max(8, model.boxW)
                height: Math.max(8, model.boxH)

                // Smooth fade-in
                opacity: 0.0
                PropertyAnimation {
                    id: boxFadeInAnim
                    target: boxDelegate
                    property: "opacity"
                    to: 1.0
                    duration: 220
                    easing.type: Easing.OutQuad
                }
                Component.onCompleted: boxFadeInAnim.start()

                // Laser glow background & border (matches active Charm palette or Signal Orange on ask)
                Rectangle {
                    id: boxFrame
                    anchors.fill: parent
                    radius: 8
                    color: colActiveFill
                    border.color: isAskRing ? colSignalOrange : colActiveGlyph
                    border.width: 2.5

                    // Subtle breathing border aura
                    SequentialAnimation on border.color {
                        loops: Animation.Infinite
                        ColorAnimation { to: colActiveAccent; duration: 900 }
                        ColorAnimation { to: (isAskRing ? colSignalOrange : colActiveGlyph); duration: 900 }
                    }
                }

                // --- Corner HUD Bracket Accents ---
                // Top-Left Corner
                Rectangle { x: -2; y: -2; width: 14; height: 3; color: colActiveAccent; radius: 1.5 }
                Rectangle { x: -2; y: -2; width: 3; height: 14; color: colActiveAccent; radius: 1.5 }

                // Top-Right Corner
                Rectangle { x: parent.width - 12; y: -2; width: 14; height: 3; color: colActiveAccent; radius: 1.5 }
                Rectangle { x: parent.width - 1; y: -2; width: 3; height: 14; color: colActiveAccent; radius: 1.5 }

                // Bottom-Left Corner
                Rectangle { x: -2; y: parent.height - 1; width: 14; height: 3; color: colActiveAccent; radius: 1.5 }
                Rectangle { x: -2; y: parent.height - 12; width: 3; height: 14; color: colActiveAccent; radius: 1.5 }

                // Bottom-Right Corner
                Rectangle { x: parent.width - 12; y: parent.height - 1; width: 14; height: 3; color: colActiveAccent; radius: 1.5 }
                Rectangle { x: parent.width - 1; y: parent.height - 12; width: 3; height: 14; color: colActiveAccent; radius: 1.5 }

                // Floating label pill above the box (or below if near top of screen)
                Rectangle {
                    visible: model.boxLabel !== ""
                    x: Math.min(parent.width - width, Math.max(0, (parent.width - width) / 2))
                    y: (model.boxY < 28 ? parent.height + 6 : -26)
                    height: 20
                    width: boxLabelText.implicitWidth + 14
                    radius: 6
                    color: colHudGlass
                    border.color: isOrangeMode ? colSignalOrange : colActiveBorder
                    border.width: 1.5

                    Text {
                        id: boxLabelText
                        anchors.centerIn: parent
                        text: model.boxLabel
                        color: colActiveGlyph
                        font.pixelSize: 10
                        font.bold: true
                        font.family: "Cascadia Mono"
                    }
                }
            }
        }
    }

    // =========================================================================
    // 2. GHOST CURSOR & MOTION TRAIL LAYER (Matches Active Charm Palette)
    // =========================================================================
    Item {
        id: ghostLayer
        anchors.fill: parent
        opacity: ghostOpacity
        Behavior on opacity {
            NumberAnimation { duration: 250; easing.type: Easing.OutCubic }
        }

        // Motion Trail Dot 3 (outermost tail)
        Item {
            id: trail3
            x: ghostX; y: ghostY
            width: 0; height: 0
            Behavior on x { NumberAnimation { duration: Math.round(ghostDurationMs * 1.60); easing.type: Easing.OutCubic } }
            Behavior on y { NumberAnimation { duration: Math.round(ghostDurationMs * 1.60); easing.type: Easing.OutCubic } }
            Rectangle {
                anchors.centerIn: parent
                width: 6; height: 6; radius: 3
                color: colActiveAccent
                opacity: 0.22
            }
        }

        // Motion Trail Dot 2
        Item {
            id: trail2
            x: ghostX; y: ghostY
            width: 0; height: 0
            Behavior on x { NumberAnimation { duration: Math.round(ghostDurationMs * 1.42); easing.type: Easing.OutCubic } }
            Behavior on y { NumberAnimation { duration: Math.round(ghostDurationMs * 1.42); easing.type: Easing.OutCubic } }
            Rectangle {
                anchors.centerIn: parent
                width: 8; height: 8; radius: 4
                color: colActiveGlyph
                opacity: 0.34
            }
        }

        // Motion Trail Dot 1
        Item {
            id: trail1
            x: ghostX; y: ghostY
            width: 0; height: 0
            Behavior on x { NumberAnimation { duration: Math.round(ghostDurationMs * 1.25); easing.type: Easing.OutCubic } }
            Behavior on y { NumberAnimation { duration: Math.round(ghostDurationMs * 1.25); easing.type: Easing.OutCubic } }
            Rectangle {
                anchors.centerIn: parent
                width: 11; height: 11; radius: 5.5
                color: colActiveAccent
                opacity: 0.50
            }
        }

        // Motion Trail Dot 0 (near cursor)
        Item {
            id: trail0
            x: ghostX; y: ghostY
            width: 0; height: 0
            Behavior on x { NumberAnimation { duration: Math.round(ghostDurationMs * 1.10); easing.type: Easing.OutCubic } }
            Behavior on y { NumberAnimation { duration: Math.round(ghostDurationMs * 1.10); easing.type: Easing.OutCubic } }
            Rectangle {
                anchors.centerIn: parent
                width: 14; height: 14; radius: 7
                color: colActiveGlyph
                opacity: 0.68
            }
        }

        // Main Ghost Cursor Node
        Item {
            id: ghostNode
            x: ghostX
            y: ghostY
            width: 0; height: 0

            Behavior on x {
                NumberAnimation {
                    id: xAnim
                    duration: ghostDurationMs
                    easing.type: Easing.OutCubic
                    onRunningChanged: {
                        if (!xAnim.running && !yAnim.running && ghostPulseOnArrival) {
                            ghostRippleAnim.restart();
                        }
                    }
                }
            }
            Behavior on y {
                NumberAnimation {
                    id: yAnim
                    duration: ghostDurationMs
                    easing.type: Easing.OutCubic
                    onRunningChanged: {
                        if (!xAnim.running && !yAnim.running && ghostPulseOnArrival) {
                            ghostRippleAnim.restart();
                        }
                    }
                }
            }

            // Expanding Sonar Ripple Ring on Arrival
            Rectangle {
                id: ghostSonarRing
                anchors.centerIn: parent
                width: 44; height: 44; radius: 22
                color: "transparent"
                border.color: colActiveAccent
                border.width: 2.0
                scale: 0.3
                opacity: 0.0

                ParallelAnimation {
                    id: ghostRippleAnim
                    NumberAnimation {
                        target: ghostSonarRing
                        property: "scale"
                        from: 0.3; to: 2.4
                        duration: 650
                        easing.type: Easing.OutQuad
                    }
                    NumberAnimation {
                        target: ghostSonarRing
                        property: "opacity"
                        from: 0.95; to: 0.0
                        duration: 650
                        easing.type: Easing.OutQuad
                    }
                }
            }

            // Outer True-Black / Coal Aura Ring (Orange when Assist Mode is active)
            Rectangle {
                anchors.centerIn: parent
                width: 28; height: 28; radius: 14
                color: colHudGlass
                border.color: isOrangeMode ? colSignalOrange : colActiveBorder
                border.width: 2.0

                SequentialAnimation on scale {
                    loops: Animation.Infinite
                    NumberAnimation { to: 1.14; duration: 750; easing.type: Easing.InOutQuad }
                    NumberAnimation { to: 0.92; duration: 750; easing.type: Easing.InOutQuad }
                }
            }

            // Inner Accent Ring
            Rectangle {
                anchors.centerIn: parent
                width: 20; height: 20; radius: 10
                color: "transparent"
                border.color: colActiveAccent
                border.width: 1.5
            }

            // Warm White / Active Center Orb
            Rectangle {
                anchors.centerIn: parent
                width: 10; height: 10; radius: 5
                color: colActiveGlyph

                // Core White Spark
                Rectangle {
                    anchors.centerIn: parent
                    width: 4; height: 4; radius: 2
                    color: "#FFFFFF"
                }
            }

            // Floating Label Pill next to Ghost Cursor
            Rectangle {
                id: ghostLabelPill
                visible: ghostLabel !== ""
                x: 18; y: -12
                height: 22
                width: ghostLabelText.implicitWidth + 14
                radius: 6
                color: colHudGlass
                border.color: isOrangeMode ? colSignalOrange : colActiveBorder
                border.width: 1.5

                Text {
                    id: ghostLabelText
                    anchors.centerIn: parent
                    text: ghostLabel
                    color: colActiveGlyph
                    font.pixelSize: 10
                    font.bold: true
                    font.family: "Cascadia Mono"
                }
            }
        }
    }

    // =========================================================================
    // 3. CLICK TARGET PULSE LOCK-ON LAYER
    // =========================================================================
    Item {
        id: pulseLayer
        x: pulseX
        y: pulseY
        width: 0; height: 0
        visible: pulseAnim.running

        // Outer Target Lock Ring
        Rectangle {
            id: pulseRingOuter
            anchors.centerIn: parent
            width: 48; height: 48; radius: 24
            color: "transparent"
            border.color: colActiveAccent
            border.width: 2.5
            scale: 2.0
            opacity: 0.0
        }

        // Inner Shockwave Ring
        Rectangle {
            id: pulseRingInner
            anchors.centerIn: parent
            width: 32; height: 32; radius: 16
            color: "transparent"
            border.color: colActiveGlyph
            border.width: 2.0
            scale: 0.4
            opacity: 0.0
        }

        // Crosshair Ticks
        Rectangle { id: tickT; anchors.horizontalCenter: parent.horizontalCenter; y: -24; width: 2; height: 8; color: colActiveGlyph }
        Rectangle { id: tickB; anchors.horizontalCenter: parent.horizontalCenter; y: 16; width: 2; height: 8; color: colActiveGlyph }
        Rectangle { id: tickL; anchors.verticalCenter: parent.verticalCenter; x: -24; width: 8; height: 2; color: colActiveGlyph }
        Rectangle { id: tickR; anchors.verticalCenter: parent.verticalCenter; x: 16; width: 8; height: 2; color: colActiveGlyph }

        // Pulse Label
        Rectangle {
            visible: pulseLabel !== ""
            anchors.horizontalCenter: parent.horizontalCenter
            y: 28
            height: 18
            width: pulseLabelText.implicitWidth + 10
            radius: 5
            color: colHudGlass
            border.color: colActiveAccent
            border.width: 1.0

            Text {
                id: pulseLabelText
                anchors.centerIn: parent
                text: pulseLabel
                color: colActiveGlyph
                font.pixelSize: 9
                font.bold: true
                font.family: "Cascadia Mono"
            }
        }

        ParallelAnimation {
            id: pulseAnim

            // Outer ring collapses to 1.0 and fades
            NumberAnimation {
                target: pulseRingOuter
                property: "scale"
                from: 2.0; to: 0.95
                duration: 700
                easing.type: Easing.OutCubic
            }
            SequentialAnimation {
                NumberAnimation {
                    target: pulseRingOuter
                    property: "opacity"
                    from: 0.0; to: 1.0
                    duration: 180
                }
                NumberAnimation {
                    target: pulseRingOuter
                    property: "opacity"
                    from: 1.0; to: 0.0
                    duration: 520
                }
            }

            // Inner ring expands out
            NumberAnimation {
                target: pulseRingInner
                property: "scale"
                from: 0.4; to: 2.2
                duration: 700
                easing.type: Easing.OutQuad
            }
            SequentialAnimation {
                NumberAnimation {
                    target: pulseRingInner
                    property: "opacity"
                    from: 0.0; to: 0.9
                    duration: 150
                }
                NumberAnimation {
                    target: pulseRingInner
                    property: "opacity"
                    from: 0.9; to: 0.0
                    duration: 550
                }
            }
        }
    }

    // =========================================================================
    // 4. TOP DYNAMIC ISLAND — OPENCHARM NOTCH DROP-DOWN (1.35X COAL / ORANGE HUD)
    // =========================================================================
    Rectangle {
        id: dynamicIsland
        anchors.horizontalCenter: parent.horizontalCenter
        readonly property bool isIdle: rootOverlay.isIdle
        readonly property string expandedTitle: {
            if (typedStatusText !== "") return typedStatusText;
            if (statusText !== "") return statusText;
            if (assistModeActive) return "Assist Mode • Co-Pilot";
            return "Aster • Ready";
        }
        readonly property string expandedSubtitle: {
            if (subText !== "") return subText;
            if (notchShelfText !== "") return notchShelfText;
            if (assistModeActive) return "Point & Highlight Only";
            if (mouseNearNotch) return "Drop files or ask Aster";
            return "";
        }

        // Slide down to top edge cleanly, or retract offscreen when hidden
        y: islandHidden ? -260 : 8
        opacity: islandHidden ? 0.0 : 1.0

        Behavior on y {
            NumberAnimation { duration: 300; easing.type: Easing.OutBack }
        }
        Behavior on opacity {
            NumberAnimation { duration: 240; easing.type: Easing.OutCubic }
        }

        // Morph cleanly between 1.35x Compact Idle Pill (132x46) and OpenCharm Notch Drop-Down
        readonly property real targetWidth: isExpanded ?
            Math.max(380, Math.min(540, Math.max(statusText.length * 9 + 110, subText.length * 8 + 110))) :
            132

        readonly property real targetHeight: isExpanded ?
            Math.max(118, Math.min(240, topStrip.height + dropdownColumn.implicitHeight + 30)) :
            46

        width: targetWidth
        height: targetHeight
        radius: isExpanded ? 24 : 23
        clip: true

        Behavior on width {
            NumberAnimation { duration: 260; easing.type: Easing.OutCubic }
        }
        Behavior on height {
            NumberAnimation { duration: 260; easing.type: Easing.OutCubic }
        }
        Behavior on radius {
            NumberAnimation { duration: 240; easing.type: Easing.OutCubic }
        }

        // True Black screen surface + Coal / Orange / Blue outer perimeter
        color: (charmColorId === "cyan") ? colDarkGlass : colTrueBlack
        border.color: isListeningBlue ? colListeningBlue : (isOrangeMode ? colSignalOrange : colActiveBorder)
        border.width: (isListeningBlue || isOrangeMode) ? 2.5 : 1.75
        Behavior on color {
            ColorAnimation { duration: 160 }
        }
        Behavior on border.color {
            ColorAnimation { duration: 160 }
        }

        // OpenCharm Notch Content Column
        Column {
            id: contentRow
            anchors.fill: parent
            anchors.topMargin: isExpanded ? 10 : 0
            anchors.bottomMargin: isExpanded ? 12 : 0
            anchors.leftMargin: 20
            anchors.rightMargin: 20
            spacing: isExpanded ? 7 : 0

            // -----------------------------------------------------------------
            // TOP STRIP: Clock (Left) | Living Charm Face (Center) | Badge (Right)
            // -----------------------------------------------------------------
            Item {
                id: topStrip
                width: parent.width
                height: isExpanded ? 42 : parent.height

                // Left Ear: Digital Clock (visible when expanded)
                Row {
                    anchors.left: parent.left
                    anchors.verticalCenter: parent.verticalCenter
                    spacing: 6
                    visible: isExpanded
                    opacity: isExpanded ? 1.0 : 0.0
                    Behavior on opacity { NumberAnimation { duration: 180 } }

                    Rectangle {
                        width: 7; height: 7; radius: 3.5
                        anchors.verticalCenter: parent.verticalCenter
                        color: isListeningBlue ? colListeningBlueSoft : (isOrangeMode ? colSignalOrange : (rootOverlay.isIdle ? colTextMuted : colActiveAccent))
                    }

                    Text {
                        text: clockString
                        color: colTextMuted
                        font.pixelSize: 13
                        font.bold: true
                        font.family: "Cascadia Mono"
                        anchors.verticalCenter: parent.verticalCenter
                    }
                }

                // Centerpiece: Procedural OpenCharm Glyph Face (1.35x Scale)
                Item {
                    id: charmFaceContainer
                    anchors.centerIn: parent
                    width: 90
                    height: 40

                    // Swell during active listening voice amplitude
                    readonly property real voiceSwell: (charmMood === "listening") ? (1.0 + 0.22 * voiceLevel) : 1.0
                    readonly property real faceTilt: currentFace.tilt || 0
                    readonly property real gazeOffsetX: ((currentFace.gx || 0) * 46.0) + (lookX * 6.0)
                    readonly property real gazeOffsetY: ((currentFace.gy || 0) * 32.0) + ((currentFace.dy || 0) * 30.0) + (lookY * 4.0) + (breathOffset * 1.35)

                    transform: [
                        Scale {
                            origin.x: 45; origin.y: 20
                            xScale: popScale * squishX * charmFaceContainer.voiceSwell
                            yScale: popScale * squishY * charmFaceContainer.voiceSwell
                        },
                        Rotation {
                            origin.x: 45; origin.y: 20
                            angle: charmFaceContainer.faceTilt
                            Behavior on angle { NumberAnimation { duration: 160; easing.type: Easing.OutCubic } }
                        }
                    ]

                    // Left Eye
                    Text {
                        id: leftEyeText
                        x: 15 + charmFaceContainer.gazeOffsetX
                        y: 4 + charmFaceContainer.gazeOffsetY + ((currentFace.dl || 0) * 28)
                        width: 24
                        height: 30
                        horizontalAlignment: Text.AlignHCenter
                        verticalAlignment: Text.AlignVCenter
                        text: isBlinking ? "−" : currentFace.l
                        color: isAskRing ? colSignalOrange : colActiveGlyph
                        font.pixelSize: isExpanded ? 20 : 22
                        font.weight: Font.ExtraBold
                        font.family: "Cascadia Mono"
                        rotation: (currentFace.rl || 0) + spinAngle
                        scale: currentFace.sl || 1.0
                    }

                    // Optional Mouth / Thinking Cursor / Mouth Flap
                    Text {
                        id: mouthText
                        readonly property string rawMouth: (activeMouthFlap !== "") ? activeMouthFlap : (currentFace.m || "")
                        visible: rawMouth !== "" && !(currentFace.fx === "cursor" && !cursorBlinkOn && activeMouthFlap === "")
                        x: 34 + charmFaceContainer.gazeOffsetX
                        y: 8 + charmFaceContainer.gazeOffsetY
                        width: 22
                        height: 28
                        horizontalAlignment: Text.AlignHCenter
                        verticalAlignment: Text.AlignVCenter
                        text: rawMouth
                        color: isAskRing ? colSignalOrange : colActiveGlyph
                        font.pixelSize: 15
                        font.weight: Font.ExtraBold
                        font.family: "Cascadia Mono"
                    }

                    // Right Eye
                    Text {
                        id: rightEyeText
                        x: 51 + charmFaceContainer.gazeOffsetX
                        y: 4 + charmFaceContainer.gazeOffsetY + ((currentFace.dr || 0) * 28)
                        width: 24
                        height: 30
                        horizontalAlignment: Text.AlignHCenter
                        verticalAlignment: Text.AlignVCenter
                        text: isBlinking ? "−" : currentFace.r
                        color: isAskRing ? colSignalOrange : colActiveGlyph
                        font.pixelSize: isExpanded ? 20 : 22
                        font.weight: Font.ExtraBold
                        font.family: "Cascadia Mono"
                        rotation: (currentFace.rr || 0) + spinAngle
                        scale: currentFace.sr || 1.0
                    }

                    // Floating 'z' particle for sleepy mood
                    Text {
                        visible: currentFace.fx === "z"
                        text: "z"
                        color: colActiveGlyph
                        font.pixelSize: 12
                        font.bold: true
                        font.family: "Cascadia Mono"
                        x: 74 + (zPhase * 8)
                        y: 16 - (zPhase * 14)
                        opacity: Math.sin(zPhase * Math.PI)
                    }
                }

                // Right Ear: Status / Assist Pill Badge (visible when expanded)
                Rectangle {
                    visible: isExpanded
                    anchors.right: parent.right
                    anchors.verticalCenter: parent.verticalCenter
                    height: 22
                    width: badgeText.implicitWidth + 14
                    radius: 11
                    color: isListeningBlue ? "#263B82F6" : (isOrangeMode ? "#26FF5A1F" : "#18FFFFFF")
                    border.color: isListeningBlue ? colListeningBlue : (isOrangeMode ? colSignalOrange : colActiveBorder)
                    border.width: 1.0

                    Text {
                        id: badgeText
                        anchors.centerIn: parent
                        text: isListeningBlue ? "LISTENING" : (isAskRing ? "NEEDS YOU" : (assistModeActive ? "ASSIST" : currentFace.t.toUpperCase()))
                        color: isListeningBlue ? colListeningBlueSoft : (isOrangeMode ? colSignalOrange : colActiveGlyph)
                        font.pixelSize: 10
                        font.bold: true
                        font.family: "Cascadia Mono"
                    }
                }
            }

            // -----------------------------------------------------------------
            // EXPANDED DROPDOWN SHELF: Hairline Divider + Typewriter Caption + Shelf
            // -----------------------------------------------------------------
            Rectangle {
                visible: isExpanded
                width: parent.width
                height: 1
                color: isListeningBlue ? "#663B82F6" : (isOrangeMode ? "#66FF5A1F" : colCoalBorder)
            }

            Column {
                id: dropdownColumn
                visible: isExpanded
                width: parent.width
                spacing: 4

                Text {
                    id: primaryLabel
                    width: parent.width - 12
                    anchors.horizontalCenter: parent.horizontalCenter
                    horizontalAlignment: Text.AlignHCenter
                    wrapMode: Text.WordWrap
                    maximumLineCount: 5
                    elide: Text.ElideRight
                    text: dynamicIsland.expandedTitle + ((isTypingActive && cursorBlinkOn) ? "_" : "")
                    color: colActiveGlyph
                    font.pixelSize: 13
                    font.bold: true
                    font.family: "Cascadia Mono"
                }

                Text {
                    id: subTextLabel
                    visible: dynamicIsland.expandedSubtitle !== ""
                    width: parent.width - 12
                    anchors.horizontalCenter: parent.horizontalCenter
                    horizontalAlignment: Text.AlignHCenter
                    text: dynamicIsland.expandedSubtitle
                    color: isListeningBlue ? colListeningBlueSoft : (isOrangeMode ? colSignalOrange : colTextMuted)
                    font.pixelSize: 10
                    font.family: "Cascadia Mono"
                    elide: Text.ElideRight
                }
            }
        }
    }
}
