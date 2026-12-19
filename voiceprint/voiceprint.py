"""Can Taco tell who is speaking? An offline check on the saved wake clips.

Phase 0 of speaker recognition: before anything greets anyone by name, measure
how well a speaker-embedding model separates the household's voices from
each other and from the TV, room by room, on the real (often far-field)
audio Taco hears. See README.md in this folder. Run on the Pi from ~/taco,
with sherpa-onnx installed somewhere outside the live venv:

    PYTHONPATH=/tmp/sid ~/taco/.venv/bin/python voiceprint/voiceprint.py eval \\
        --model /srv/taco/models/speaker/<model>.onnx [--model ...]

Who said what comes from <clips_dir>/labels.csv (the wake verifier's labels,
which stay on the Pi): pos clips are Keith unless `why` names someone
("user: Lynda ..."), Lynda's "talking" clips count as her voice too, "user: TV"
negatives are TV, and other negatives are "other" (mostly TV, possibly some
household talk without the wake word: a pessimistic impostor set). A
<out>/who.csv (clip,who; Pi only) corrects clips the labels get wrong for
this purpose, e.g. a wake labelled neg whose request was really Keith's.
Embeddings are cached next to the report, so a rerun is quick.
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
import wave
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np

RATE = 16000
SHORT_S = 3.5          # "short": a near miss (2.4 s) or a wake with a brief request
MAX_FALSE = 0.02       # the operating point: at most 2% of impostors named
OWNER = "keith"        # the enrolled voice with enough clips to test


@dataclass
class Clip:
    clip: str      # kind/stem, as in labels.csv
    room: str      # the mic that heard it ("living room 2" = second BSS channel)
    who: str       # keith, lynda, ... or tv / other (impostors)
    day: str       # YYYYMMDD, for splitting by day
    seconds: float = 0.0


def who_of(label: str, why: str) -> str | None:
    """The voice in a labelled clip, or None to leave it out."""
    why = why.strip().lower()
    if why.startswith("user: ") and why[6:].split()[0] not in ("tv", "on", "or", "said", "retry"):
        return why[6:].split()[0]                     # "user: Lynda hey taco" -> lynda
    if label == "pos":
        return OWNER
    if label == "neg":
        return "tv" if why == "user: tv" else "other"
    return None                                       # skip: unclear, no words


def load_clips(clips_dir: Path, overrides: dict[str, str] | None = None) -> list[Clip]:
    out = []
    with open(clips_dir / "labels.csv", newline="") as f:
        for row in csv.DictReader(f):
            who = (overrides or {}).get(row["clip"]) or who_of(row["label"], row["why"])
            if who == "skip":
                continue
            if who is None or not (clips_dir / f"{row['clip']}.wav").exists():
                continue
            out.append(Clip(row["clip"], row["room"], who, row["clip"].split("/", 1)[1][:8]))
    return out


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), np.int16)


# -- scoring (pure, tested) ---------------------------------------------------------

def unit(v: np.ndarray) -> np.ndarray:
    return v / (np.linalg.norm(v, axis=-1, keepdims=True) + 1e-9)


def centroid(embs: list[np.ndarray] | np.ndarray) -> np.ndarray | None:
    """A voiceprint: the normalised mean of normalised embeddings."""
    if len(embs) == 0:
        return None
    return unit(unit(np.asarray(embs)).mean(axis=0))


def day_folds(days: list[str], k: int) -> list[set[str]]:
    """Split the distinct days into k groups, round robin in date order, so
    every fold covers the whole period (rooms and seasons) but no day's
    clips are ever scored against a voiceprint built from the same day."""
    uniq = sorted(set(days))
    k = max(1, min(k, len(uniq)))
    return [set(uniq[i::k]) for i in range(k)]


def cv_scores(clips: list[Clip], embs: dict[str, np.ndarray], k: int = 5) -> list[dict]:
    """Score every clip against the owner's voiceprints built without its
    day: per room (that mic's clips only) and all rooms. Other enrolled
    voices (too few clips for day folds) are left out one clip at a time;
    `best_other` is the highest of their scores, for the margin."""
    by_who = defaultdict(list)
    for c in clips:
        by_who[c.who].append(c)
    others = [w for w in by_who if w not in (OWNER, "tv", "other")]
    rows = []
    for fold in day_folds([c.day for c in clips], k):
        train = [c for c in by_who[OWNER] if c.day not in fold]
        all_room = centroid([embs[c.clip] for c in train])
        per_room = {r: centroid([embs[c.clip] for c in train if c.room == r])
                    for r in {c.room for c in train}}
        for c in clips:
            if c.day not in fold:
                continue
            e = unit(embs[c.clip])
            room_c = per_room.get(c.room)
            best_other = max((float(e @ v) for w in others
                              if (v := centroid([embs[o.clip] for o in by_who[w] if o.clip != c.clip])) is not None),
                             default=-1.0)
            rows.append({"clip": c.clip, "room": c.room, "who": c.who, "seconds": c.seconds,
                         "all": float(e @ all_room) if all_room is not None else -1.0,
                         "room_score": float(e @ room_c) if room_c is not None else -1.0,
                         "best_other": best_other})
    return rows


def threshold_for(owner: list[float], impostor: list[float], max_false: float = MAX_FALSE) -> tuple[float, float, float]:
    """The lowest threshold naming at most `max_false` of impostors:
    (threshold, owner accepted, impostors accepted)."""
    imp = np.sort(np.asarray(impostor, dtype=float))
    if len(imp) == 0:
        t = 0.0
    else:
        allowed = int(np.floor(max_false * len(imp)))   # how many impostors may pass
        t = float(imp[len(imp) - 1 - allowed]) + 1e-6   # just above the next one
    own = np.asarray(owner, dtype=float)
    return (t, float((own >= t).mean()) if len(own) else 0.0,
            float((imp >= t).mean()) if len(imp) else 0.0)


# -- the report -----------------------------------------------------------------------

def embed_all(model: Path, clips_dir: Path, clips: list[Clip], cache: Path) -> tuple[dict, float]:
    """Embeddings by clip (cached), and the mean ms per embedding."""
    have = dict(np.load(cache)) if cache.exists() else {}
    todo = [c for c in clips if c.clip not in have]
    ms = []
    if todo:
        import sherpa_onnx   # only here: the tests don't need it
        ex = sherpa_onnx.SpeakerEmbeddingExtractor(
            sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(model), num_threads=2))
        for i, c in enumerate(todo, 1):
            audio = read_wav(clips_dir / f"{c.clip}.wav").astype(np.float32) / 32768
            t0 = time.monotonic()
            s = ex.create_stream()
            s.accept_waveform(RATE, audio)
            s.input_finished()
            have[c.clip] = np.asarray(ex.compute(s), dtype=np.float32)
            ms.append((time.monotonic() - t0) * 1000)
            if i % 50 == 0:
                print(f"  {model.stem}: {i}/{len(todo)}", file=sys.stderr)
        np.savez(cache, **have)
    return have, (float(np.mean(ms)) if ms else float("nan"))


def load_overrides(path: Path) -> dict[str, str]:
    """who.csv: `clip,who` rows (who = a name, tv, other or skip)."""
    if not path.exists():
        return {}
    with open(path, newline="") as f:
        return {r["clip"].strip(): r["who"].strip().lower() for r in csv.DictReader(f)}


def report(model: Path, clips_dir: Path, out_dir: Path, folds: int) -> str:
    overrides = load_overrides(out_dir / "who.csv")
    clips = load_clips(clips_dir, overrides)
    for c in clips:
        with wave.open(str(clips_dir / f"{c.clip}.wav")) as w:
            c.seconds = w.getnframes() / RATE
    embs, ms = embed_all(model, clips_dir, clips, out_dir / f"cache-{model.stem}.npz")
    rows = cv_scores(clips, embs, folds)
    lines = [f"== {model.name}  ({ms:.0f} ms per clip, {len(clips)} clips, {folds} day folds, "
             f"{len(overrides)} who.csv overrides)", ""]
    counts = defaultdict(lambda: defaultdict(int))
    for c in clips:
        counts[c.room][c.who] += 1
    lines.append("clips per room: " + "; ".join(
        f"{r}: " + ", ".join(f"{w} {n}" for w, n in sorted(ws.items())) for r, ws in sorted(counts.items())))
    lines.append("")
    lines.append(f"{'room':14s} {'voiceprint':10s} {'thresh':>6s} {'keith ok':>9s} {'impostor':>9s} "
                 f"{'tv':>5s} {'other':>6s} {'lynda':>6s} {'short ok':>9s}")

    every_imp = [r["all"] for r in rows if r["who"] != OWNER]

    def line(room: str, key: str, rs: list[dict]) -> None:
        own = [r[key] for r in rs if r["who"] == OWNER]
        imp = [r[key] for r in rs if r["who"] != OWNER]
        if not own:
            return
        if not imp:
            # No impostor was ever heard on this mic (the bedroom): use the
            # all-rooms voiceprint at the threshold all rooms' impostors set.
            if key != "all":
                return
            t, _, _ = threshold_for([], every_imp)
            ok, bad = float(np.mean(np.asarray(own) >= t)), float("nan")
            room += "*"
        else:
            t, ok, bad = threshold_for(own, imp)
        def passed(who):
            xs = [r[key] for r in rs if r["who"] == who]
            return f"{sum(x >= t for x in xs)}/{len(xs)}" if xs else "-"
        short = [r[key] for r in rs if r["who"] == OWNER and r["seconds"] < SHORT_S]
        short_ok = f"{sum(x >= t for x in short)}/{len(short)}" if short else "-"
        lines.append(f"{room:14s} {key.replace('_score', ''):10s} {t:6.3f} {ok:9.0%} {'-' if bad != bad else f'{bad:.0%}':>9s} "
                     f"{passed('tv'):>5s} {passed('other'):>6s} {passed('lynda'):>6s} {short_ok:>9s}")

    for room in sorted({r["room"] for r in rows}):
        rs = [r for r in rows if r["room"] == room]
        line(room, "room_score", rs)
        line(room, "all", rs)
    line("ALL ROOMS", "all", rows)
    lines.append("* no impostors on this mic: the all-rooms threshold, so 'impostor' can't be measured")

    # Telling the household apart: Lynda against Keith's voiceprint and hers.
    lyn = [r for r in rows if r["who"] == "lynda"]
    if lyn:
        lines += ["", "lynda clips (keith voiceprint for her room / all, her own voiceprint left-one-out):"]
        for r in lyn:
            lines.append(f"  {r['clip']:45s} keith {r['room_score']:.3f}/{r['all']:.3f}  lynda {r['best_other']:.3f}"
                         f"  -> {'lynda' if r['best_other'] > max(r['room_score'], r['all']) else 'KEITH'}")
        kept = [r for r in rows if r["who"] == OWNER]
        wrong = sum(r["best_other"] > r["room_score"] for r in kept)
        lines.append(f"keith clips closer to lynda's voiceprint than to keith's room voiceprint: {wrong}/{len(kept)}")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("eval", help="cross-check speaker models on the labelled clips")
    e.add_argument("--model", type=Path, action="append", required=True)
    e.add_argument("--clips", type=Path, default=Path("/srv/taco/wake_clips"))
    e.add_argument("--out", type=Path, default=Path("/srv/taco/voices"))
    e.add_argument("--folds", type=int, default=5)
    a = p.parse_args(argv)
    a.out.mkdir(parents=True, exist_ok=True)
    text = "\n".join(report(m, a.clips, a.out, a.folds) for m in a.model)
    path = a.out / f"eval-{time.strftime('%Y%m%d-%H%M')}.txt"
    path.write_text(text)
    print(text)
    print(f"saved {path}", file=sys.stderr)


if __name__ == "__main__":
    main()
