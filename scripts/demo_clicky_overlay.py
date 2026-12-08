"""Visual showcase for Aster's OpenCharm Notch Drop-Down & Coal/True-Black Overlay Engine.

Demonstrates:
1. Compact OpenCharm idle pill (`o   o`) blinking & glancing in Coal / True Black
2. Vertical OpenCharm Notch Drop-Down expansion with live clock & typewriter captions
3. Voice listening eyes (`O   O`) swelling dynamically with `set_voice_level()`
4. Thinking (`o _ o` pondering + cursor blink) and Curious (`o   •`) moods
5. Assist Mode (`o ? o` + Signal Orange `#FF5A1F` ring) + Ghost Cursor eye-tracking
6. Expressive moods: Focused (`−   −`), Strain (`>   <`), Wink (`^   −`), Joy (`^ v ^`), Sleepy (`−   −` + `z`)
"""

import os
import sys
import time

# Ensure repository root is on sys.path
_repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _repo_root not in sys.path:
    sys.path.insert(0, _repo_root)

from tools.overlay import (
    clear_highlights,
    hide_ghost_cursor,
    is_overlay_running,
    move_ghost_cursor,
    pulse_at,
    set_assist_mode_badge,
    set_charm_color,
    set_charm_mood,
    set_island_state,
    set_notch_shelf,
    set_voice_level,
    show_highlights,
    start_overlay_daemon,
    stop_overlay_daemon,
    trigger_squish,
)


def run_demo() -> None:
    print("=" * 72, flush=True)
    print("      ASTER OPENCHARM NOTCH DROP-DOWN & COAL HUD SHOWCASE", flush=True)
    print("=" * 72, flush=True)

    # 1. Start Overlay Daemon (force capture visible so user/screen recorders can capture)
    print("\n[Demo 1/9] Starting Overlay daemon in Coal / True Black...", flush=True)
    ok = start_overlay_daemon(force_capture_visible=True)
    if not ok:
        print("[Demo ERROR] Failed to start overlay daemon. Exiting.", flush=True)
        return
    set_charm_color("coal")
    print(f"[Demo] Overlay daemon running: {is_overlay_running()}", flush=True)
    set_island_state("idle")
    time.sleep(2.0)

    # 2. Listening State: Eyes O   O swell with voice amplitude
    print("\n[Demo 2/9] Listening state (O   O + dynamic voice swell)...", flush=True)
    set_island_state("listening", "Hey Aster, highlight Steam...", "Voice Stream Active")
    for lvl in (0.2, 0.7, 0.95, 0.4, 0.85, 0.0):
        set_voice_level(lvl)
        time.sleep(0.28)

    # 3. Thinking State: o _ o with upward pondering & blinking cursor
    print("\n[Demo 3/9] Thinking state (o _ o pondering)...", flush=True)
    set_island_state("thinking", "Analyzing intent...", "Qwen 3.6 MoE")
    time.sleep(2.2)

    # 4. Locating State: Curious o   •
    print("\n[Demo 4/9] Locating state (curious o   •)...", flush=True)
    set_island_state("locating", "Locating 'Windows Settings'...", "UIA + Foveated Grounding")
    time.sleep(1.8)

    # 5. Assist Mode + Ghost Cursor Eye-Tracking + Signal Orange Ring
    print("\n[Demo 5/9] Activating Assist Mode & sweeping Ghost Cursor (watch eyes track!)...", flush=True)
    set_assist_mode_badge(True)
    trigger_squish()
    set_island_state("assist", "Pointing to Settings", "Assist Mode • Co-Pilot")

    # Sweep left -> bottom-right -> center so eyes visibly track the cursor
    move_ghost_cursor(320, 420, "Scanning left...", duration_ms=480, pulse=False)
    time.sleep(0.9)
    move_ghost_cursor(1550, 820, "Scanning bottom-right...", duration_ms=520, pulse=False)
    time.sleep(0.9)

    target_x, target_y = 960, 520
    move_ghost_cursor(target_x, target_y, "Windows Settings", duration_ms=460, pulse=True)
    time.sleep(1.0)

    # 6. Laser Target Highlight Box (triggers Signal Orange #FF5A1F ask ring)
    print("\n[Demo 6/9] Projecting Target Highlight + Needs-You Orange Ring...", flush=True)
    show_highlights(
        [{"box": (target_x - 80, target_y - 30, 160, 60), "label": "Settings Icon"}],
        duration=3.5,
        move_ghost=False,
    )
    pulse_at(target_x, target_y, "TARGET LOCKED")
    time.sleep(2.2)

    # 7. Focused & Wink & Strain Moods
    print("\n[Demo 7/9] Demonstrating Focused (−   −), Strain (>   <), and Wink (^   −)...", flush=True)
    clear_highlights()
    hide_ghost_cursor()
    set_assist_mode_badge(False)
    set_island_state("acting", "Executing action...", "Drive Mode", mood="focused")
    time.sleep(1.3)
    set_island_state("stuck", "Retrying target...", mood="strain")
    time.sleep(1.1)
    set_island_state("noted", "Remembered preference", mood="wink")
    time.sleep(1.3)

    # 8. Sleepy Mood + Persistent Bottom Shelf Preview (Music / Drop Zone)
    print("\n[Demo 8/9] Demonstrating Shelf Status & Sleepy (−   − z)...", flush=True)
    set_notch_shelf("Now Playing • Midnight City")
    set_charm_mood("sleepy", "Quiet Hours", "Aster is resting")
    time.sleep(2.0)
    set_notch_shelf("")

    # 9. Joy & Return to Compact Idle Pill
    print("\n[Demo 9/9] Done (^ v ^) -> returning to compact idle pill...", flush=True)
    set_island_state("done", "All set, Sir.", auto_idle_sec=1.6, mood="joy")
    time.sleep(3.0)

    print("\n" + "=" * 72, flush=True)
    print("      SHOWCASE COMPLETED SUCCESSFULLY (OpenCharm Coal HUD Online)", flush=True)
    print("=" * 72, flush=True)


if __name__ == "__main__":
    try:
        run_demo()
    except KeyboardInterrupt:
        print("\n[Demo] Interrupted by user.")
    finally:
        # Give a moment for any final visual checks
        time.sleep(0.5)
        # In a standalone demo, we can cleanly stop the daemon
        stop_overlay_daemon()
        # Fast exit without CRT DLL unload conflict
        os._exit(0)
