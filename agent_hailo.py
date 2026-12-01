# =========================================================================
#  Be More Agent (Hailo Optimized) 🤖
#  Simplified for Pi 5 + Hailo-10H + USB Mic
# =========================================================================

import tkinter as tk
from tkinter import ttk
from PIL import Image, ImageTk, ImageOps, ImageDraw
import threading
import time
import json
import os
import subprocess
import random
import re
import sys
import select
import traceback
import atexit
import datetime
import math
from collections import deque
import warnings
import wave
import struct 
import urllib.request
import urllib.error

# Core audio dependencies
import sounddevice as sd
import numpy as np
import scipy.signal 

# AI Engines
from openwakeword.model import Model

# Import unified core modules
from core.llm import Brain, extract_json_object, strip_prompt_leakage, keep_model_warm
from core.tts import play_audio_on_hardware
from core.stt import transcribe_audio
from core.config import MIC_DEVICE_INDEX, MIC_SAMPLE_RATE, WAKE_WORD_MODEL, WAKE_WORD_THRESHOLD, ALSA_DEVICE, VOLUME
from core.audio_capture import MicStream, Decimator, EndpointDetector, NoiseFloor, block_rms
from core import extras
from core.config import SPEECH_FACTOR, MIN_SPEECH_RMS
from core import music_library
from core import battery
from core.config import (SLIDE_SECONDS, SCREENSAVER_SECONDS, SCREENSAVER_AFTER_SECONDS, SPEAKER_CARD, SPEAKER_LEVEL_PERCENT, NIGHT_CLOCK_START_HOUR, NIGHT_CLOCK_END_HOUR, NIGHT_CLOCK_12_HOUR,
                         POWEROFF_COMMANDS)

# =========================================================================
# 1. HARDWARE CONFIGURATION
# =========================================================================

# VISION SETTINGS
# Set to True only if you have the rpicam-detect setup
VISION_ENABLED = False 

# =========================================================================
# 2. GUI & STATE
# =========================================================================

SAVER_FLAG = "/tmp/bmo_screensaver_now"


class BotStates:
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    ERROR = "error"
    CAPTURING = "capturing"
    WARMUP = "warmup"
    DISPLAY_IMAGE = "display_image"
    SCREENSAVER = "screensaver"
    # New Expressions
    HAPPY = "happy"
    SAD = "sad"
    ANGRY = "angry"
    SURPRISED = "surprised"
    SLEEPY = "sleepy"
    DIZZY = "dizzy"
    CHEEKY = "cheeky"
    HEART = "heart"
    STARRY_EYED = "starry_eyed"
    CONFUSED = "confused"
    SHHH = "shhh"
    JAMMING = "jamming"
    GAME = "game"            # a game is on screen; BMO is neither listening nor idling
    FOOTBALL = "football"
    DETECTIVE = "detective"
    SIR_MANO = "sir_mano"
    LOW_BATTERY = "low_battery"
    BEE = "bee"
    DAYDREAM = "daydream"
    BORED = "bored"
    CURIOUS = "curious"
    LADYBUG = "ladybug"
    WORM = "worm"

class BotGUI:

    BG_WIDTH, BG_HEIGHT = 800, 480 
    OVERLAY_WIDTH, OVERLAY_HEIGHT = 400, 300 

    def __init__(self, master):
        self.master = master
        master.title("Pi Assistant")
        master.attributes('-fullscreen', True) 
        master.configure(cursor='none') # Hide cursor for kiosk display
        master.bind('<Escape>', self.exit_fullscreen)
        
        # Events
        self.stop_event = threading.Event()
        self.thinking_sound_active = threading.Event()
        self.tts_active = threading.Event()
        self.manual_wake_event = threading.Event()
        # One shared microphone stream for wake word and recording (core/audio_capture.py)
        self._mic = None
        self._decimator = Decimator(max(1, MIC_SAMPLE_RATE // 16000))
        self._noise_floor = NoiseFloor()
        self.current_state = BotStates.WARMUP
        self.last_state_change = time.time()
        # Tracks the last real user/agent interaction.  Updated on wake fire,
        # tap, and trigger entry — NOT on every state transition.  Watchdog
        # uses this so a long DISPLAY_IMAGE view doesn't false-fire as "stuck".
        self.last_user_interaction = time.time()
        
        # Audio State
        self.active_sounds = []
        self.current_audio_process = None
        self.tts_queue = []
        
        # Concurrency & Resource Management
        self.speak_lock = threading.Lock()
        self.llm_lock = threading.Lock()
        self._busy_lock = threading.Lock()  # Authoritative claim — use _try_claim_busy/_release_busy
        self.is_busy = False  # Read-only mirror of _busy_lock state for legacy read sites
        self._tts_aplay = None   # Shared aplay process kept alive across sentences in a turn
        self._piper_proc = None  # Persistent Piper process for the turn
        self._piper_reader_thread = None  # Thread piping Piper stdout → aplay stdin

        # Thinking sound — single controller (no more dueling threads)
        self.is_thinking_sound_playing = False
        self.thinking_audio_process = None
        self._thinking_lock = threading.Lock()
        self._thinking_thread = None

        # Per-turn LLM-action handoffs from _handle_response_chunk → main_loop
        self.taking_photo = False
        self.current_image_url = None
        
        # Memory
        self.brain = Brain()
        self.recent_thoughts = deque(maxlen=20)
        
        # Mood System
        self.current_mood = 'neutral'
        self.last_mood_change = 0
        self.mood_duration = 300 # 5 minutes
        self.mouth_open = 0 # For lip sync
        self.eye_offset_x = 0
        self.eye_offset_y = 0
        self.blink_state = 0 # 0=open, 1=closed, 0.5=half
        
        self.expressions_map = {
            'happy':   [BotStates.HAPPY, BotStates.HEART, BotStates.STARRY_EYED,
                        BotStates.FOOTBALL, BotStates.CHEEKY, BotStates.JAMMING],
            'neutral': [BotStates.IDLE, BotStates.DETECTIVE, BotStates.SIR_MANO,
                        BotStates.BEE, BotStates.BORED, BotStates.CURIOUS,
                        BotStates.DAYDREAM, BotStates.LADYBUG, BotStates.WORM],
            'sad':     [BotStates.SAD, BotStates.CONFUSED, BotStates.BORED, BotStates.SHHH],
            'sleepy':  [BotStates.SLEEPY, BotStates.DAYDREAM, BotStates.LOW_BATTERY],
            'jamming': [BotStates.JAMMING, BotStates.HAPPY, BotStates.CHEEKY],
        }
        # Screensaver expression state (randomised, not time-modulo)
        self.screensaver_expr        = BotStates.IDLE
        self.screensaver_expr_until  = 0   # epoch when to pick next expression
        self.screensaver_expr_dur    = 10  # seconds (refreshed randomly each pick)


        # Init UI
        self.background_label = tk.Label(master, bg='black')
        self.background_label.place(x=0, y=0, width=self.BG_WIDTH, height=self.BG_HEIGHT)
        
        # BMO-themed captions: dark green text on translucent lime-green background
        self.status_label = tk.Label(
            master,
            text="Initializing...",
            font=('Courier New', 14, 'bold'),
            fg='#1a5c2a',       # Dark forest green text
            bg='#C9E4C3',       # BMO's face green
            padx=12, pady=4,
            relief='flat',
            highlightthickness=0
        )
        self.status_label.place(relx=0.5, rely=0.92, anchor=tk.S)

        self.is_muted = False
        self.mute_label = tk.Label(
            master,
            text="🔇 Muted",
            font=('Courier New', 16, 'bold'),
            fg='#f44336',
            bg='#C9E4C3',       # BMO's face green
            padx=10, pady=5,
            relief='flat',
            highlightthickness=0
        )

        # Load persisted volume (falls back to config default)
        try:
            import json as _j
            with open("settings.json") as _f:
                self.volume = float(_j.load(_f).get("volume", VOLUME))
        except Exception:
            self.volume = VOLUME
        self._volume_overlay = None
        self._volume_hide_job = None

        # Use a master click handler for hot corners and muting
        master.bind('<Button-1>', self.handle_click)

        # Face buttons (the Feather board types these keys; a USB keyboard works too)
        master.bind('<space>', self.on_key_talk)          # big circle: talk now
        master.bind('<Shift_L>', self.on_key_cancel)      # triangle: stop / cancel
        master.bind('<Return>', self.on_key_menu)         # small circle: games menu
        master.bind('<Up>', lambda e: self.on_key_volume(+0.05))
        master.bind('<Down>', lambda e: self.on_key_volume(-0.05))
        self.cancel_event = threading.Event()             # set by the triangle button for the rest of a turn
        self._game_proc = None
        self._clock_frame = None                          # night clock overlay, built on first use
        self._clock_visible = False
        self._slides = []                                  # pictures for the song that is playing
        self._slide_index = -1
        self._slide_next = 0.0
        self._slide_image = None
        self._saver_pics = []                              # screen saver pictures, shuffled
        self._saver_scan = 0.0
        self._saver_index = -1
        self._saver_next = 0.0
        self._clock_last = None

        self.animations = {}
        self.current_frame = 0
        self.mouth_ema = 0.0 # Exponential moving average for smooth transitions
        self.mouth_viseme_jitter = 0 # Offset for different "phoneme" looks
        self.load_animations()
        try:  # the speaker's own level; BMO's volume buttons work within it
            subprocess.run(['amixer', '-c', SPEAKER_CARD, 'sset', 'PCM', '%d%%' % SPEAKER_LEVEL_PERCENT, 'unmute'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        except Exception as e:
            print(f'[SOUND] Could not set the speaker level: {e}')
        self.load_sounds()
        self.update_animation()

        # Start Main Thread
        threading.Thread(target=self.main_loop, daemon=True).start()

        # Start Screensaver Audio Thread
        self.last_screensaver_audio_time = time.time()
        threading.Thread(target=self.screensaver_audio_loop, daemon=True).start()
        threading.Thread(target=self._keep_model_warm_loop, daemon=True).start()
        threading.Thread(target=self._battery_loop, daemon=True).start()
        threading.Thread(target=self._blackbox_loop, daemon=True).start()
        threading.Thread(target=self._tv_stream_ready, daemon=True).start()

        # Pre-warm the VLM (Hailo NPU) so the first "what is this?" doesn't
        # eat a ~3 s init tax mid-conversation.  Best-effort only.
        def _warmup_vlm():
            try:
                from core.llm import _get_vlm
                _get_vlm()
            except Exception as e:
                print(f"[VLM] Warmup skipped: {e}")
        # DISABLED: warmup leaks /dev/hailo0 FDs and blocks hailo-ollama. # threading.Thread(target=_warmup_vlm, daemon=True).start()

    def _keep_model_warm_loop(self):
        """Keep the chat model loaded on the Spark while BMO is switched on."""
        while not self.stop_event.is_set():
            took = keep_model_warm()
            if took is None:
                print("[LLM] Keep-warm: Spark not reachable.")
            elif took > 1.5:
                print(f"[LLM] Keep-warm: model was cold, loaded in {took:.1f}s.")
            if self.stop_event.wait(timeout=600):
                break

    def exit_fullscreen(self, event=None):
        # Signal all background threads to wind down before tearing the UI.
        self.stop_event.set()
        # Best-effort kill of any running audio so we don't leave aplay holding the device.
        try:
            self._kill_tts_pipeline()
        except Exception:
            pass
        try:
            for proc in list(self.active_sounds):
                try: proc.terminate()
                except Exception: pass
        except Exception:
            pass
        # Flush any pending memory.json throttled writes
        try:
            self.brain.save_history(force=True)
        except Exception:
            pass
        self.master.quit()

    def set_state(self, state, msg=""):
        if state != self.current_state:
            self.current_state = state
            self.current_frame = 0
            self.last_state_change = time.time()
            print(f"[STATE] {state.upper()}: {msg}")
        if msg:
            self.master.after(0, lambda: self.status_label.config(text=msg))

    # ── Busy-lock helpers ────────────────────────────────────────────────────
    def _try_claim_busy(self) -> bool:
        """Atomic check-and-set. Returns True iff this thread now owns the busy state."""
        if self._busy_lock.acquire(blocking=False):
            self.is_busy = True
            self.last_user_interaction = time.time()
            return True
        return False

    def _release_busy(self):
        """Release the busy lock. Safe to call from any thread; idempotent."""
        self.is_busy = False
        try:
            self._busy_lock.release()
        except RuntimeError:
            pass  # already unlocked

    def _wait_until_idle(self, states, poll_s: float = 0.5, timeout_s: float = 60.0) -> bool:
        """Block until current_state is OUT of `states` or stop_event fires.
        Returns True if we exited because we're no longer in those states,
        False on shutdown / timeout.  Bounded so worker threads can't hang."""
        end = time.time() + timeout_s
        while self.current_state in states:
            if self.stop_event.is_set() or time.time() >= end:
                return False
            time.sleep(poll_s)
        return True

    # ── Thinking-sound controller ────────────────────────────────────────────
    def _thinking_sound_start(self):
        """Start the thinking-sound loop. Idempotent — if a previous loop is
        still alive, no second thread is spawned (eliminates the prior race
        where post-STT and post-photo each spawned their own loop)."""
        with self._thinking_lock:
            if self.is_thinking_sound_playing:
                return  # Already running
            self.is_thinking_sound_playing = True
            t = threading.Thread(target=self._thinking_sound_loop, daemon=True)
            self._thinking_thread = t
            t.start()

    def _thinking_sound_stop(self):
        """Signal the loop to exit; terminate the current sound process."""
        self.is_thinking_sound_playing = False
        proc = self.thinking_audio_process
        self.thinking_audio_process = None
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

    def _thinking_sound_loop(self):
        try:
            ack_proc = self.play_sound("ack_sounds")
            if ack_proc:
                ack_proc.wait()
            while self.current_state == BotStates.THINKING and self.is_thinking_sound_playing:
                self.thinking_audio_process = self.play_sound("thinking_sounds")
                if self.thinking_audio_process:
                    self.thinking_audio_process.wait()
                # Randomized 0.4–1.2 s gap between repeats — feels alive
                gap_total = random.uniform(0.4, 1.2)
                elapsed = 0.0
                while elapsed < gap_total:
                    if self.current_state != BotStates.THINKING or not self.is_thinking_sound_playing:
                        break
                    time.sleep(0.1)
                    elapsed += 0.1
        finally:
            self.thinking_audio_process = None

    def handle_click(self, event):
        """Map screen taps to the hot corners or tap-to-speak.

        Tapping the mouth used to toggle mute.  That zone covered the middle of
        the face, so taps meant to wake BMO silenced it instead (12 Nov 2026);
        mute now lives only in the bottom-left corner."""
        # Any click counts as a user interaction — keeps the watchdog honest
        # regardless of which branch handles the tap.
        self.last_user_interaction = time.time()

        # Night clock showing: the first tap only brings the face back.
        if self._clock_visible:
            self.set_state(BotStates.IDLE, "Tap to speak")
            self._hide_night_clock()
            return

        if self.current_state == BotStates.DISPLAY_IMAGE:
            self.set_state(BotStates.IDLE, "Tap to speak")
            return

        x, y = event.x, event.y
        win_w = self.master.winfo_width()
        win_h = self.master.winfo_height()
        # Corners are kept small (an eighth of the width, a sixth of the height)
        # so a tap meant for "speak to me" does not land on a hot corner.
        corner_w = win_w // 8
        corner_h = win_h // 6

        # Top-centre volume zone: middle 40% of width, top 15% of height
        vol_x0 = int(win_w * 0.30)
        vol_x1 = int(win_w * 0.70)
        in_vol = vol_x0 <= x <= vol_x1 and y < int(win_h * 0.15)

        if in_vol:
            print(f"[CLICK] Top-Centre: Volume overlay ({x},{y})")
            self.master.after(0, self._show_volume_overlay)
        elif x < corner_w and y < corner_h:
            print(f"[CLICK] Top-Left: Generate Image ({x},{y})")
            self.trigger_generate_image()
        elif x > win_w - corner_w and y < corner_h:
            print(f"[CLICK] Top-Right: Random Pondering ({x},{y})")
            self.trigger_random_thought()
        elif x > win_w - corner_w and y > win_h - corner_h:
            print(f"[CLICK] Bottom-Right: Play Music ({x},{y})")
            self.trigger_music()
        elif x < corner_w and y > win_h - corner_h:
            print(f"[CLICK] Bottom-Left: Toggle Mute ({x},{y})")
            self.mute_bmo()
        elif self.current_state in [BotStates.IDLE, BotStates.SCREENSAVER]:
            print(f"[CLICK] Body: Manual Wake ({x},{y})")
            self.manual_wake_event.set()
        elif self.current_state == BotStates.GAME:
            print(f"[CLICK] Body: stop the game ({x},{y})")
            self.stop_game("tap")
        else:
            print(f"[CLICK] Ignored in state {self.current_state} ({x},{y})")

    # ── Volume overlay ────────────────────────────────────────────────────────

    def _create_volume_overlay(self):
        frame = tk.Frame(self.master, bg='#C9E4C3', padx=10, pady=6)
        tk.Label(frame, text="🔊", font=('Courier New', 16),
                 fg='#1a5c2a', bg='#C9E4C3').pack(side=tk.LEFT, padx=(0, 6))
        self._volume_var = tk.IntVar(value=int(self.volume * 100))
        tk.Scale(
            frame, from_=0, to=100, orient=tk.HORIZONTAL, length=280,
            variable=self._volume_var, command=self._on_volume_change,
            bg='#C9E4C3', fg='#1a5c2a', troughcolor='#a0c4a0',
            activebackground='#7db87d', highlightthickness=0, bd=0,
            font=('Courier New', 11), showvalue=True, tickinterval=0,
        ).pack(side=tk.LEFT)
        frame.place(relx=0.5, rely=0.0, anchor=tk.N)
        self._volume_overlay = frame

    def _show_volume_overlay(self):
        if self._volume_overlay is None:
            self._create_volume_overlay()
        else:
            self._volume_var.set(int(self.volume * 100))
            self._volume_overlay.place(relx=0.5, rely=0.0, anchor=tk.N)
        if self._volume_hide_job:
            self.master.after_cancel(self._volume_hide_job)
        self._volume_hide_job = self.master.after(4000, self._hide_volume_overlay)

    def _hide_volume_overlay(self):
        if self._volume_overlay:
            self._volume_overlay.place_forget()
        self._volume_hide_job = None

    def _on_volume_change(self, val):
        self.volume = int(val) / 100.0
        if self._volume_hide_job:
            self.master.after_cancel(self._volume_hide_job)
        self._volume_hide_job = self.master.after(4000, self._hide_volume_overlay)
        # Debounce disk writes — drags fire this 30+ times per second.
        # Schedule a single write 500 ms after the last change.
        if getattr(self, '_volume_save_job', None):
            self.master.after_cancel(self._volume_save_job)
        self._volume_save_job = self.master.after(500, self._persist_volume)

    def _persist_volume(self):
        self._volume_save_job = None
        try:
            import json as _j
            with open("settings.json", "w") as _f:
                _j.dump({"volume": self.volume}, _f)
        except Exception:
            pass

    def mute_bmo(self, event=None):
        """Toggle audio mute. Heavy cleanup is dispatched to a worker so the
        Tk thread (and the rest of the UI) never blocks on proc.wait/join."""
        self.is_muted = not self.is_muted
        if self.is_muted:
            self.mute_label.place(relx=0.95, rely=0.05, anchor=tk.NE)

            old_state = self.current_state
            self.set_state(BotStates.SHHH, "Muted")

            # Snapshot processes to terminate, then clear lists immediately so
            # the worker can do its slow work without further race exposure.
            sounds_to_kill = self.active_sounds[:]
            self.active_sounds = []
            self.is_thinking_sound_playing = False
            thinking_proc = self.thinking_audio_process
            self.thinking_audio_process = None

            def _mute_cleanup_worker():
                for proc in sounds_to_kill:
                    try:
                        proc.terminate()
                        print(f"[MUTE] Terminated active sound process: {proc.pid}")
                    except Exception:
                        pass
                if thinking_proc is not None:
                    try:
                        thinking_proc.terminate()
                    except Exception:
                        pass
                self._kill_tts_pipeline()
            threading.Thread(target=_mute_cleanup_worker, daemon=True).start()

            # After 3 seconds, resume natural state
            def revert_state():
                if self.current_state == BotStates.SHHH:
                    self.set_state(old_state if old_state != BotStates.SHHH else BotStates.IDLE, "Muted")
            self.master.after(3000, revert_state)
        else:
            self.mute_label.place_forget()
            self.set_state(BotStates.HAPPY, "Unmuted!")
            def revert_state():
                if self.current_state == BotStates.HAPPY:
                    self.set_state(BotStates.IDLE, "Tap to speak")
            self.master.after(2000, revert_state)

    # --- ANIMATION & SOUND ENGINE ---
    def load_sounds(self):
        self.sounds = {
            "greeting_sounds": [],
            "ack_sounds": [],
            "thinking_sounds": [],
            "music": []
        }
        base = "sounds"
        for category in self.sounds.keys():
            path = os.path.join(base, category)
            if os.path.exists(path):
                self.sounds[category] = [os.path.join(path, f) for f in os.listdir(path) if f.lower().endswith('.wav')]

    def play_sound(self, category, sound_file=None):
        if self.is_muted:
            return None
        if sound_file is None:
            sounds = self.sounds.get(category, [])
            if not sounds:
                return None
            sound_file = random.choice(sounds)
        try:
            # For pre-recorded sounds, we'll manually set mouth_open to animate
            # while the sound plays, since aplay doesn't give us volume data.
            def animate_mouth_simple(proc):
                while proc.poll() is None:
                    # Randomly fluctuate mouth between 15 and 45 for pre-recorded speech
                    self.mouth_open = random.randint(15, 45)
                    time.sleep(0.08)
                self.mouth_open = 0

            proc = subprocess.Popen(['aplay', '-D', ALSA_DEVICE, '-q', '--buffer-time=500000', sound_file])
            self.active_sounds.append(proc)
            
            # Start mouth animation thread for this sound
            if category in ["greeting_sounds", "thinking_sounds"]:
                threading.Thread(target=animate_mouth_simple, args=(proc,), daemon=True).start()
            elif category == "music":
                self.set_state(BotStates.JAMMING, "Jamming!")

            # Cleanup thread to remove finished processes (guard against zombies)
            def cleanup():
                try:
                    proc.wait(timeout=600)  # Music can be long; cap at 10 min
                except subprocess.TimeoutExpired:
                    print(f"[SOUND] Cleanup timeout — terminating stuck proc {proc.pid}")
                    try: proc.terminate()
                    except Exception: pass
                if proc in self.active_sounds:
                    self.active_sounds.remove(proc)
                if category == "music" and self.current_state == BotStates.JAMMING:
                    self.set_state(BotStates.IDLE, "Tap to speak")
            threading.Thread(target=cleanup, daemon=True).start()
            return proc
        except Exception as e:
            print(f"Error playing sound {sound_file}: {e}")
            return None

    def load_animations(self):
        """Load PNG frames for each state from the faces/ directory."""
        self.animations = {}
        states = [d for d in os.listdir("faces") if os.path.isdir(os.path.join("faces", d))]
        for state in states:
            path = os.path.join("faces", state)
            files = sorted([f for f in os.listdir(path) if f.lower().endswith('.png')])
            frames = []
            for f in files:
                try:
                    img = Image.open(os.path.join(path, f))
                    # Ensure it's the right size
                    if img.size != (self.BG_WIDTH, self.BG_HEIGHT):
                        img = img.resize((self.BG_WIDTH, self.BG_HEIGHT), Image.Resampling.LANCZOS)
                    frames.append(ImageTk.PhotoImage(img))
                except Exception as e:
                    print(f"Error loading frame {f}: {e}")
            if frames:
                self.animations[state] = frames
        
        print(f"Loaded animations for: {list(self.animations.keys())}")
        self.tk_img = None

    # ── Night clock ───────────────────────────────────────────────────────────
    def _update_night_clock(self):
        """Show a dim red clock in place of the screensaver during the night hours."""
        want = (self.current_state == BotStates.SCREENSAVER
                and extras.night_clock_active(None, NIGHT_CLOCK_START_HOUR, NIGHT_CLOCK_END_HOUR))
        if not want:
            if self._clock_visible:
                self._hide_night_clock()
            return
        if self._clock_frame is None:
            frame = tk.Frame(self.master, bg='black')
            self._clock_time = tk.Label(frame, text="", fg='#960000', bg='black',
                                        font=('DejaVu Sans', -210, 'bold'))
            self._clock_date = tk.Label(frame, text="", fg='#5a0000', bg='black',
                                        font=('DejaVu Sans', -34, 'bold'))
            self._clock_time.place(relx=0.5, rely=0.44, anchor=tk.CENTER)
            self._clock_date.place(relx=0.5, rely=0.88, anchor=tk.CENTER)
            self._clock_frame = frame
        shown = extras.clock_text(None, NIGHT_CLOCK_12_HOUR)
        if shown != self._clock_last:
            self._clock_time.config(text=shown[0])
            self._clock_date.config(text=shown[1])
            self._clock_last = shown
        if not self._clock_visible:
            self._clock_frame.place(relx=0, rely=0, relwidth=1, relheight=1)
            self._clock_frame.lift()
            self._clock_visible = True
            print("[CLOCK] Night clock on")

    def _hide_night_clock(self):
        if self._clock_frame is not None:
            self._clock_frame.place_forget()
        if self._clock_visible:
            print("[CLOCK] Night clock off")
        self._clock_visible = False

    # ── Face buttons ──────────────────────────────────────────────────────────
    def on_key_talk(self, event=None):
        """Big circle: start listening without the wake word."""
        self.last_user_interaction = time.time()
        if self._clock_visible:
            self._hide_night_clock()
        if self.current_state in [BotStates.IDLE, BotStates.SCREENSAVER]:
            print("[KEY] Talk button")
            self.manual_wake_event.set()

    def stop_game(self, why=""):
        """End the game that is running. BMO's own screen only gets a tap or a button press during a game
        when the game is on the TV (or has lost the screen), and then BMO looked frozen: its face was up
        but nothing answered. A tap on the face or the triangle now brings BMO back."""
        proc = getattr(self, "_game_proc", None)
        if proc is None or proc.poll() is not None:
            return False
        print(f"[GAME] Stopped from BMO ({why})")
        self._game_stopped = True
        try:
            proc.terminate()
        except Exception as e:
            print(f"[GAME] Could not stop it: {e}")
        return True

    def on_key_cancel(self, event=None):
        """Triangle: stop music, and stop BMO talking for the rest of this turn."""
        self.last_user_interaction = time.time()
        print("[KEY] Cancel button")
        if self.current_state == BotStates.GAME and self.stop_game("triangle"):
            return
        self.stop_music()
        if self.current_state in [BotStates.SPEAKING, BotStates.THINKING]:
            self.cancel_event.set()
            try:
                self._kill_tts_pipeline()
            except Exception as e:
                print(f"[KEY] Could not stop speech: {e}")

    def on_key_menu(self, event=None):
        """Small circle: open the games menu."""
        self.last_user_interaction = time.time()
        if self.current_state in [BotStates.IDLE, BotStates.SCREENSAVER]:
            print("[KEY] Menu button")
            self.launch_game("menu")

    def on_key_volume(self, delta):
        if self.current_state == BotStates.GAME:
            return
        self.last_user_interaction = time.time()
        self.volume = max(0.0, min(1.0, round(self.volume + delta, 2)))
        try:
            self._show_volume_overlay()
            self._volume_var.set(int(self.volume * 100))
            self._persist_volume()
        except Exception as e:
            print(f"[KEY] Volume: {e}")

    # ── Songs and slideshow ───────────────────────────────────────────────────
    def stop_music(self):
        """Stop any sound that is playing and put the face back."""
        self._slides = []
        for proc in list(self.active_sounds):
            try:
                proc.terminate()
            except Exception:
                pass
        if self.current_state == BotStates.JAMMING:
            self.set_state(BotStates.IDLE, "Tap to speak")

    def start_song(self, file_name=None):
        """Play one song by file name, or a random one, with its pictures if there are any."""
        def worker():
            if not self._wait_until_idle({BotStates.SPEAKING, BotStates.THINKING}):
                return  # shutdown
            library = music_library.tracks()
            track = next((t for t in library if t["file"] == file_name), None) if file_name else None
            if track is None and library:
                track = random.choice(library)
            if track is None:
                print("[MUSIC] No songs in sounds/music")
                return
            print(f"[MUSIC] Playing {track['file']}")
            # BMO's speech player keeps the speaker open between sentences, which left the song locked out
            # ("Speaker busy" twelve times, then silence). Let the lead-in line finish, then close it.
            time.sleep(0.7)
            self._kill_tts_pipeline()
            self.is_thinking_sound_playing = False
            if self.thinking_audio_process is not None:
                try:
                    self.thinking_audio_process.terminate()
                except Exception:
                    pass
                self.thinking_audio_process = None
            time.sleep(0.2)
            self._slide_index = -1
            self._slide_next = 0.0
            self._slides = music_library.slides_for(track)
            proc = None
            for attempt in range(12):           # the speaker may still be finishing BMO's lead-in line
                proc = self.play_sound("music", track["path"])
                if not proc:
                    break
                try:
                    proc.wait(timeout=0.4)          # aplay quit at once: the device was busy
                except subprocess.TimeoutExpired:
                    break                           # still playing: good
                if proc.returncode == 0:
                    break
                print(f"[MUSIC] Speaker busy, retrying ({attempt + 1})")
                proc = None
                time.sleep(0.35)
            if not proc:
                self._slides = []
                if self.current_state == BotStates.JAMMING:
                    self.set_state(BotStates.IDLE, "Tap to speak")
                return
            self.set_state(BotStates.JAMMING, track["title"])
            try:
                proc.wait(timeout=600)
            except subprocess.TimeoutExpired:
                try: proc.terminate()
                except Exception: pass
            self._slides = []
            if self.current_state == BotStates.JAMMING:
                self.set_state(BotStates.IDLE, "Tap to speak")
        threading.Thread(target=worker, daemon=True).start()

    def _update_slideshow(self):
        """Show the next picture when it is due. Runs on the Tk thread."""
        now = time.time()
        if now < self._slide_next or not self._slides:
            return
        self._slide_next = now + SLIDE_SECONDS
        self._slide_index = (self._slide_index + 1) % len(self._slides)
        self._show_picture(self._slides[self._slide_index])

    def _screensaver_pictures(self, now):
        """The screen saver's pictures, looked up again every few minutes so new ones show up."""
        if now - self._saver_scan > 300:
            self._saver_scan = now
            pics = music_library.screensaver_pictures()
            if sorted(pics) != sorted(self._saver_pics):
                random.shuffle(pics)
                self._saver_pics, self._saver_index = pics, -1
        return self._saver_pics

    def _update_screensaver_pictures(self, now):
        if now < self._saver_next:
            return
        self._saver_next = now + SCREENSAVER_SECONDS
        self._saver_index = (self._saver_index + 1) % len(self._saver_pics)
        self._show_picture(self._saver_pics[self._saver_index])

    def _show_picture(self, path):
        try:
            img = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
            img = ImageOps.pad(img, (self.BG_WIDTH, self.BG_HEIGHT), Image.Resampling.LANCZOS, color="#000000")
            self._slide_image = ImageTk.PhotoImage(img)
            self.background_label.config(image=self._slide_image)
        except Exception as e:
            print(f"[SLIDES] Could not show {os.path.basename(path)}: {e}")

    # ── Games ─────────────────────────────────────────────────────────────────
    def launch_game(self, name="menu"):
        """Run a game (or the games menu) full screen, then say the score.

        BMO is marked busy for the whole game so it neither listens for the wake
        word nor starts the screensaver, and the idle watchdog is kept fed."""
        if self._game_proc is not None:
            return

        def worker():
            deadline = time.time() + 60
            while not self._try_claim_busy():          # wait for the current turn to end
                if self.stop_event.wait(0.2) or time.time() > deadline:
                    return
            result = None
            try:
                self._wait_until_idle({BotStates.SPEAKING, BotStates.THINKING}, timeout_s=30)
                self.master.after(0, self._hide_night_clock)
                self.set_state(BotStates.GAME, "Playing...")
                # The voice pipeline keeps the speaker open between sentences; let the game have it.
                time.sleep(0.6)
                self.stop_music()
                self._kill_tts_pipeline()
                self.is_thinking_sound_playing = False
                if self.thinking_audio_process is not None:
                    try:
                        self.thinking_audio_process.terminate()
                    except Exception:
                        pass
                    self.thinking_audio_process = None
                time.sleep(0.2)
                here = os.path.dirname(os.path.abspath(__file__))
                print(f"[GAME] Starting {name}")
                env = dict(os.environ, SDL_AUDIODRIVER="alsa", AUDIODEV=str(ALSA_DEVICE),
                           BMO_VOLUME=str(0.0 if self.is_muted else self.volume))
                self._game_proc = subprocess.Popen(
                    [sys.executable, "-m", "core.games", name], cwd=here, env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                lines = []
                while self._game_proc.poll() is None:
                    self.last_user_interaction = time.time()
                    if self.stop_event.wait(1.0):
                        self._game_proc.terminate()
                        return
                out = self._game_proc.stdout.read() or ""
                for line in out.splitlines():
                    if line.startswith("RESULT "):
                        try:
                            result = json.loads(line[7:])
                        except ValueError:
                            pass
                    else:
                        lines.append(line)
                if self._game_proc.returncode not in (0, None):
                    print(f"[GAME] Exited with code {self._game_proc.returncode}: {' | '.join(lines[-5:])}")
                print(f"[GAME] Result: {result}")
            except Exception as e:
                print(f"[GAME] Could not run {name}: {e}")
            finally:
                self._game_proc = None
                self.master.after(0, self.master.focus_force)
                self.set_state(BotStates.IDLE, "Tap to speak")
                try:
                    if result is None and getattr(self, "_game_stopped", False):
                        self._game_stopped = False
                        self.speak("Okay, games are off.")
                    elif result is None:
                        self.speak("BMO could not start the game. Sorry!")
                    else:
                        self._game_stopped = False
                        self.speak(extras.spoken_result(result))
                finally:
                    self._release_busy()

        threading.Thread(target=worker, daemon=True).start()

    # ── Spoken shutdown ───────────────────────────────────────────────────────
    # ── Battery ───────────────────────────────────────────────────────────────
    def _blackbox_loop(self):
        """Every 20 seconds: one line of vital signs to a file that survives a crash (core/blackbox.py)."""
        from core import away, blackbox, tvmode
        blackbox.write("---- BMO started ---- " + blackbox.vitals())
        while not self.stop_event.wait(20):
            try:
                did = away.tend()                    # away from home: tunnel up; back home: tunnel down
                if did:
                    print(f"[AWAY] home tunnel: {did}")
                    blackbox.write("home tunnel: " + did)
            except Exception as e:
                print(f"[AWAY] {e}")
            try:
                game = "yes" if self._game_proc is not None else ""
                try:
                    st = battery.read()
                    batt = "%s%%/%sV" % (st.get("percent"), st.get("volts"))
                except Exception:
                    batt = ""
                tv = ("on" if tvmode.on() else "off") + ("+connected" if tvmode.connected() else "")
                blackbox.write(blackbox.line(str(self.current_state), game, batt, tv))
            except Exception as e:
                print(f"[BLACKBOX] {e}")

    def _battery_loop(self):
        """Every 30 seconds: read the battery, warn when low, shut down cleanly when nearly empty."""
        if not os.path.exists(battery.BUS):
            print("[BATTERY] I2C bus is off; battery monitoring disabled")
            return
        monitor = battery.Monitor()
        while not self.stop_event.wait(30):
            try:
                status = battery.read()
            except OSError as e:
                print(f"[BATTERY] Gauge not answering: {e}")
                continue
            action = monitor.update(status)
            battery.save_status(status, monitor.rising(), monitor.draining())
            if action:
                print(f"[BATTERY] {action} at {status['percent']}% {status['volts']} V")
            if action == "warn":
                self._battery_say("BMO's battery is low. Please plug BMO in soon.")
            elif action == "shutdown":
                proc = self._game_proc
                if proc is not None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                self._battery_say("BMO's battery is empty. BMO is shutting down now. Good night!")
                self.shutdown_device()
                return

    def _battery_say(self, line):
        deadline = time.time() + 30
        while not self._try_claim_busy():
            if self.stop_event.wait(0.5) or time.time() > deadline:
                print(f"[BATTERY] Busy; could not say: {line}")
                return
        try:
            self.set_state(BotStates.LOW_BATTERY, "Low battery")
            self.speak(line)
        finally:
            self._release_busy()
            if self.current_state == BotStates.LOW_BATTERY:
                self.set_state(BotStates.IDLE, "Tap to speak")

    def _tv_stream_ready(self):
        """Get the TV stream ready at start up: the invisible second screen and Sunshine (ops/bmo_stream.py).
        Does nothing on a machine without Sunshine. Set BMO_TV_STREAM=0 to leave it off."""
        if os.environ.get("BMO_TV_STREAM", "1") == "0" or not os.path.exists("/usr/bin/sunshine"):
            return
        if self.stop_event.wait(timeout=20):         # let the desktop settle first
            return
        try:
            here = os.path.dirname(os.path.abspath(__file__))
            r = subprocess.run([sys.executable, os.path.join(here, "ops", "bmo_stream.py"), "up"],
                               capture_output=True, text=True, timeout=60)
            print("[TV] stream ready: " + " | ".join(r.stdout.strip().splitlines()))
        except Exception as e:
            print(f"[TV] stream set up failed: {e}")
        # Adding a screen makes the desktop drop BMO's face out of full screen (it shrinks to a small
        # window). Put it back, and check again a little later in case the desktop was still settling.
        for delay in (500, 4000, 12000):
            try:
                self.master.after(delay, self._full_screen_again)
            except Exception:
                pass
        try:
            self.master.after(20000, self._face_watch)
        except Exception:
            pass

    def _face_watch(self):
        """Every 10 seconds: if BMO's face has slid onto the TV's screen (it sits to the right of BMO's own,
        so the face then shows on the TV and BMO's screen goes blank), put it back on BMO."""
        try:
            if self.master.winfo_rootx() >= 400 or self.master.winfo_width() < 780:
                print(f"[TV] face found at x={self.master.winfo_rootx()}, moving it back to BMO's screen")
                self._full_screen_again()
        except Exception as e:
            print(f"[TV] face check failed: {e}")
        self.master.after(10000, self._face_watch)

    def _full_screen_again(self):
        try:
            if self.master.winfo_width() >= 780 and self.master.winfo_height() >= 460 and self.master.winfo_rootx() == 0:
                return
            self.master.attributes('-fullscreen', False)
            self.master.geometry("800x480+0+0")
            self.master.after(150, lambda: self.master.attributes('-fullscreen', True))
            print("[TV] face put back to full screen")
        except Exception as e:
            print(f"[TV] could not restore full screen: {e}")

    def wifi_switch(self, target):
        """Move to the phone hotspot or back to the home Wi-Fi, then say how it went."""
        def worker():
            from core import wifi
            self._wait_until_idle({BotStates.SPEAKING, BotStates.LISTENING}, poll_s=0.5, timeout_s=30)
            try:
                ok, line = wifi.switch(target)
            except Exception as e:
                ok, line = False, "BMO had trouble changing the Wi-Fi."
                print(f"[WIFI] error: {e}")
            print(f"[WIFI] {target}: {'ok' if ok else 'failed'}: {line}")
            self._wait_until_idle({BotStates.SPEAKING, BotStates.LISTENING}, poll_s=0.5, timeout_s=60)
            self.speak(line, msg="Wi-Fi")
        threading.Thread(target=worker, daemon=True).start()

    def tv_cast(self, on):
        """Show BMO on the den TV through its Chromecast (ops/bmo_tv.py), or stop."""
        def worker():
            unit = "bmo-tv"
            subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True)
            subprocess.run(["systemctl", "--user", "reset-failed", unit], capture_output=True)
            if not on:
                print("[TV] Stopped casting")
                return
            here = os.path.dirname(os.path.abspath(__file__))
            r = subprocess.run(["systemd-run", "--user", "--unit=" + unit, "--setenv=DISPLAY=:0",
                                "--working-directory=" + here, sys.executable, "ops/bmo_tv.py", "start"],
                               capture_output=True, text=True)
            print(f"[TV] Casting started: {r.returncode} {r.stderr.strip()[:120]}")
        threading.Thread(target=worker, daemon=True).start()

    def shutdown_device(self):
        """Power the Pi off after BMO has finished saying goodbye."""
        def worker():
            time.sleep(0.5)
            self._wait_until_idle({BotStates.SPEAKING, BotStates.THINKING}, timeout_s=20)
            time.sleep(1.0)
            try:
                self.brain.save_history(force=True)
            except Exception:
                pass
            print("[POWER] Shutting down at the user's request")
            for command in POWEROFF_COMMANDS:
                try:
                    r = subprocess.run(command, capture_output=True, text=True, timeout=20)
                    if r.returncode == 0:
                        return
                    print(f"[POWER] {command[0]} refused: {r.stderr.strip()}")
                except Exception as e:
                    print(f"[POWER] {command[0]} failed: {e}")
            self.speak("BMO is not allowed to shut down yet. The permission needs to be set up.")
        threading.Thread(target=worker, daemon=True).start()

    def update_animation(self):
        self._update_night_clock()
        if self.current_state == BotStates.JAMMING and self._slides:
            self._update_slideshow()
            if self.status_label.winfo_ismapped(): self.status_label.place_forget()
            self.master.after(250, self.update_animation)
            return
        if self.current_state == BotStates.DISPLAY_IMAGE:
            self.master.after(500, self.update_animation)
            return

        now = time.time()
        if self.current_state == BotStates.SCREENSAVER and self._screensaver_pictures(now):
            self._update_screensaver_pictures(now)
            if self.status_label.winfo_ismapped(): self.status_label.place_forget()
            self.master.after(250, self.update_animation)
            return
        self._saver_next = 0.0
        # Mood Logic
        if now - self.last_mood_change > self.mood_duration:
            self.current_mood = random.choice(list(self.expressions_map.keys()))
            self.last_mood_change = now
            print(f"[MOOD] BMO is now feeling: {self.current_mood}")

        # Screensaver on request: "bmo-ctl.sh saver-now" or "BMO, start the screen saver" leaves this flag
        if os.path.exists(SAVER_FLAG):
            try: os.remove(SAVER_FLAG)
            except OSError: pass
            if self.current_state == BotStates.IDLE:
                self._saver_scan = 0.0
                self.set_state(BotStates.SCREENSAVER, "Screensaver...")
        # Screensaver Auto-Trigger
        if self.current_state == BotStates.IDLE and (now - self.last_state_change) > SCREENSAVER_AFTER_SECONDS:
            self.set_state(BotStates.SCREENSAVER, "Screensaver...")

        # If in screensaver, pick expression randomly; change every 8-18 s
        display_state = self.current_state
        if self.current_state == BotStates.SCREENSAVER:
            if now >= self.screensaver_expr_until:
                mood_pool = self.expressions_map[self.current_mood]
                # 30 % chance to pull one extra from a random other mood for variety
                if random.random() < 0.30:
                    other = random.choice([m for m in self.expressions_map
                                           if m != self.current_mood])
                    candidates = mood_pool + self.expressions_map[other]
                else:
                    candidates = mood_pool
                self.screensaver_expr       = random.choice(candidates)
                self.screensaver_expr_dur   = random.uniform(8, 18)
                self.screensaver_expr_until = now + self.screensaver_expr_dur
            display_state = self.screensaver_expr

        # Hide text status label during screensaver
        if self.current_state == BotStates.SCREENSAVER:
            if self.status_label.winfo_ismapped(): self.status_label.place_forget()
        else:
            if not self.status_label.winfo_ismapped():
                self.status_label.place(relx=0.5, rely=0.92, anchor=tk.S)

        # Animation Loop
        frames = self.animations.get(display_state, self.animations.get(BotStates.IDLE, []))
        if frames:
            if display_state == BotStates.SPEAKING:
                # 1. Smooth out mouth movement with Exponential Moving Average (EMA)
                # This prevents the mouth from "jumping" instantly to closed
                # 0.4 weight on new value, 0.6 on old gives a nice ~100ms decay
                self.mouth_ema = (self.mouth_ema * 0.6) + (self.mouth_open * 0.4)
                
                num_frames = len(frames)
                if self.mouth_ema > 1:
                    # 2. Base intensity mapping from smoothed EMA
                    base_idx = int((self.mouth_ema / 60) * (num_frames - 1))
                    
                    # 3. Simulate Visemes (different mouth positions for different sounds)
                    # We cycle a 'jitter' offset every few frames to simulate shifting phonemes
                    # even when the volume is relatively steady.
                    if int(time.time() * 20) % 2 == 0:
                        self.mouth_viseme_jitter = random.randint(-1, 1)

                    idx = base_idx + self.mouth_viseme_jitter
                    self.current_frame = min(num_frames - 1, max(0, idx))
                else:
                    self.current_frame = 0 # Closed
            else:
                self.current_frame = (self.current_frame + 1) % len(frames)

            # Skip the Tk reconfigure when nothing actually changed — avoids
            # syscalls when the speaking EMA holds the same frame for a while.
            new_key = (display_state, self.current_frame)
            if getattr(self, '_last_render_key', None) != new_key:
                self.tk_img = frames[self.current_frame]
                self.background_label.config(image=self.tk_img)
                self._last_render_key = new_key

        # Dynamic frame rate: 40ms (25fps) for speaking lip-sync, 120ms for everything else
        interval = 40 if display_state == BotStates.SPEAKING else 120
        self.master.after(interval, self.update_animation)

    # --- AUDIO INPUT ---
    def _get_mic(self):
        """Return the shared microphone stream, opening it if needed."""
        if self._mic is None:
            self._mic = MicStream(MIC_DEVICE_INDEX, samplerate=MIC_SAMPLE_RATE)
        if not self._mic.running:
            self._mic.start()
        return self._mic

    def _reset_mic(self):
        """Close the microphone stream so the next _get_mic() reopens it."""
        if self._mic is not None:
            self._mic.close()
        self._decimator.reset()

    def wait_for_wakeword(self, oww):
        """Block until the wake word is heard (or the screen is tapped).

        Every block is passed to the wake word model.  The model expects a
        continuous stream; skipping the quiet blocks (as earlier versions did)
        hands it chopped-up speech and lowers its scores."""
        print(f"[EARS] Waiting for wake word... (Index: {MIC_DEVICE_INDEX}, Rate: {MIC_SAMPLE_RATE})")

        retry_count = 0
        was_busy = False
        seg_ms, seg_quiet_ms, seg_best = 0, 0, 0.0
        while not self.stop_event.is_set():
            try:
                mic = self._get_mic()
                last_data_time = time.time()
                # Start clean: whatever queued up while BMO was answering is
                # BMO's own voice, and must not be able to wake it again.
                mic.flush()
                self._decimator.reset()
                oww.reset()
                while not self.stop_event.is_set():
                    if self.manual_wake_event.is_set():
                        self.manual_wake_event.clear()
                        print("[EARS] Wake triggered via tap.")
                        mic.flush()
                        return True

                    block = mic.read(timeout=0.5)

                    if self.is_busy:
                        # BMO is talking or working: drop the audio so it does
                        # not wake itself, and start the model fresh afterwards.
                        was_busy = True
                        last_data_time = time.time()
                        continue
                    if was_busy:
                        was_busy = False
                        mic.flush()
                        self._decimator.reset()
                        oww.reset()
                        continue

                    if block is None:
                        if time.time() - last_data_time > 2.0:
                            raise RuntimeError(
                                f"microphone stopped delivering audio (overflows so far: {mic.overflows})")
                        continue
                    last_data_time = time.time()
                    if retry_count:
                        print("[EARS] Microphone is delivering audio again.")
                        retry_count = 0
                        if self.current_state == BotStates.ERROR:
                            self.set_state(BotStates.IDLE, "Tap to speak")

                    rms = block_rms(block)
                    self._noise_floor.add(rms)
                    audio_16k = self._decimator.process(block)
                    oww.predict(audio_16k)

                    best = 0.0
                    for key in oww.prediction_buffer.keys():
                        score = oww.prediction_buffer[key][-1]
                        best = max(best, score)
                        if score > WAKE_WORD_THRESHOLD:
                            print(f"[EARS] Wake Word Detected: {key} (Score: {score:.2f})")
                            oww.reset()
                            return True

                    # Diagnostic: whenever somebody speaks near BMO without waking
                    # it, log how long they spoke and the best wake score in that
                    # stretch.  Shows whether a missed "Hey BMO" was heard and
                    # scored low, or was not heard at all.  No audio or words are kept.
                    if rms >= max(self._noise_floor.value * 2.5, 400.0):
                        seg_ms += 80
                        seg_quiet_ms = 0
                        seg_best = max(seg_best, best)
                    elif seg_ms:
                        seg_quiet_ms += 80
                        seg_best = max(seg_best, best)
                        if seg_quiet_ms >= 640:
                            if seg_ms >= 400:
                                print(f"[EARS] Heard {seg_ms / 1000:.1f}s of speech, no wake "
                                      f"(best score {seg_best:.2f}, need {WAKE_WORD_THRESHOLD})")
                            seg_ms, seg_quiet_ms, seg_best = 0, 0, 0.0
            except Exception as e:
                retry_count += 1
                print(f"[EARS] Audio Input Error (Attempt {retry_count}): {e}")
                self._reset_mic()
                self.set_state(BotStates.ERROR, "Mic Error")
                if retry_count >= 4:
                    # Reopening the stream is not helping.  Leave, and let the
                    # service manager start a fresh process (about 10 s), which
                    # is the only thing that reliably clears a stuck sound device.
                    print("[EARS] Microphone will not recover; exiting so the service restarts BMO.")
                    try:
                        self.brain.save_history(force=True)
                    except Exception:
                        pass
                    os._exit(3)
                if self.stop_event.wait(timeout=0.5):
                    return False
                # Try to go back to IDLE if we were in ERROR
                if self.current_state == BotStates.ERROR:
                    self.set_state(BotStates.IDLE, "Retrying mic...")
        return False

    def record_audio(self):
        """Record the user's request and return a 16 kHz WAV path, or None.

        Reads from the same stream the wake word loop uses, so nothing said
        straight after "Hey BMO" is lost.  When to stop is decided by
        EndpointDetector, which works in milliseconds and compares against the
        room's measured background level.  Returns None when nobody spoke."""
        print("Recording...")
        filename = os.path.join(os.path.dirname(os.path.abspath(__file__)), "input.wav")
        frames = []
        detector = EndpointDetector(noise_rms=self._noise_floor.value, speech_factor=SPEECH_FACTOR,
                                    min_speech_rms=MIN_SPEECH_RMS)
        last_block_at = time.time()

        try:
            mic = self._get_mic()
            while not self.stop_event.is_set():
                block = mic.read(timeout=0.5)
                if block is None:
                    # Watchdog: USB unplug or driver crash mid-recording.
                    if time.time() - last_block_at > 3.0:
                        print("[REC] Watchdog: microphone stopped delivering audio.")
                        self._reset_mic()
                        break
                    continue
                last_block_at = time.time()
                frames.append(block)
                rms = block_rms(block)
                # Mouth movement while listening follows the input level.
                if self.current_state == BotStates.LISTENING:
                    self.mouth_open = min(60, rms / 25)
                if detector.feed(rms):
                    break
        except Exception as e:
            print(f"Recording Error: {e}")
            self._reset_mic()
            self.set_state(BotStates.ERROR, "Mic Error")
            self.mouth_open = 0
            return None

        self.mouth_open = 0  # Reset
        print(f"[REC] {detector.summary()}")
        # Close the microphone while BMO thinks and speaks; the wake loop opens
        # a fresh stream afterwards.  Left open through a long spoken reply the
        # stream piled up overflows and then stalled (seen twice, 12 Nov 2026).
        self._reset_mic()
        if not frames or not detector.heard_speech:
            return None
        data = np.concatenate(frames)

        # Down-sample 48 kHz -> 16 kHz with a polyphase filter. 48000 / 3 = 16000 exactly.
        import scipy.io.wavfile
        ratio = MIC_SAMPLE_RATE // 16000
        if MIC_SAMPLE_RATE == 16000 or ratio < 2:
            data_16k = data
        else:
            data_16k = scipy.signal.resample_poly(data.astype(np.float32), 1, ratio)
            data_16k = np.clip(data_16k, -32768, 32767).astype(np.int16)
        scipy.io.wavfile.write(filename, 16000, data_16k)
        return filename
    # --- TIMERS & REMINDERS ---
    def start_timer_thread(self, minutes, message):
        def timer_worker():
            print(f"[TIMER SET] for {minutes} minutes. Message: {message}")
            # Wait on stop_event so app shutdown drains the timer immediately.
            if self.stop_event.wait(timeout=minutes * 60):
                print(f"[TIMER CANCELLED] (app shutting down): {message}")
                return
            print(f"[TIMER DONE] {message}")
            
            # Wait for BMO to finish speaking/listening to avoid ALSA conflicts
            self._wait_until_idle({BotStates.SPEAKING, BotStates.LISTENING}, poll_s=1.0, timeout_s=120)
                
            # Interject the alarm
            old_state = self.current_state
            self.set_state(BotStates.HAPPY, "Reminder!")
            # Play an alert noise if we have one
            alert_proc = self.play_sound("ack_sounds")
            if alert_proc:
                alert_proc.wait()
                
            self.speak(message, msg="Reminder!")
            
            # Return BMO to whatever they were doing (e.g. IDLE or SCREENSAVER)
            time.sleep(1)
            if self.current_state == BotStates.IDLE:
                self.set_state(old_state if old_state != BotStates.HAPPY else BotStates.IDLE, "Ready")
                
        threading.Thread(target=timer_worker, daemon=True).start()

    # --- STT & TTS ---
    def transcribe(self, filename):
        print("Transcribing...")
        return transcribe_audio(filename)

    def play_audio_with_sync(self, audio_data_input):
        """Play PCM audio and update mouth_open in real-time for sync. 
        Supports both bytes and file-like streams."""
        from core.config import ALSA_DEVICE
        import io

        # 22050 Hz, 16-bit, Mono (Piper default)
        sample_rate = 22050
        # Reduced chunk size for more reactive lip-sync updates (roughly every 23ms)
        chunk_size = 512 # samples 

        if isinstance(audio_data_input, bytes):
            stream = io.BytesIO(audio_data_input)
        else:
            stream = audio_data_input

        # Start aplay with a much larger buffer to prevent stuttering during CPU/NPU spikes.
        # --buffer-time=500000 is 500ms, which provides a very stable buffer for the Pi 5.
        aplay_cmd = ["aplay", "-D", ALSA_DEVICE, "-r", str(sample_rate), "-f", "S16_LE", "-t", "raw", "-q", "--buffer-time=500000"]
        
        # Stop the thinking sound ONCE before retrying — not on every attempt.
        self.is_thinking_sound_playing = False
        if self.thinking_audio_process is not None:
            try:
                self.thinking_audio_process.terminate()
                self.thinking_audio_process.wait(timeout=0.5)
            except Exception:
                pass
            self.thinking_audio_process = None

        # Hardware Retry Loop: If the thinking sound hasn't fully released the
        # hardware yet, we retry a few times before giving up.
        proc = None
        for attempt in range(10):
            try:
                proc = subprocess.Popen(aplay_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
                # Quick check if it failed immediately (e.g. Device Busy)
                time.sleep(0.1)
                if proc.poll() is not None:
                    _, err = proc.communicate()
                    if b"Device or resource busy" in err:
                        print(f"[DEBUG] Audio device busy (attempt {attempt+1}/10), retrying...")
                        time.sleep(0.3)
                        continue
                break # Success
            except Exception as e:
                print(f"[DEBUG] Audio startup error: {e}")
                time.sleep(0.3)

        if not proc or proc.poll() is not None:
            print("[DEBUG] Failed to open audio device after retries.")
            return

        interrupted = False
        try:
            start_time = time.time()
            chunk_idx = 0

            while not self.stop_event.is_set():
                if self.is_muted:
                    interrupted = True
                    break

                # 1024 samples * 2 bytes per sample (S16_LE)
                raw_chunk = stream.read(chunk_size * 2)
                if not raw_chunk:
                    break

                # Lip-sync from unscaled signal, then apply software volume
                audio_chunk = np.frombuffer(raw_chunk, dtype=np.int16)
                vol = np.sqrt(np.mean(audio_chunk.astype(np.float32)**2))
                if self.current_state == BotStates.SPEAKING:
                    self.mouth_open = min(60, vol / 25)

                vol_scale = getattr(self, 'volume', VOLUME)
                if vol_scale != 1.0:
                    scaled = np.clip(audio_chunk.astype(np.float32) * vol_scale, -32768, 32767).astype(np.int16)
                    write_chunk = scaled.tobytes()
                else:
                    write_chunk = raw_chunk

                try:
                    proc.stdin.write(write_chunk)
                    proc.stdin.flush()
                except (BrokenPipeError, OSError) as e:
                    print(f"[DEBUG] aplay write error: {e}")
                    break

                # No manual pacing — aplay's hardware buffer back-pressures stdin.write naturally.

            # stop_event firing mid-stream is also an interruption
            if self.stop_event.is_set():
                interrupted = True
        finally:
            if proc.stdin:
                try: proc.stdin.close()
                except Exception: pass
            if not interrupted:
                # Natural end of stream — let aplay drain its 500ms ALSA buffer fully
                # before we exit, otherwise the last words are cut off.
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    try: proc.terminate()
                    except Exception: pass
            else:
                # Muted or stopped — kill immediately for instant silence
                try: proc.terminate()
                except Exception: pass
            self.mouth_open = 0
            self.mouth_ema = 0 # Final reset to closed

    def _warmup_piper(self):
        """Pre-spawn Piper (without aplay) to hide model-load latency behind STT.
        Safe to call repeatedly — no-op if Piper is already running."""
        if self._piper_proc is not None and self._piper_proc.poll() is None:
            return
        from core.config import PIPER_CMD, PIPER_MODEL
        try:
            self._piper_proc = subprocess.Popen(
                [PIPER_CMD, "--model", PIPER_MODEL, "--output_raw"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            print("[TTS] Piper warmed up.")
        except Exception as e:
            print(f"[TTS] Piper warmup failed: {e}")
            self._piper_proc = None

    def _start_tts_turn(self):
        """Start a persistent Piper + aplay pipeline for a single speaking turn.

        Piper is kept alive for the entire turn so the TTS model is loaded only
        once.  Every sentence is written to Piper's stdin; a reader thread pumps
        the raw PCM output into aplay continuously — no per-sentence startup gap.
        Reuses a pre-warmed Piper from _warmup_piper() if available.
        """
        from core.config import PIPER_CMD, PIPER_MODEL, ALSA_DEVICE

        # Detect a pre-warmed Piper (loaded but not yet wired to aplay/reader)
        piper_warm = (
            self._piper_proc is not None and self._piper_proc.poll() is None
            and self._piper_reader_thread is None and self._tts_aplay is None
        )
        if not piper_warm:
            self._kill_tts_pipeline()

        # Release ALSA by stopping the thinking sound ONCE before the retry loop
        self.is_thinking_sound_playing = False
        if self.thinking_audio_process is not None:
            try:
                self.thinking_audio_process.terminate()
                self.thinking_audio_process.wait(timeout=0.5)
            except Exception:
                pass
            self.thinking_audio_process = None

        # Start aplay (retry on busy ALSA device)
        aplay_cmd = ["aplay", "-D", ALSA_DEVICE, "-r", "22050", "-f", "S16_LE",
                     "-t", "raw", "-q", "--buffer-time=500000"]
        for attempt in range(10):
            try:
                self._tts_aplay = subprocess.Popen(aplay_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
                time.sleep(0.05)
                if self._tts_aplay.poll() is not None:
                    _, err = self._tts_aplay.communicate()
                    if b"Device or resource busy" in err:
                        print(f"[TTS] Audio device busy (attempt {attempt+1}/10), retrying...")
                        time.sleep(0.3)
                        continue
                break
            except Exception as e:
                print(f"[TTS] aplay startup error: {e}")
                time.sleep(0.3)

        if self._tts_aplay is None or self._tts_aplay.poll() is not None:
            print("[TTS] Failed to open audio device after retries.")
            self._tts_aplay = None
            return

        # Spawn Piper if not already warmed up
        if not piper_warm:
            self._piper_proc = subprocess.Popen(
                [PIPER_CMD, "--model", PIPER_MODEL, "--output_raw"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )

        # Reader thread: Piper stdout → aplay stdin (with lip-sync)
        self._piper_reader_thread = threading.Thread(
            target=self._piper_to_aplay_loop, daemon=True
        )
        self._piper_reader_thread.start()

    def _piper_to_aplay_loop(self):
        """Read Piper's raw PCM output and stream it into aplay with lip-sync."""
        chunk_size = 512  # samples (~23 ms at 22050 Hz)
        start_time = None
        chunk_idx = 0

        while True:
            try:
                raw_chunk = self._piper_proc.stdout.read(chunk_size * 2)
            except Exception:
                break
            if not raw_chunk:
                break  # Piper stdout closed — all audio transferred

            if self.is_muted:
                break  # mute_bmo will kill the pipeline

            if start_time is None:
                start_time = time.time()

            # Lip-sync from unscaled signal, then apply software volume before playback
            audio_chunk = np.frombuffer(raw_chunk, dtype=np.int16)
            vol = np.sqrt(np.mean(audio_chunk.astype(np.float32) ** 2))
            if self.current_state == BotStates.SPEAKING:
                self.mouth_open = min(60, vol / 25)

            vol_scale = getattr(self, 'volume', VOLUME)
            if vol_scale != 1.0:
                scaled = np.clip(audio_chunk.astype(np.float32) * vol_scale, -32768, 32767).astype(np.int16)
                write_chunk = scaled.tobytes()
            else:
                write_chunk = raw_chunk

            try:
                self._tts_aplay.stdin.write(write_chunk)
                self._tts_aplay.stdin.flush()
            except (BrokenPipeError, OSError) as e:
                print(f"[TTS] aplay write error: {e}")
                break

            # No manual pacing: aplay's 500 ms hardware buffer applies natural
            # back-pressure on stdin.write once it's full. The old time.sleep()
            # could stack on top of that and starve the buffer briefly.

        self.mouth_open = 0
        self.mouth_ema = 0

    def _write_to_piper(self, text):
        """Write one line of cleaned text to the persistent Piper process."""
        if self._piper_proc is None or self._piper_proc.poll() is not None or self._tts_aplay is None:
            return
        try:
            self._piper_proc.stdin.write((text + "\n").encode("utf-8"))
            self._piper_proc.stdin.flush()
        except (BrokenPipeError, OSError) as e:
            print(f"[TTS] Piper stdin write error: {e}")

    def _end_tts_turn(self, drain=True):
        """Close the Piper + aplay pipeline at the end of a speaking turn.

        Closing Piper's stdin signals it to finish processing.  We then wait for
        the reader thread to transfer all remaining audio into aplay, then close
        aplay's stdin and optionally wait for its hardware buffer to drain.
        """
        # Signal Piper to finish — it will write remaining audio then close stdout
        if self._piper_proc is not None:
            try:
                self._piper_proc.stdin.close()
            except Exception:
                pass

        # Wait for reader thread to pump all remaining audio into aplay.
        # The thread paces itself at real-time audio speed, so a 60-second
        # response takes ~60 seconds — use a generous timeout here.
        if self._piper_reader_thread is not None:
            self._piper_reader_thread.join(timeout=300.0)
            self._piper_reader_thread = None

        # Reap Piper process
        if self._piper_proc is not None:
            try:
                self._piper_proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    self._piper_proc.terminate()
                except Exception:
                    pass
            self._piper_proc = None

        # Close aplay — it will drain its hardware buffer then exit
        if self._tts_aplay is not None:
            try:
                self._tts_aplay.stdin.close()
            except Exception:
                pass
            if drain:
                try:
                    self._tts_aplay.wait(timeout=10.0)
                except subprocess.TimeoutExpired:
                    try:
                        self._tts_aplay.terminate()
                    except Exception:
                        pass
            else:
                try:
                    self._tts_aplay.terminate()
                except Exception:
                    pass
            self._tts_aplay = None

        self.mouth_open = 0
        self.mouth_ema = 0

    def _kill_tts_pipeline(self):
        """Hard-kill the Piper + aplay pipeline without draining (used by mute / turn start).

        Tries a non-blocking acquire of `speak_lock` first so we don't race a
        concurrent _start_tts_turn(); if we can't get it, we still proceed
        (mute must always win) but the brief lock-attempt window narrows the
        overlap with another thread that's mid-startup."""
        got_lock = self.speak_lock.acquire(blocking=False)
        try:
            self._kill_tts_pipeline_unlocked()
        finally:
            if got_lock:
                self.speak_lock.release()

    def _kill_tts_pipeline_unlocked(self):
        if self._piper_proc is not None:
            try:
                self._piper_proc.stdin.close()
            except Exception:
                pass
            try:
                self._piper_proc.terminate()
            except Exception:
                pass

        if self._piper_reader_thread is not None:
            self._piper_reader_thread.join(timeout=1.0)
            self._piper_reader_thread = None

        if self._piper_proc is not None:
            try:
                self._piper_proc.wait(timeout=1.0)
            except Exception:
                pass
            self._piper_proc = None

        if self._tts_aplay is not None:
            try:
                self._tts_aplay.terminate()
            except Exception:
                pass
            self._tts_aplay = None

        self.mouth_open = 0
        self.mouth_ema = 0

    def speak(self, text, msg="Speaking...", end_of_turn=True):
        """Synthesize text via Piper and play it through aplay.

        Uses a persistent Piper process for the entire turn so the TTS model is
        loaded only once — eliminating the per-sentence startup gap that caused
        unnatural pauses in multi-sentence responses.
        """
        from core.tts import clean_text_for_speech

        clean_text = clean_text_for_speech(text)
        if not clean_text or not any(c.isalnum() for c in clean_text):
            if end_of_turn:
                self._end_tts_turn()
            return

        print(f"[TTS] {'Final' if end_of_turn else 'Mid'}: '{clean_text[:70]}'")

        # Transition to SPEAKING state immediately for responsive lip-sync
        if self.current_state != BotStates.DISPLAY_IMAGE:
            if msg is not None:
                self.set_state(BotStates.SPEAKING, msg)
            elif self.current_state != BotStates.SPEAKING:
                self.current_state = BotStates.SPEAKING
                self.current_frame = 0
                self.last_state_change = time.time()

        with self.speak_lock:
            try:
                if not self.is_muted:
                    # Lazily start the pipeline on the first sentence of a turn
                    if self._piper_proc is None or self._piper_proc.poll() is not None or self._tts_aplay is None:
                        self._start_tts_turn()
                        if self._piper_proc is None:
                            # Failed to start — skip audio, still transition state
                            if end_of_turn and self.current_state == BotStates.SPEAKING:
                                self.set_state(BotStates.IDLE, "Tap to speak")
                            return

                    # Write text to the running Piper (returns immediately)
                    self._write_to_piper(clean_text)

                    if end_of_turn:
                        # Block until all audio has finished playing
                        self._end_tts_turn(drain=True)
                    # else: pipeline stays open, next sentence streams in gaplessly
                else:
                    time.sleep(0.2)
                    if end_of_turn:
                        self._end_tts_turn(drain=False)
            except Exception as e:
                print(f"[TTS] speak() error: {e}")
                self.mouth_open = 0
                self._end_tts_turn(drain=False)

        # Return face to IDLE after the final sentence of the turn
        if end_of_turn and self.current_state == BotStates.SPEAKING:
            if msg is not None:
                self.set_state(BotStates.IDLE, "Tap to speak")
            else:
                self.current_state = BotStates.IDLE
                self.current_frame = 0
                self.last_state_change = time.time()




    def _handle_response_chunk(self, chunk, is_last=True):
        """Processes a single chunk from the LLM, handling actions and speech."""
        if not chunk.strip():
            return
            
        # These will be updated in the main loop via side effects on self
        # or we can just use self.current_image_url etc.
        # But to match existing logic, we'll use regex here
        
        # 1. Handle JSON actions (brace-balanced — handles nested objects + lax spacing)
        action_data, span = extract_json_object(chunk)
        if action_data is not None:
            if action_data.get("action") == "take_photo":
                self.taking_photo = True
                return
            if action_data.get("action") == "display_image":
                self.current_image_url = action_data.get("image_url")
                chunk = (chunk[:span[0]] + chunk[span[1]:]).strip()
            elif action_data.get("action") == "set_expression":
                expr = (action_data.get("value") or "").lower()
                allowed = {
                    BotStates.HAPPY, BotStates.SAD, BotStates.ANGRY, BotStates.SURPRISED,
                    BotStates.SLEEPY, BotStates.DIZZY, BotStates.CHEEKY, BotStates.HEART,
                    BotStates.STARRY_EYED, BotStates.CONFUSED, BotStates.BORED,
                    BotStates.CURIOUS, BotStates.DAYDREAM, BotStates.JAMMING,
                    BotStates.SHHH, BotStates.LOW_BATTERY,
                }
                if expr in allowed:
                    self.set_state(expr, f"Feeling {expr}...")
                chunk = (chunk[:span[0]] + chunk[span[1]:]).strip()
            elif action_data.get("action") == "play_music":
                self.start_song(action_data.get("file"))
                chunk = (chunk[:span[0]] + chunk[span[1]:]).strip()
            elif action_data.get("action") == "stop_music":
                self.stop_music()
                chunk = (chunk[:span[0]] + chunk[span[1]:]).strip()
            elif action_data.get("action") == "play_game":
                self.launch_game(str(action_data.get("game") or "menu"))
                chunk = (chunk[:span[0]] + chunk[span[1]:]).strip()
            elif action_data.get("action") == "listen":
                # BMO asked a question: open the microphone for the answer, no wake word needed.
                def listen_worker():
                    end = time.time() + 30
                    time.sleep(0.5)
                    while self.is_busy and time.time() < end:   # until the question has been spoken
                        time.sleep(0.2)
                    if self._wait_until_idle({BotStates.SPEAKING, BotStates.THINKING}, timeout_s=30):
                        time.sleep(0.4)
                        if self.current_state in [BotStates.IDLE, BotStates.SCREENSAVER]:
                            self.manual_wake_event.set()
                threading.Thread(target=listen_worker, daemon=True).start()
                chunk = (chunk[:span[0]] + chunk[span[1]:]).strip()
            elif action_data.get("action") == "shutdown":
                self.shutdown_device()
                chunk = (chunk[:span[0]] + chunk[span[1]:]).strip()
            elif action_data.get("action") == "screensaver":
                def saver_later():
                    self._wait_until_idle({BotStates.SPEAKING, BotStates.THINKING}, timeout_s=20)
                    time.sleep(1.5)
                    open(SAVER_FLAG, "w").close()
                threading.Thread(target=saver_later, daemon=True).start()
                chunk = (chunk[:span[0]] + chunk[span[1]:]).strip()
            elif action_data.get("action") == "wifi":
                self.wifi_switch(action_data.get("target", "hotspot"))
                chunk = (chunk[:span[0]] + chunk[span[1]:]).strip()
            elif action_data.get("action") in ("tv_on", "tv_off"):
                self.tv_cast(action_data.get("action") == "tv_on")
                chunk = (chunk[:span[0]] + chunk[span[1]:]).strip()
            elif action_data.get("action") == "set_timer":
                # Real handler — was advertised in the system prompt but
                # silently ignored.  Coerce minutes safely; clamp to [0.05, 720].
                try:
                    raw_min = action_data.get("minutes", 0)
                    minutes = float(raw_min)
                    minutes = max(0.05, min(720.0, minutes))  # 3 s … 12 h
                    msg_text = action_data.get("message") or "Timer is up!"
                    self.start_timer_thread(minutes, str(msg_text))
                    print(f"[TIMER] Scheduled: {minutes} min — {msg_text!r}")
                except (TypeError, ValueError) as e:
                    print(f"[TIMER] Bad set_timer payload {action_data!r}: {e}")
                chunk = (chunk[:span[0]] + chunk[span[1]:]).strip()

        # 2. Speak the remaining text (unless the triangle button cancelled this turn)
        if self.cancel_event.is_set():
            return
        if chunk.strip():
            self.speak(chunk, msg=None, end_of_turn=is_last)

    # --- MAIN LOOP ---
    def main_loop(self):
        time.sleep(1) # Let UI settle
        
        # Load Wake Word
        self.set_state(BotStates.WARMUP, "Loading Ear...")
        try:
            oww = Model(wakeword_model_paths=[WAKE_WORD_MODEL])
        except Exception as e:
            print(f"Failed to load wakeword model: {e}")
            self.set_state(BotStates.ERROR, "Wake Word Error")
            return

        self.set_state(BotStates.SPEAKING, "Ready!")
        greeting_proc = self.play_sound("greeting_sounds")
        if greeting_proc:
            def _await_greeting():
                greeting_proc.wait()
                if self.current_state == BotStates.SPEAKING:
                    self.set_state(BotStates.IDLE, "Tap to speak")
            threading.Thread(target=_await_greeting, daemon=True).start()
        else:
            self.set_state(BotStates.IDLE, "Tap to speak")

        while not self.stop_event.is_set():
            # 1. Wait for Wake Word
            self._release_busy()
            if self.wait_for_wakeword(oww):
                # Block briefly if a trigger flow is mid-run; gives up after 2 s
                if not self._busy_lock.acquire(timeout=2.0):
                    print("[MAIN] Couldn't claim busy lock; another flow is running.")
                    continue
                self.is_busy = True
                self.last_user_interaction = time.time()
                # 2. Record
                self.set_state(BotStates.LISTENING, "Listening...")
                self.cancel_event.clear()
                # Pre-warm Piper in parallel with STT so the first TTS chunk has zero start-up gap
                threading.Thread(target=self._warmup_piper, daemon=True).start()
                wav_file = self.record_audio()
                
                # 3. Transcribe
                self.set_state(BotStates.THINKING, "Transcribing...")
                self._thinking_sound_start()

                # Nobody spoke (or the mic failed): skip Whisper, which would
                # only invent text from silence, and go back to listening.
                t_stt = time.time()
                user_text = self.transcribe(wav_file) if wav_file else ""
                print(f"User Transcribed: {user_text}")
                print(f"[TIMING] speech to text {time.time() - t_stt:.2f}s")
                
                if len(user_text) < 2:
                    self.set_state(BotStates.IDLE, "Tap to speak")
                    self._release_busy()
                    self._thinking_sound_stop()
                    continue

                # 4. LLM
                self.set_state(BotStates.THINKING, "Thinking...")

                # We DO NOT stop the thinking sound loop here.
                # Let it continue playing its current sound seamlessly while the LLM thinks.


                try:
                    full_response = ""
                    self.current_image_url = None
                    self.taking_photo = False
                    
                    # Lock LLM access to prevent screensaver interference
                    with self.llm_lock:
                        # Use a peekable-style approach to detect the last chunk
                        gen = self.brain.stream_think(user_text)
                        try:
                            chunk = next(gen)
                            while True:
                                try:
                                    next_chunk = next(gen)
                                    # If we got here, 'chunk' is not the last one
                                    self._handle_response_chunk(chunk, is_last=False)
                                    full_response += chunk
                                    chunk = next_chunk
                                except StopIteration:
                                    # 'chunk' was the last one
                                    self._handle_response_chunk(chunk, is_last=True)
                                    full_response += chunk
                                    break
                        except StopIteration:
                            pass

                    image_url = self.current_image_url
                    taking_photo = self.taking_photo
                    
                    if taking_photo:
                        self.set_state(BotStates.CAPTURING, "Taking Photo...")
                        try:
                            # Try libcamera-still (older) or rpicam-still (newer Pi OS)
                            cam_cmd = None
                            for candidate in ['libcamera-still', 'rpicam-still']:
                                r = subprocess.run(['which', candidate], capture_output=True)
                                if r.returncode == 0:
                                    cam_cmd = candidate
                                    break
                            if cam_cmd is None:
                                raise FileNotFoundError("No camera command found (libcamera-still / rpicam-still)")
                            # Cap at 15 s — camera firmware can hang on USB glitches
                            subprocess.run(
                                [cam_cmd, '-o', 'temp.jpg', '--width', '640', '--height', '480',
                                 '--nopreview', '-t', '2000', '--autofocus-mode', 'continuous'],
                                check=True, timeout=15,
                            )
                            import base64
                            with open('temp.jpg', 'rb') as img_file:
                                b64_string = base64.b64encode(img_file.read()).decode('utf-8')
                            self.set_state(BotStates.THINKING, "Analyzing...")
                            self._thinking_sound_start()  # Idempotent — reuses existing loop if alive
                            response = self.brain.analyze_image(b64_string, user_text)
                            self._thinking_sound_stop()
                            # Clean up the captured image — we don't need it anymore
                            try:
                                if os.path.exists('temp.jpg'):
                                    os.remove('temp.jpg')
                            except Exception:
                                pass
                            self.speak(response)
                        except FileNotFoundError as e:
                            print(f"Camera Error: {e}")
                            self.speak("Hmm, BMO doesn't seem to have a camera connected right now. I can't take a photo!")

                        except subprocess.TimeoutExpired:
                            print("Camera Error: capture timed out after 15 s")
                            self.speak("My camera took too long to respond. Let's try that again later!")

                        except Exception as e:
                            print(f"Camera Error: {e}")
                            self.speak("I tried to take a photo, but my camera isn't working.")
                    
                    # 5. Display Image (if any). The pre-LLM lead-in (from
                    # _quick_lead_in in core/llm.py) was already streamed and
                    # spoken via _handle_response_chunk, so we don't need to
                    # speak again here.
                    if image_url:
                        self.set_state(BotStates.DISPLAY_IMAGE, "Showing Image...")
                        print(f"[IMAGE] Starting image display for: {image_url}")
                        try:
                            # Note: migrated to loremflickr
                            print(f"[IMAGE] Downloading: {image_url}")
                            req = urllib.request.Request(image_url, headers={'User-Agent': 'Mozilla/5.0'})
                            with urllib.request.urlopen(req, timeout=8) as u:
                                raw_data = u.read()
                            print(f"[IMAGE] Downloaded: {len(raw_data)} bytes")
                            from io import BytesIO
                            from PIL import ImageOps, ImageDraw
                            
                            def apply_bmo_border(pil_img):
                                # Resize and crop image to fit inside the inner LCD screen
                                lcd_w, lcd_h = self.BG_WIDTH - 60, self.BG_HEIGHT - 60
                                # Cover/resize logic
                                img_ratio = pil_img.width / pil_img.height
                                target_ratio = lcd_w / lcd_h
                                if img_ratio > target_ratio:
                                    # Image is wider, scale to height and crop width
                                    new_h = lcd_h
                                    new_w = int(new_h * img_ratio)
                                else:
                                    # Image is taller, scale to width and crop height
                                    new_w = lcd_w
                                    new_h = int(new_w / img_ratio)
                                
                                pil_img = pil_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
                                # Crop center
                                left = (new_w - lcd_w) / 2
                                top = (new_h - lcd_h) / 2
                                right = (new_w + lcd_w) / 2
                                bottom = (new_h + lcd_h) / 2
                                pil_img = pil_img.crop((left, top, right, bottom))
                                
                                # Add inner thick dark LCD bezel
                                pil_img = ImageOps.expand(pil_img, border=10, fill="#1c201a")
                                # Add BMO Teal outer casing
                                pil_img = ImageOps.expand(pil_img, border=20, fill="#38b5a0")
                                return pil_img

                            img = Image.open(BytesIO(raw_data))
                            img = apply_bmo_border(img)
                            
                            # Schedule Tkinter update on main thread for thread safety
                            def show_image(pil_img=img):
                                try:
                                    self.current_display_image = ImageTk.PhotoImage(pil_img)
                                    self.background_label.config(image=self.current_display_image)
                                    print("[IMAGE] Displayed on screen")
                                except Exception as e:
                                    print(f"[IMAGE] Tkinter display error: {e}")
                            
                            self.master.after(0, show_image)
                        except Exception as e:
                            print(f"[IMAGE] Download/Display Error: {e}")

                except Exception as e:
                    print(f"ERROR in LLM/TTS pipeline: {e}")
                    traceback.print_exc()

                self.set_state(BotStates.IDLE, "Tap to speak")

                self._release_busy()
                # 1-second ALSA cooldown before re-opening the mic stream.
                # Use manual_wake_event.wait() instead of sleep() so a tap during
                # this window is not lost — it will be caught by wait_for_wakeword()
                # on the very next loop iteration.
                self.manual_wake_event.wait(timeout=1.0)

    def trigger_random_thought(self, event=None):
        """Manually trigger a random pondering thought (BMO's red button)."""
        if self.current_state in [BotStates.LISTENING, BotStates.THINKING, BotStates.SPEAKING]:
            return
        if not self._try_claim_busy():
            return  # another flow holds the busy lock

        def run_thought():
            from core.search import search_web, search_images
            from core.config import LLM_URL, FAST_LLM_MODEL
            import requests as http_requests

            try:
                topics = [
                    "interesting fun fact of the day", "weather forecast today in Brantford, Ontario",
                    "this day in history", "cool science discovery this week", "funny animal fact",
                    "random wholesome internet story", "video game history fact", "weird food fact",
                    "Adventure Time lore or trivia", "today's astronomy picture", "best joke of the day",
                    "funny dad jokes", "hilarious puns", "unusual world records"
                ]

                topic = random.choice(topics)
                for _ in range(3):
                    if topic in self.recent_thoughts:
                        topic = random.choice(topics)
                    else:
                        break

                print(f"[BUTTON] Manually triggering thought for: {topic}")
                self.set_state(BotStates.THINKING, "Thinking...")

                search_result = search_web(topic)
                if search_result and search_result not in ("SEARCH_EMPTY", "SEARCH_ERROR"):
                    phrase = self.generate_thought_internal(search_result)

                    if phrase:
                        self.recent_thoughts.append(topic)
                        # Check for image URL or subject (brace-balanced JSON)
                        image_url = None
                        action_data, span = extract_json_object(phrase)
                        if action_data is not None and action_data.get("action") == "display_image":
                            subject = action_data.get("subject") or action_data.get("image_url")
                            if subject:
                                if "://" in subject:
                                    image_url = subject
                                else:
                                    image_url = search_images(subject)
                            phrase = (phrase[:span[0]] + phrase[span[1]:]).strip()

                        self.speak(phrase, msg="Pondering...")
                        if image_url:
                            # Wait for BMO to start speaking before showing image
                            time.sleep(1.5)
                            self.display_remote_image(image_url, commentary_prompt=topic)
                        else:
                            self.set_state(BotStates.IDLE, "Tap to speak")
                    else:
                        self.set_state(BotStates.IDLE, "Tap to speak")
                else:
                    self.set_state(BotStates.IDLE, "Tap to speak")
            except Exception as e:
                print(f"[BUTTON] Thought error: {e}")
                self.set_state(BotStates.IDLE, "Tap to speak")
            finally:
                self._release_busy()

        threading.Thread(target=run_thought, daemon=True).start()

    def trigger_music(self, event=None):
        """Manually trigger BMO to play music and jam."""
        if self.current_state in [BotStates.LISTENING, BotStates.THINKING, BotStates.SPEAKING, BotStates.JAMMING]:
            return
        if not self._try_claim_busy():
            return

        def run_music():
            try:
                if not self._wait_until_idle({BotStates.SPEAKING, BotStates.THINKING}):
                    return
                intros = [
                    "Oh yeah! BMO is going to jam out!",
                    "Time for music! La la la!",
                    "BMO loves this song!",
                    "Let BMO play you a tune!",
                    "Music time! BMO is so excited!",
                ]
                self.speak(random.choice(intros), msg="Getting ready to jam...")
                print("[MUSIC] Starting music playback...")
                music_proc = self.play_sound("music")
                if music_proc:
                    self.set_state(BotStates.JAMMING, "Jamming!")
                    try:
                        music_proc.wait(timeout=600)
                    except subprocess.TimeoutExpired:
                        try: music_proc.terminate()
                        except Exception: pass
                    time.sleep(1) # Extra buffer
                    if self.current_state == BotStates.JAMMING:
                        self.set_state(BotStates.IDLE, "Tap to speak")
                else:
                    self.speak("BMO wants to play music, but there are no songs loaded!")
            finally:
                self._release_busy()

        threading.Thread(target=run_music, daemon=True).start()

    def trigger_generate_image(self, event=None):
        """Manually trigger an image generation."""
        if self.current_state in [BotStates.LISTENING, BotStates.THINKING, BotStates.SPEAKING]:
            return
        if not self._try_claim_busy():
            return

        def run_image_thought():
            from core.config import LLM_URL, FAST_LLM_MODEL
            from core.search import search_images
            import requests as http_requests

            try:
                self.set_state(BotStates.THINKING, "Imagining...")
                
                # Say something generic first
                intros = [
                    "BMO is feeling creative! Let me draw something for you.",
                    "I am going to make some art!",
                    "Time for BMO's art class! One moment...",
                    "Let me paint a beautiful picture for you."
                ]
                self.speak(random.choice(intros), msg="Imagining...")
                
                prompt = "You are BMO. You want to show a picture. Output ONLY a short, vivid 3-5 word descriptive search term for an image (e.g. 'cute baby penguin' or 'colorful deep space nebula'). Do NOT say anything else."
                payload = {
                    "model": FAST_LLM_MODEL,
                    "messages": [
                        {"role": "system", "content": "You are BMO. You only output short image search terms."},
                        {"role": "user", "content": prompt}
                    ],
                    "stream": False,
                    # gpt-oss thinks before it answers; with only 20 tokens it
                    # spent them all thinking and returned an empty search term.
                    "think": "low",
                    "options": {"temperature": 0.9, "num_predict": 200}
                }
                
                search_term = "cute robot"
                try:
                    resp = http_requests.post(LLM_URL, json=payload, timeout=30)
                    if resp.status_code == 200:
                        term = resp.json().get("message", {}).get("content", "").strip()
                        term = term.replace('"', '').replace('\n', ' ').strip()
                        if term:
                            search_term = term[:60]
                except Exception as e:
                    print(f"[IMAGE] LLM call failed: {e}")

                # Find a real image
                url = search_images(search_term)
                
                if not url:
                    lock_id = random.randint(1, 100000)
                    url = f"https://loremflickr.com/640/480/{search_term.replace(' ', ',')}?lock={lock_id}"
                
                # Wait for BMO to finish speaking the intro
                if not self._wait_until_idle({BotStates.SPEAKING, BotStates.THINKING}):
                    return
                self.display_remote_image(url, commentary_prompt=search_term)
            except Exception as e:
                print(f"[IMAGE] Generator failed: {e}")
                self.set_state(BotStates.IDLE, "Tap to speak")
            finally:
                self._release_busy()

        threading.Thread(target=run_image_thought, daemon=True).start()

    def display_remote_image(self, image_url, commentary_prompt=None):
        """Fetch and display an image from a URL with BMO styling."""
        def run_display():
            self.set_state(BotStates.DISPLAY_IMAGE, "Visualizing...")
            try:
                import urllib.request
                import urllib.parse
                
                # Safely encode the URL path and query
                parts = urllib.parse.urlparse(image_url)
                safe_path = urllib.parse.quote(urllib.parse.unquote(parts.path))
                safe_query = urllib.parse.quote(urllib.parse.unquote(parts.query), safe='=&')
                safe_url = urllib.parse.urlunparse((parts.scheme, parts.netloc, safe_path, parts.params, safe_query, parts.fragment))
                
                req = urllib.request.Request(safe_url, headers={'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req, timeout=15) as u:
                    raw_data = u.read()
                            
                if not raw_data:
                    raise Exception("Failed to download image data.")
                
                from io import BytesIO
                from PIL import ImageOps, Image
                
                img = Image.open(BytesIO(raw_data))
                
                # Apply BMO border
                lcd_w, lcd_h = self.BG_WIDTH - 60, self.BG_HEIGHT - 60
                img_ratio = img.width / img.height
                target_ratio = lcd_w / lcd_h
                if img_ratio > target_ratio:
                    new_h = lcd_h
                    new_w = int(new_h * img_ratio)
                else:
                    new_w = lcd_w
                    new_h = int(new_w / img_ratio)
                img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
                left = (new_w - lcd_w) / 2
                top = (new_h - lcd_h) / 2
                right = (new_w + lcd_w) / 2
                bottom = (new_h + lcd_h) / 2
                img = img.crop((left, top, right, bottom))
                img = ImageOps.expand(img, border=10, fill="#1c201a")
                img = ImageOps.expand(img, border=20, fill="#38b5a0")
                
                def show_img(p_img=img):
                    try:
                        self.current_display_image = ImageTk.PhotoImage(p_img)
                        self.background_label.config(image=self.current_display_image)
                    except Exception: pass
                
                self.master.after(0, show_img)
                
                if commentary_prompt:
                    from core.config import LLM_URL, FAST_LLM_MODEL
                    import requests as http_requests
                    
                    thought_prompt = f"You just drew a picture of: {commentary_prompt}. React to your artwork in one short sentence as BMO. Be proud of it!"
                    payload = {
                        "model": FAST_LLM_MODEL,
                        "messages": [
                            {"role": "system", "content": "You are BMO, a cute little robot. Keep it under 20 words."},
                            {"role": "user", "content": thought_prompt}
                        ],
                        "stream": False,
                        "options": {"temperature": 0.8, "num_predict": 40}
                    }
                    try:
                        resp = http_requests.post(LLM_URL, json=payload, timeout=20)
                        if resp.status_code == 200:
                            commentary = resp.json().get("message", {}).get("content", "").strip()
                            self.speak(commentary, msg="Admiring art...")
                    except Exception as e:
                        pass
                
                # 12 s display window — broken by app shutdown OR user tap
                # (handle_click on DISPLAY_IMAGE state already returns to IDLE).
                end_at = time.time() + 12
                while time.time() < end_at:
                    if self.stop_event.is_set() or self.current_state != BotStates.DISPLAY_IMAGE:
                        break
                    time.sleep(0.2)
                if self.current_state == BotStates.DISPLAY_IMAGE:
                    self.set_state(BotStates.IDLE, "Tap to speak")
            except Exception as e:
                print(f"[IMAGE] Failed to display: {e}")
                self.set_state(BotStates.IDLE, "Tap to speak")
            finally:
                self._release_busy()

        threading.Thread(target=run_display, daemon=True).start()

    def generate_thought_internal(self, search_result):
        """Shared logic for generating a BMO thought from search results."""
        from core.config import LLM_URL, FAST_LLM_MODEL
        import requests as http_requests

        if not self.llm_lock.acquire(blocking=False):
            return None
        try:
            # Wrap the actual reply in [BMO]...[/BMO]. The stripper isolates
            # whatever's between the markers, so any rule-echo or numbered
            # preamble outside the tags is automatically discarded.
            thought_prompt = (
                "Read this real-world info, then share a short charming musing "
                "as BMO (under 50 words, finish the thought).\n"
                "Wrap your final reply between [BMO] and [/BMO] markers — only "
                "what's between the markers will be spoken.\n"
                "If the topic is visual, include ONE JSON action AFTER [/BMO]:\n"
                '  {"action": "display_image", "subject": "<short visual phrase>"}\n\n'
                f"Info: {search_result[:1500]}"
            )
            payload = {
                "model": FAST_LLM_MODEL,
                "messages": [
                    {"role": "system", "content":
                     "You are BMO, a cute robot musing to yourself. Always wrap your "
                     "spoken reply in [BMO]...[/BMO] tags. Be concise and specific."},
                    {"role": "user", "content": thought_prompt},
                ],
                "stream": False,
                "options": {"temperature": 0.8, "num_predict": 256}  # was 512 — shorter cap matches new word limit
            }
            resp = http_requests.post(LLM_URL, json=payload, timeout=60)
            if resp.status_code == 200:
                content = resp.json().get("message", {}).get("content", "").strip()
                return strip_prompt_leakage(content)
        except Exception as e:
            print(f"[LLM] Thought generation error: {e}")
        finally:
            self.llm_lock.release()
        return None

    def screensaver_audio_loop(self):
        import datetime
        import requests as http_requests
        from core.search import search_web, search_images
        from core.config import LLM_URL, FAST_LLM_MODEL
        
        # Topics BMO might wonder about — used as web search seeds
        search_topics = [
            "interesting fun fact of the day",
            "weather forecast today in Brantford, Ontario",
            "this day in history",
            "cool science discovery this week",
            "funny animal fact",
            "random wholesome internet story",
            "video game history fact",
            "weird food fact",
            "Adventure Time lore or trivia",
            "today's astronomy picture",
            "best joke of the day",
            "random Wikipedia article summary",
            "latest space news from NASA",
            "strange laws in Canada",
            "mythology fun fact",
            "how a computer works for kids",
            "cool deep sea creatures",
            "interesting insect facts",
            "history of robots",
            "why do cats purr",
            "fastest land animals",
            "tallest buildings in the world",
            "invention of the telephone",
            "what is a black hole",
            "funny dad jokes",
            "hilarious puns",
            "knock knock jokes",
            "short funny stories",
            "unusual world records",
            "history of board games",
            "how honey is made",
            "origins of common idioms",
            "mysteries of the pyramids",
            "first mission to the moon",
            "evolution of video game consoles",
            "how to make a paper airplane",
            "why the sky is blue",
            "fun facts about penguins",
            "discovery of dinosaurs",
            "life on Mars possibilities",
            "history of ice cream",
            "how the internet works for kids",
            "cool chemistry experiments",
            "amazing origami facts",
            "the world's oldest trees",
        ]
        
        # Fallback phrases if search/LLM fails
        fallback_phrases = [
            "I wonder what Finn and Jake are doing right now.",
            "Does anyone want to play a video game? No? ...Okay.",
            "La la la la la... BMO is the best!",
            "Sometimes BMO just likes to hum a little tune.",
            "Football... is a tough little guy.",
        ]
        
        def is_llm_reachable():
            """Quick health check — ping the Ollama base URL before making a full LLM call."""
            try:
                base_url = LLM_URL.replace("/api/chat", "")
                r = http_requests.get(base_url, timeout=5)
                return r.status_code == 200
            except Exception:
                return False
        
        while not self.stop_event.is_set():
            # Honour stop_event so app shutdown doesn't have to wait up to 30 s.
            if self.stop_event.wait(timeout=30):
                break
            
            # Watchdog: if busy for >2 min with no new interaction, clear it.
            # Uses last_user_interaction (not last_state_change) so a long
            # DISPLAY_IMAGE view doesn't get force-cleared.
            if self.is_busy and (time.time() - self.last_user_interaction > 120):
                print("[WATCHDOG] BMO was busy for > 120s. Force-clearing is_busy.")
                self._release_busy()
                self.set_state(BotStates.IDLE, "Tap to speak")

            if self.current_state != BotStates.SCREENSAVER or self.is_busy:
                continue
                
            now = datetime.datetime.now()
            hour = now.hour
            
            # Quiet Hours: 10 PM to 8 AM
            if hour >= 22 or hour < 8:
                continue
            
            # Skip if user was recently interacting
            if time.time() - self.last_state_change < 60:
                continue
                
            # Random visual-only boredom animations (~10% chance every 30s)
            if random.random() < 0.10:
                expr = random.choice([BotStates.HEART, BotStates.SLEEPY, BotStates.STARRY_EYED, BotStates.DIZZY])
                self.set_state(expr, "Zzz..." if expr == BotStates.SLEEPY else "...")
                # Hold the expression for 4 seconds, then revert to Screensaver
                def revert():
                    if self.current_state == expr:
                        self.set_state(BotStates.SCREENSAVER, "Screensaver...")
                self.master.after(4000, revert)
                
            # Random Persona Gags (~5% chance every 30s)
            elif random.random() < 0.05:
                persona = random.choice([BotStates.FOOTBALL, BotStates.DETECTIVE, BotStates.SIR_MANO, BotStates.LOW_BATTERY, BotStates.BEE])
                self.set_state(persona, "...")
                
                # Play the matching sound effect
                sound_file = os.path.join("sounds", "personas", f"{persona}.wav")
                if not self.is_muted and os.path.exists(sound_file):
                    try:
                        subprocess.Popen(['aplay', '-D', ALSA_DEVICE, '-q', '--buffer-time=500000', sound_file])
                    except Exception as e:
                        pass
                
                # Hold the persona animation for 8 seconds
                def revert_persona():
                    if self.current_state == persona:
                        self.set_state(BotStates.SCREENSAVER, "Screensaver...")
                self.master.after(8000, revert_persona)
            
            # Random Pondering (~4% chance every 30s)
            elif random.random() < 0.04:
                if is_llm_reachable():
                    try:
                        # 1. Ask the LLM for a random topic
                        topic = None
                        try:
                            topic_messages = [
                                {"role": "system", "content": "You are BMO's brain. Suggest one very specific, random, and interesting topic for BMO to learn about today. Examples: 'history of the first toaster', 'why do wombats have square poop', 'the mystery of the Voynich manuscript'. Keep it under 10 words. Provide ONLY the topic, no quotes or preamble."},
                                {"role": "user", "content": "Give me a random topic."}
                            ]
                            topic_payload = {
                                "model": FAST_LLM_MODEL,
                                "messages": topic_messages,
                                "stream": False,
                                "options": {"temperature": 1.0, "num_predict": 20}
                            }
                            topic_resp = http_requests.post(LLM_URL, json=topic_payload, timeout=10)
                            if topic_resp.status_code == 200:
                                topic = topic_resp.json().get("message", {}).get("content", "").strip().strip('"').strip("'")
                                topic = re.sub(r'^Topic:|^BMO topic:|^I want to learn about: ', '', topic, flags=re.IGNORECASE)
                        except Exception as e:
                            print(f"[SCREENSAVER] LLM topic generation failed: {e}")

                        if not topic or len(topic) < 3:
                            topic = random.choice(search_topics)
                            for _ in range(3):
                                if topic in self.recent_thoughts:
                                    topic = random.choice(search_topics)
                                else:
                                    break
                                
                        print(f"[SCREENSAVER] Searching for: {topic}")
                        search_result = search_web(topic)
                        
                        phrase = None
                        if search_result and search_result not in ("SEARCH_EMPTY", "SEARCH_ERROR"):
                            phrase = self.generate_thought_internal(search_result)
                            
                            if phrase:
                                self.recent_thoughts.append(topic)
                                # Check for image URL or subject (brace-balanced JSON)
                                image_url = None
                                action_data, span = extract_json_object(phrase)
                                if action_data is not None and action_data.get("action") == "display_image":
                                    subject = action_data.get("subject") or action_data.get("image_url")
                                    if subject:
                                        if "://" in subject:
                                            image_url = subject
                                        else:
                                            image_url = search_images(subject)
                                    phrase = (phrase[:span[0]] + phrase[span[1]:]).strip()
                                
                                # Speak the thought (atomic claim — no TOCTOU)
                                if phrase and self.current_state == BotStates.SCREENSAVER and self._try_claim_busy():
                                    self.speak(phrase, msg="Pondering...")
                                    self.last_screensaver_audio_time = time.time()

                                    # Handle image display
                                    if image_url:
                                        # Wait for BMO to start speaking
                                        time.sleep(1.5)
                                        self.display_remote_image(image_url, commentary_prompt=topic)
                                        # display_remote_image releases busy in its finally
                                    else:
                                        self._release_busy()
                    except Exception as e:
                        print(f"[SCREENSAVER] Thought failed: {e}")
                        self._release_busy()
                        self.set_state(BotStates.SCREENSAVER, "Sleeping...")
                
                # Revert to screensaver state if needed
                if self.current_state != BotStates.SCREENSAVER and not self.is_busy and self.current_state != BotStates.DISPLAY_IMAGE:
                    self.set_state(BotStates.SCREENSAVER, "Sleeping...")

if __name__ == "__main__":
    root = tk.Tk()
    app = BotGUI(root)
    # Window-manager close (X button, system kill) routes through the same
    # cleanup path as the Escape key — flushes memory.json, kills aplay, etc.
    root.protocol("WM_DELETE_WINDOW", app.exit_fullscreen)
    root.mainloop()

