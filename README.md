# Gemini ORC New

Windows app for Chinese-to-Vietnamese video subtitles. This private development baseline is a source snapshot, not a release. It inherits the Windows OCR and overlapping-draft experiment from source revision dc11b5f. The existing app and film data stay separate. Android, benchmark media, research exports, logs, credentials, model weights and previous Git history are not part of the import.

## Acceptance plan

- OCR: compare one and two worker threads on the same annotated burn-in clips. Measure missed short cues, duplicate cues, onset/offset error, time to first draft, total time, and CPU cost. Do not enable a mode on the strength of synthetic timing alone.
- Translation: compare scene-context handling on original synthetic Chinese dialogue with human-reviewed Vietnamese references. Check speaker and addressee, pronouns, negation and factual meaning without changing cue IDs or timestamps.
- Playback and recovery: measure seek p95 and dropped frames during background processing. Resume after app interruption and provider errors without losing saved edits or producing duplicate cues.

Experimental early drafts and OCR/translation overlap remain off by default. Treat any live-film results separately from fixtures. Run tests with python -m pytest; some require optional media tools/models.
