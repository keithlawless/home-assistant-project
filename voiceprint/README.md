# Voiceprints (speaker recognition): phase 0

Can Taco tell who is speaking, so it can say "Keith, the bedroom lights are
off" and give the generic reply when it doesn't know the voice? This folder
holds the offline check that answers that before anything live is built:
`voiceprint.py eval` measures speaker-embedding models on the saved wake
clips, room by room.

Nothing here runs in taco-voice or taco-core. Voice ID is a convenience, not
security: whatever is built on it later must never gate locks, purchases or
anything sensitive.

## Running it

On the Pi, from `~/taco`. Install sherpa-onnx outside the live venv, and put
the models in `/srv/taco/models/speaker/` (never the repo):

```
uv pip install --python ~/taco/.venv/bin/python --target /tmp/sid sherpa-onnx
cd /srv/taco/models/speaker
curl -LO https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx
curl -LO https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/wespeaker_en_voxceleb_resnet34.onnx
cd ~/taco
PYTHONPATH=/tmp/sid ~/taco/.venv/bin/python voiceprint/voiceprint.py eval \
    --model /srv/taco/models/speaker/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx \
    --model /srv/taco/models/speaker/wespeaker_en_voxceleb_resnet34.onnx
```

The report goes to `/srv/taco/voices/eval-<date>.txt`, and embeddings are
cached there, so a rerun after new labels only embeds the new clips.

## What it measures

Who said each clip comes from the wake verifier's `labels.csv` (see
`wakeword/verifier/`):

| Label | Counts as |
|---|---|
| `pos` | Keith |
| `why` = `user: <name> …` | that person, e.g. Lynda; her "talking" clips too |
| `neg`, `why` = `user: TV` | TV, hand-checked |
| other `neg` | "other": mostly TV, maybe some household talk without the wake word |
| `skip` | left out |

Each clip (wake preroll plus request) is embedded once. Clips are scored
against Keith's voiceprint (the mean embedding) built only from **other
days** (day folds), both from the same mic (`room`) and from all rooms
(`all`). The threshold for each row is the lowest one that names at most 2%
of the impostors (TV, other, Lynda). The row shows how many of Keith's clips
it still recognizes, and how many TV/other/Lynda clips it wrongly names. The
threshold is fitted on the same clips it is scored on, so read the numbers as
a best case. Lynda has too few clips for day folds, so her voiceprint is
built leaving out one clip at a time.

Caveats: auto-labelled `pos` clips are assumed to be Keith, so a few may
really be Lynda or a guest. The "other" impostors may include Keith talking
without the wake word, which makes the false-name numbers pessimistic.
