"""taco-voice: the always-on voice loop.

wake word -> chime -> record -> STT -> fast path or Hermes (streamed) -> TTS -> speaker

With an echo-cancelling speakerphone ([audio] barge_in = true), the wake
word is also watched while Taco speaks, so "Hey Taco" interrupts an answer.
Without one, the loop is half-duplex: the mic is ignored while Taco speaks.

Mic satellites in other rooms ([[audio.satellites]]) are listened to at the
same time, each with its own wake word model and tuning ([wake.rooms]);
whichever mic hears the wake word handles that turn. Replies always play on
the local speaker. Wakes and near misses are saved as clips (clips.py).
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Any

import httpx
import numpy as np

from taco.config import TACO_HOME, load_config, read_env_value
from taco.voices import DEFAULT_VOICE, PREVIEW_TEXT

from .alarm import AlarmPlayer
from .clips import ClipRecorder
from .tv import TvPauser
from .audio import (STUCK_S, Microphone, NetworkMicrophone, SatelliteChannel, SatelliteMix, SatelliteSpeaker,
                    Speaker, tone)
from .core_link import CoreLink
from .hermes import HermesClient, asks_question
from .listen import record_request
from .music import SatelliteMusic
from .stt import Transcriber, build_vocabulary
from .tts import EngineCache
from .wake import WakeWord, verifier_path

log = logging.getLogger("taco.voice")

WAKE_CHIME = tone([660, 880], duration=0.15, volume=0.4)
ANNOUNCE_CHIME = tone([523, 659, 784], duration=0.16, volume=0.4)
ERROR_REPLY = "Sorry, I'm having trouble reaching my brain right now."
WAKE_THRESHOLDS = {"low": 0.7, "medium": 0.5, "high": 0.35}


def _verified_info(verified: float | None) -> dict:
    return {} if verified is None else {"verifier": round(verified, 3)}


class Events:
    """Fire-and-forget state updates to taco-core for the screen.
    taco-core may not be running, so failures are ignored."""

    def __init__(self, core_url: str):
        self._url = f"{core_url.rstrip('/')}/api/voice/event"
        self._q: queue.Queue[dict] = queue.Queue(maxsize=100)
        threading.Thread(target=self._run, daemon=True, name="events").start()

    def send(self, kind: str, **data) -> None:
        try:
            self._q.put_nowait({"type": kind, **data})
        except queue.Full:
            pass

    def _run(self) -> None:
        with httpx.Client(timeout=1.0) as http:
            while True:
                event = self._q.get()
                try:
                    http.post(self._url, json=event)
                except httpx.HTTPError:
                    pass


class BargeIn:
    """While Taco speaks, watch the mic for the wake word and cut the reply
    short when it's heard. A no-op without echo cancellation, and for turns
    started from a satellite, whose mic has none."""

    def __init__(self, loop: VoiceLoop):
        self.loop = loop
        self.heard = False
        self._done = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> BargeIn:
        if self.loop.cfg["audio"]["barge_in"] and self.loop.active is self.loop.listeners[0]:
            self.mic, self.wake = self.loop.active
            self.mic.flush()
            # The model's rolling window still holds the "Hey Taco" that started
            # this turn; without a reset it re-fires instantly.
            self.wake.reset()
            self._thread = threading.Thread(target=self._watch, daemon=True, name="barge-in")
            self._thread.start()
        return self

    def _watch(self) -> None:
        while not self._done.is_set():
            try:
                frame = self.mic.read(timeout=0.1)
            except queue.Empty:
                continue
            if (score := self.wake.detect(frame)) is not None:
                log.info("barge-in (%.2f)", score)
                self.heard = True
                self.loop.cancel.set()
                self.loop.speaker.stop()
                self.loop.hermes.abort()
                return

    def __exit__(self, *exc) -> None:
        self._done.set()
        if self._thread:
            self._thread.join()
        if self.heard:
            self.wake.reset()


def satellite_firmware(name: str) -> str:
    """Where deploy/satellite-ota.sh puts a satellite's firmware image."""
    return str(TACO_HOME / "satellite" / f"{name.replace(' ', '_')}.bin")


def satellite_afe_file(name: str) -> str:
    """Where deploy/satellite-afe.sh says whether a satellite's speech front end is on."""
    return str(TACO_HOME / "satellite" / f"{name.replace(' ', '_')}.afe")


def _is_satellite(mic) -> bool:
    return isinstance(mic, (NetworkMicrophone, SatelliteChannel))


def _clip_tags(mic) -> dict:
    """Whether a satellite clip came through its speech front end."""
    sat = mic.parent if isinstance(mic, SatelliteChannel) else mic
    return {"afe": sat.afe} if isinstance(sat, NetworkMicrophone) and sat.afe else {}


def _afe_on(mic) -> bool:
    sat = mic.parent if isinstance(mic, SatelliteChannel) else mic
    return getattr(sat, "afe", None) == "on"


def _room(mic) -> str:
    """The room a mic is in: a satellite's second channel shares its room's tuning."""
    return mic.parent.name if isinstance(mic, SatelliteChannel) else mic.name


class VoiceLoop:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        audio = cfg["audio"]
        self.ready = threading.Event()   # any mic has a new frame
        mics = [Microphone(audio["sample_rate"], audio["input_device"], audio["input_name"], self.ready)]
        mics += [
            NetworkMicrophone(s["name"], s["port"], s["token"], s.get("allow"), ready=self.ready,
                              firmware=s.get("firmware", satellite_firmware(s["name"])),
                              on_connect=self._sync_satellite,
                              afe_file=s.get("afe_file", satellite_afe_file(s["name"])))
            for s in audio["satellites"]
        ]
        # A satellite running its speech front end streams two separated
        # channels; each gets a wake model, and stays quiet otherwise.
        mics += [mic.second for mic in mics if isinstance(mic, NetworkMicrophone)]
        # openWakeWord keeps a rolling window per stream, so one model per mic.
        self.listeners = [(mic, self._wake_for(_room(mic), mic.name)) for mic in mics]
        w = cfg["wake"]
        self.clips = ClipRecorder(w["clips_dir"], w["max_clips"]) if w["save_clips"] else None
        self._wake_clip: dict | None = None   # the current wake, until its request is heard
        self.active = self.listeners[0]   # the (mic, wake) handling the current turn
        self._deferred: dict | None = None   # a satellite wake waiting on the local mic
        self.speaker = Speaker(audio["output_device"])
        # Each satellite's own speaker, for replies to turns taken there.
        self._sat_speakers = {}
        for sat, s in zip((m for m in mics if isinstance(m, NetworkMicrophone)), audio["satellites"]):
            sat.volume = s.get("volume", 70)
            self._sat_speakers[sat] = SatelliteSpeaker(sat)
        self.reply = self.speaker   # where the current turn's replies play
        self.stt = Transcriber(cfg["stt"]["model"], cfg["stt"]["compute_type"],
                               build_vocabulary(None, cfg["stt"]["vocabulary"]))
        self.engines = EngineCache()
        self._tts_lock = threading.Lock()
        self.voice_id = f"{cfg['tts']['engine']}:{cfg['tts']['voice']}"
        self.tts = self.engines.get(self.voice_id)
        self.ack_audio = None
        h = cfg["hermes"]
        self.hermes = HermesClient(
            h["url"], read_env_value(h["env_file"], "API_SERVER_KEY"), h["model"],
            h["timeout_s"], h["history_ttl_s"],
        )
        self.events = Events(cfg["core"]["url"])
        self.cancel = threading.Event()   # stop button or barge-in
        self.muted = False                 # "stop listening" privacy mode
        self.state = "idle"                # what the screen and satellites show
        self.announcer = Speaker(audio["output_device"])   # alerts, scheduled messages
        self._alarm_speaker = Speaker(audio["output_device"])
        self.alarm = AlarmPlayer(self._room_speaker, self.synthesize)
        self.music = SatelliteMusic(self._satellites)   # music in satellite rooms (taco-core picks)
        self.core = CoreLink(cfg["core"]["url"], self._on_core_message)
        tv = cfg["tv"]
        self.tv = (TvPauser(tv["apple_tv"], tv["rooms"], tv["marker"], tv["resume_within_s"], tv["pause_ad_after_s"])
                   if tv["apple_tv"] else None)

    def _wake_for(self, room: str, mic_name: str | None = None) -> WakeWord:
        w = self.cfg["wake"]
        tune = w["rooms"].get(room, {})
        # The verifier scores candidates from the near-miss floor up, so it needs one.
        verifier = verifier_path(w["model"], w["verifier"])
        floor = tune.get("near_miss", w["near_miss"]) if w["save_clips"] or verifier else None
        wake = WakeWord(w["model"], w["threshold"], tune.get("offset", 0.0), tune.get("patience", w["patience"]),
                        floor, verifier, w["verifier_threshold"], w["verifier_enforce"])
        log.info("wake word %s for %s: threshold %.2f, patience %d, candidates from %s",
                 wake.name, mic_name or room, wake.threshold, wake.patience, floor)
        return wake

    # -- voice and settings ------------------------------------------------------

    def synthesize(self, text: str):
        # The alarm thread and the conversation share the current engine.
        with self._tts_lock:
            return self.tts.synthesize(text)

    def _render_ack(self) -> None:
        ack = self.cfg["listen"]["ack_phrase"]
        self.ack_audio = self.synthesize(ack) if ack else None

    def set_voice(self, voice_id: str) -> None:
        if voice_id == self.voice_id:
            return
        try:
            engine = self.engines.get(voice_id)   # loads outside the lock; may take a moment
        except Exception:
            log.exception("could not load voice %s", voice_id)
            return
        with self._tts_lock:
            self.tts, self.voice_id = engine, voice_id
        self._render_ack()
        log.info("voice is now %s", voice_id)

    def _apply_settings(self, settings: dict[str, Any]) -> None:
        muted = bool(settings.get("mic_muted"))
        if muted != self.muted:
            self.muted = muted
            log.info("microphone %s", "muted" if muted else "listening")
            for sat in self._satellites():
                sat.send_line(f"MUTE {'on' if muted else 'off'}")
        threshold = WAKE_THRESHOLDS.get(settings.get("wake_sensitivity", "medium"))
        if threshold and threshold != self.listeners[0][1].sensitivity:
            for _, wake in self.listeners:
                wake.sensitivity = threshold
            log.info("wake threshold %s", ", ".join(
                f"{mic.name} {wake.threshold:.2f}" for mic, wake in self.listeners))
        self.stt.set_vocabulary(build_vocabulary(settings.get("location"), self.cfg["stt"]["vocabulary"]))
        voice = settings.get("voice") or DEFAULT_VOICE
        if voice != self.voice_id:
            threading.Thread(target=self.set_voice, args=(voice,), daemon=True, name="voice-load").start()

    def _preview(self, voice_id: str) -> None:
        try:
            engine = self.engines.get(voice_id)
            self.speaker.play(*engine.synthesize(PREVIEW_TEXT))
        except Exception:
            log.exception("preview of %s failed", voice_id)

    def _announce(self, text: str) -> None:
        try:
            self.announcer.play(ANNOUNCE_CHIME, 22050)
            self.announcer.play(*self.synthesize(text))
            log.info("announced: %r", text)
        except Exception:
            log.exception("announcement failed")

    def _on_core_message(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        if kind == "announce" and msg.get("text"):
            threading.Thread(target=self._announce, args=(msg["text"],), daemon=True).start()
        if kind == "notification_chime":
            self.announcer.play(ANNOUNCE_CHIME, 22050)
        if kind in ("timers", "snapshot"):
            self.alarm.update(msg.get("timers") or [])
        if kind == "music_route" or (kind == "snapshot" and msg.get("music_route")):
            self._music_route(msg if kind == "music_route" else msg["music_route"])
        if kind in ("settings", "snapshot") and msg.get("settings"):
            self._apply_settings(msg["settings"])
        if kind == "voice_command":
            if msg.get("command") == "stop":
                log.info("stop requested")
                self.cancel.set()
                self.speaker.stop()
                if self.reply is not self.speaker:
                    self.reply.stop()
                self.hermes.abort()
            elif msg.get("command") == "preview" and msg.get("voice"):
                threading.Thread(target=self._preview, args=(msg["voice"],), daemon=True).start()

    # -- main loop -----------------------------------------------------------------

    def run(self) -> None:
        for mic, _ in self.listeners:
            try:
                mic.start()
            except OSError:
                log.exception("mic %r failed to start", mic.name)
        threading.Thread(target=self._watch_mics, daemon=True, name="mic-watch").start()
        if self.tv:
            self.tv.start()
        self._render_ack()   # also warms up the TTS graph
        log.info("listening for wake word on %s (barge-in %s)",
                 ", ".join(mic.name for mic, _ in self.listeners),
                 "on" if self.cfg["audio"]["barge_in"] else "off")
        self._set_state("idle")
        while True:
            self.ready.wait()
            self.ready.clear()   # before draining, so a frame arriving mid-drain re-sets it
            if (heard := self._detect_wake()) is None:
                continue
            score, (mic, wake), self.active = heard
            verified = wake.last_verified
            local = mic is self.listeners[0][0]
            margin = None if local else round(self._local_margin(wake), 1)
            log.info("wake word (%.2f, %s)%s%s%s", score, mic.name,
                     f", {wake.verdict(verified)}" if verified is not None else "",
                     "" if local else f", local mic {margin:+.0f} dB",
                     "" if self.active[0] is mic else f", listening on {self.active[0].name}")
            if self.clips:
                audio, scores = wake.recent()
                # Satellite wakes keep the local mic's margin, for tuning
                # local_priority_db and local_listen_db from clips alone.
                self._wake_clip = {"room": mic.name, "audio": audio, "info": {
                    "score": round(score, 3), "threshold": round(wake.threshold, 3),
                    "patience": wake.patience, "preroll_s": round(len(audio) / 16000, 2),
                    "scores": scores, **_verified_info(verified), **_clip_tags(mic),
                    **({} if local else {"local_margin_db": margin}),
                    **({} if self.active[0] is mic else {"request_mic": self.active[0].name}),
                }}
            self._reset_wake()
            if self.alarm.active:
                # Like a smart speaker: saying the name silences the alarm.
                self.alarm.silence()
                self.core.stop_ringing()
            if self.tv:
                self.tv.turn_started(_room(self.active[0]))   # where the request is heard
            try:
                self.converse()
            finally:
                if self.tv:
                    self.tv.turn_ended()
            self._wake_clip = None
            self._reset_wake()
            self.flush_mics()
            self._set_state("idle")

    # -- satellites ------------------------------------------------------------------

    def _satellites(self) -> list[NetworkMicrophone]:
        return [mic for mic, _ in self.listeners if isinstance(mic, NetworkMicrophone)]

    def _state_line(self, sat) -> str:
        """`STATE <state> here|elsewhere`: whether this satellite has the turn."""
        if self.state == "idle":
            return "STATE idle"
        here = self.active[0] is sat or self.active[0] is sat.second
        return f"STATE {self.state} {'here' if here else 'elsewhere'}"

    def _music_route(self, route: dict[str, Any]) -> None:
        """taco-core's choice: which satellites play music, and their volumes."""
        for sat in self._satellites():
            volume = (route.get("volumes") or {}).get(sat.name)
            if volume is not None and volume != getattr(sat, "volume", None):
                sat.volume = int(volume)
                sat.send_line(f"VOLUME {sat.volume}")
        self.music.set_rooms(route.get("rooms") or [])

    def _set_state(self, state: str) -> None:
        self.state = state
        # The room lets taco-core duck music only where the turn is.
        self.events.send("state", state=state, **({} if state == "idle" else {"room": _room(self.active[0])}))
        for sat in self._satellites():
            sat.send_line(self._state_line(sat))

    def _sync_satellite(self, sat) -> None:
        """A satellite (re)connected: tell it where things stand."""
        self.music.reconnected(sat.name)
        sat.send_line(f"MUTE {'on' if self.muted else 'off'}")
        sat.send_line(self._state_line(sat))
        if getattr(sat, "volume", None) is not None:
            sat.send_line(f"VOLUME {sat.volume}")

    def _local_margin(self, wake: WakeWord) -> float:
        """How much louder (dB) the local mic heard the last few seconds than
        a satellite's wake model did."""
        return self.listeners[0][1].level_db() - wake.level_db()

    def _defer_to_local(self, mic, wake: WakeWord, score: float, now: float) -> bool:
        """A satellite also hears speech in the kitchen, and shouldn't take
        the turn: hold its wake when the local mic heard that moment much
        louder ([wake] local_priority_db), to see if the local mic wakes too."""
        w = self.cfg["wake"]
        afe = _afe_on(mic)
        limit = w["afe_local_priority_db" if afe else "local_priority_db"]
        if mic is self.listeners[0][0] or not limit:
            return False
        if self.listeners[0][0].stuck:
            # A stuck local mic reads loud all the time, so every satellite
            # wake would wait for it, then record the request from its noise.
            return False
        margin = self._local_margin(wake)
        # With the front end on, a wake the satellite heard only faintly came
        # from the kitchen, however high the margin reads (the kitchen mic's
        # own level swings with music and its auto gain). The kitchen must
        # still have heard it louder (local_priority_db): quiet speech in a
        # room far from the kitchen, like the bedroom, is faint everywhere,
        # and handing it to the kitchen mic loses the request.
        # A room out of earshot of the kitchen ([wake.rooms] hears_kitchen =
        # false, e.g. the bedroom upstairs) never gets kitchen speech: there a
        # faint wake is a far-off voice, and a loud kitchen is the TV
        # downstairs (2026-11-25: TV at +14 dB took a bedroom request).
        level = wake.level_db()
        hears_kitchen = w.get("rooms", {}).get(_room(mic), {}).get("hears_kitchen", True)
        faint = (afe and hears_kitchen and level < w["afe_faint_db"]
                 and margin >= w["local_priority_db"])
        if margin < limit and not faint:
            return False
        if self._deferred:
            # The satellite's other channel heard the same words and is
            # already waiting: keep whichever scored higher.
            if score <= self._deferred["score"]:
                wake.reset()
                return True
            self._deferred["listener"][1].reset()
        log.info("wake word (%.2f, %s) waits: %s heard it %.0f dB louder%s",
                 score, mic.name, self.listeners[0][0].name, margin,
                 f", and it was faint here ({level:.0f} dBFS)" if faint else "")
        self._deferred = {"score": score, "listener": (mic, wake), "margin": margin, "faint": faint,
                          "until": now + w["local_defer_s"],
                          "listen_db": w["afe_local_listen_db" if afe else "local_listen_db"]}
        return True

    def _drop_deferred(self) -> None:
        """The local mic woke too: it takes the turn, and the satellite's wake
        is kept as a near miss."""
        d, self._deferred = self._deferred, None
        mic, wake = d["listener"]
        log.info("wake word (%.2f, %s) ignored: %s heard it %.0f dB louder",
                 d["score"], mic.name, self.listeners[0][0].name, d["margin"])
        if self.clips:
            audio, scores = wake.recent()
            self.clips.save("near_miss", mic.name, audio, {
                "peak": round(d["score"], 3), "threshold": round(wake.threshold, 3),
                "patience": wake.patience, "scores": scores,
                "ignored": f"local mic {d['margin']:.0f} dB louder",
                **_verified_info(wake.last_verified), **_clip_tags(mic),
            })
        wake.reset()

    def _release_deferred(self):
        """The local mic didn't wake in time, so the satellite wakes after all.
        Returns (score, detector, listener); the request comes from the local
        mic when it heard the speaker far louder ([wake] local_listen_db)."""
        d, self._deferred = self._deferred, None
        listener = d["listener"]
        if d["margin"] >= d["listen_db"] or d.get("faint"):
            listener = self.listeners[0]
        return d["score"], d["listener"], listener

    def _detect_wake(self, now: float | None = None):
        """Feed every mic's buffered frames to its wake model. Returns
        (score, (mic, wake) that heard it, (mic, wake) to take the request
        from) for the strongest detection, or None."""
        now = time.monotonic() if now is None else now
        held = self._deferred["listener"] if self._deferred else None
        best = None
        for mic, wake in self.listeners:
            if held and held[0] is mic:
                continue   # its audio stays buffered for the request
            while (frame := mic.read_nowait()) is not None:
                if self.muted:
                    continue   # frames are still drained so unmuting starts fresh
                score = wake.detect(frame)
                if miss := wake.pop_near_miss():
                    local = mic is self.listeners[0][0]
                    # Satellites log the local mic's margin too, for tuning local_priority_db.
                    margin = None if local else round(self._local_margin(wake), 1)
                    if miss.verified is not None:
                        # With the verifier enforcing, a run over the threshold can still be turned down.
                        kind = "wake word rejected" if wake.enforce and miss.peak >= wake.threshold else "near miss"
                        log.info("%s (%.2f, %s), %s%s", kind, miss.peak, mic.name, wake.verdict(miss.verified),
                                 "" if local else f", local mic {margin:+.0f} dB")
                    if self.clips:
                        self.clips.save("near_miss", mic.name, miss.audio, {
                            "peak": round(miss.peak, 3), "threshold": round(wake.threshold, 3),
                            "frames_above": miss.frames, "patience": wake.patience,
                            "scores": miss.scores, **_verified_info(miss.verified), **_clip_tags(mic),
                            **({} if local else {"local_margin_db": margin}),
                        })
                if score is not None and self._defer_to_local(mic, wake, score, now):
                    break
                if score is not None:
                    if best is None or score > best[0]:
                        best = (score, (mic, wake), (mic, wake))
                    break   # leave the rest of this mic's audio for the request
        if self._deferred:
            if self.muted:
                self._deferred["listener"][1].reset()
                self._deferred = None
            elif best is not None and best[1][0] is self.listeners[0][0]:
                self._drop_deferred()
            elif best is None and now >= self._deferred["until"]:
                best = self._release_deferred()
        return best

    def _watch_mics(self) -> None:
        while True:
            time.sleep(1.0)
            for mic, _ in self.listeners:
                mic.check_stall()
                if (stuck := mic.check_stuck()) is not None:
                    self.events.send("mic_health", mic=mic.name, stuck=stuck,
                                     local=mic is self.listeners[0][0])
                if _is_satellite(mic) and mic.check_loud_output():
                    self._loud_output_clip(mic)
            for sat in self._satellites():
                sat.check_firmware()
                sat.check_afe()

    def _loud_output_clip(self, mic) -> None:
        """A satellite channel streamed a minute of loud audio. Unless the
        board's own mics are loud too (then it's stuck, or the room really is
        that loud), that's its speech front end misbehaving: keep the last
        10 s, to hear what it sends."""
        board = mic.parent if isinstance(mic, SatelliteChannel) else mic
        log.info("mic %r: streamed loud audio for %.0f s; the board's mics read %s dBFS",
                 mic.name, STUCK_S,
                 "?" if board.raw_mic_db is None else f"{board.raw_mic_db:.0f}")
        if self.clips and mic.recent:
            self.clips.save("loud_output", mic.name, np.concatenate(list(mic.recent)),
                            {"mic": mic.name, "raw_mic_db": board.raw_mic_db})

    def _clip_request(self, audio: np.ndarray | None, text: str | None) -> None:
        """Save the current wake's clip with the request that followed it
        (first turn only; None = nobody spoke)."""
        clip, self._wake_clip = self._wake_clip, None
        if clip is None or not self.clips:
            return
        if audio is not None:
            clip["audio"] = np.concatenate([clip["audio"], audio])
        clip["info"]["heard"] = text
        self.clips.save("wake", clip["room"], clip["audio"], clip["info"])

    def _reset_wake(self) -> None:
        self._deferred = None
        for _, wake in self.listeners:
            wake.reset()

    def flush_mics(self) -> None:
        """Drop buffered audio on every mic, e.g. Taco's own voice, which
        satellites in other rooms hear too."""
        for mic, _ in self.listeners:
            mic.flush()

    def _request_source(self):
        """Where to record the request: the turn's mic, or for a satellite
        streaming two separated channels, both of them added together."""
        mic = self.active[0]
        sat = mic.parent if isinstance(mic, SatelliteChannel) else mic
        if isinstance(sat, NetworkMicrophone) and sat.channels == 2:
            return SatelliteMix(sat)
        return mic

    def _room_speaker(self, room: str | None):
        """Where an alarm set in `room` rings: that room's satellite speaker
        if it's connected and has one, else the kitchen."""
        for sat, speaker in self._sat_speakers.items():
            if sat.name == room and sat.connected and sat.speaker:
                return speaker
        if room and room != self.listeners[0][0].name:
            log.debug("alarm for %r rings in the kitchen (no speaker there now)", room)
        return self._alarm_speaker

    def _reply_speaker(self):
        """Where this turn's replies play: the satellite's own speaker for a
        turn taken there (if the board has one), else the kitchen speaker."""
        mic = self.active[0]
        sat = mic.parent if isinstance(mic, SatelliteChannel) else mic
        if (self.cfg["audio"]["satellite_replies"] and isinstance(sat, NetworkMicrophone)
                and sat.speaker and sat in self._sat_speakers):
            return self._sat_speakers[sat]
        return self.speaker

    def _flush_after_reply(self) -> None:
        """Drop Taco's own voice from the mics. A satellite that played the
        reply sends it back about satellite_lag_s late, so wait for that."""
        if self.reply is not self.speaker:
            time.sleep(self.cfg["listen"]["satellite_lag_s"])
        self.flush_mics()

    def converse(self) -> None:
        """One wake: a request, plus follow-ups while Taco keeps asking questions
        or keeps being interrupted."""
        self.reply = self._reply_speaker()
        try:
            self._converse()
        finally:
            self.reply = self.speaker

    def _converse(self) -> None:
        start_timeout = self.cfg["listen"]["start_timeout_s"]
        satellite = _is_satellite(self.active[0])
        vad = self.cfg["listen"]["satellite_vad_aggressiveness" if satellite else "vad_aggressiveness"]
        while True:
            self._play_and_wait(WAKE_CHIME, 22050)
            self._set_state("listening")
            audio = record_request(
                self._request_source(),
                start_timeout_s=start_timeout,
                end_silence_s=self.cfg["listen"]["end_silence_s"],
                max_seconds=self.cfg["listen"]["max_seconds"],
                aggressiveness=vad,
            )
            if audio is None:
                log.info("no speech after wake")
                self._clip_request(None, None)
                return

            self._set_state("thinking")
            t0 = time.monotonic()
            text = self.stt.transcribe(audio)
            log.info("heard (%.2fs): %r", time.monotonic() - t0, text)
            self._clip_request(audio, text)
            if not text:
                return
            self.events.send("heard", text=text)

            fast = self.core.intent(text, _room(self.active[0]))
            if fast.get("handled"):
                log.info("fast path (%.2fs): %r", time.monotonic() - t0, fast.get("speech"))
                # A command handled here ends whatever Hermes was talking
                # about; Hermes never saw it, so its old context would mislead.
                self.hermes.reset()
                reply, barged = self.say(fast.get("speech") or "") if not fast.get("silent") else ("", False)
            else:
                if self.ack_audio:
                    # Tell the user they were understood; Hermes is already
                    # being asked while this plays.
                    self.reply.play(*self.ack_audio)
                reply, barged = self.respond(text, t0)

            if barged:
                start_timeout = self.cfg["listen"]["start_timeout_s"]
                continue  # "Hey Taco" mid-answer: listen for the new request
            # A reply that asks a question gets a follow-up turn, no wake word.
            if not asks_question(reply):
                return
            start_timeout = self.cfg["listen"]["followup_s"]

    def say(self, text: str) -> tuple[str, bool]:
        """Speak a complete reply (fast-path answers). Returns (text, barged in)."""
        if not text:
            return "", False
        self.cancel.clear()
        self._set_state("speaking")
        self.events.send("reply", text=text)
        with BargeIn(self) as barge:
            self.reply.play(*self.synthesize(text))
            self.reply.wait()
        self._flush_after_reply()
        return ("" if self.cancel.is_set() else text), barge.heard

    def respond(self, text: str, t0: float) -> tuple[str, bool]:
        """Stream a Hermes reply sentence by sentence. Returns (text, barged in)."""
        spoken: list[str] = []
        first_audio = None
        self.cancel.clear()
        with BargeIn(self) as barge:
            try:
                room = _room(self.active[0])
                tool = lambda e: self.events.send("tool", **e)  # noqa: E731
                for sentence in self.hermes.ask(text, on_tool=tool, room=room):
                    if self.cancel.is_set():
                        log.info("reply cancelled")
                        break  # closes the stream; Hermes stops generating
                    audio, rate = self.synthesize(sentence)
                    if self.cancel.is_set():
                        break
                    if first_audio is None:
                        first_audio = time.monotonic() - t0
                        log.info("first audio after %.2fs", first_audio)
                        self._set_state("speaking")
                    self.reply.play(audio, rate)
                    spoken.append(sentence)
                    self.events.send("reply", text=" ".join(spoken))
            except (httpx.HTTPError, httpx.StreamError) as e:
                if not self.cancel.is_set():  # an abort also lands here
                    log.error("hermes request failed: %s", e)
                    self.reply.play(*self.synthesize(ERROR_REPLY))
                    spoken = [ERROR_REPLY]
            self.reply.wait()
        self._flush_after_reply()  # discard Taco's own voice picked up by the mics
        log.info("reply done in %.2fs: %r", time.monotonic() - t0, " ".join(spoken))
        # A cancelled reply never invites a follow-up question.
        return ("" if self.cancel.is_set() else " ".join(spoken)), barge.heard

    def _play_and_wait(self, audio, rate) -> None:
        # The wake chime plays in the kitchen, and in the turn's room too.
        self.speaker.play(audio, rate)
        if self.reply is not self.speaker:
            self.reply.play(audio, rate)
            self.reply.wait()
        self.speaker.wait()
        if _is_satellite(self.active[0]):
            # A satellite's audio arrives a few hundred ms late, so the end of
            # the chime would land after the flush and pass for speech.
            time.sleep(self.cfg["listen"]["satellite_lag_s"])
        self.flush_mics()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    for noisy in ("httpx", "httpx2", "huggingface_hub"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    VoiceLoop(load_config()).run()


if __name__ == "__main__":
    main()
