---
name: karaoke-coach
description: Analyze karaoke singer profiles, listen to recorded voices, give honest singing feedback (pitch, range, voice type, technique), recommend tailored songs, and persist feedback back to the Omarchy Karaoke Vocal Profile window via the karaoke-coach MCP server. Use whenever the user asks to evaluate someone's singing, vocal range, voice type, or song recommendations for a karaoke profile (e.g. Lucas, Esther, Kamilla).
---

# Karaoke Vocal Coach Workflow

When the user asks to analyze a singer's voice, evaluate a karaoke recording, or recommend songs for a profile:

1. **Discover profiles & recordings** using the `karaoke-coach` MCP server:
   - Call `list_profiles` (and `list_recordings` if the user mentions a recent unsaved recording or a specific song).
   - Call `get_profile` for the target singer to see their cumulative vocal map, history, and offline recommendations.

2. **Get acoustic DSP metrics**:
   - Call `analyze_recording` on the target recording(s) (or `save_to_profile=true` if importing a recent cached recording into their profile).
   - Review:
     - `score` (`melodyScore` vs `Voz-guia.flac` when available, or chromatic fallback)
     - `lowestNote`, `highestNote`, `comfortLowNote`–`comfortHighNote` (p10–p90 sweet spot), `medianNote` (Hz)
     - `timbre` (`spectralCentroidHz`, `h1MinusH2Db`)
     - `registers` (`low`, `mid`, `high` accuracy & stability)
     - `guideComparison` (`octaveShift`, `biasCents`, `bestMoments`, `focusMoments`)

3. **Listen directly to the singer's voice**:
   - Call `prepare_listen_clips` to export 1–2 clean 45-second MP3 clips (verse + climax) into `~/.cache/omarchy/voz-guia/clips/` (if the singer has only completed the 3-step vocal baseline test and no full songs yet, `prepare_listen_clips` automatically exports the vocal test audio).
   - Use `read_file` on the returned MP3 clip path(s) to actually hear the singer's tone color, projection, breath control, phrasing, and register transitions (*passaggio*) — never rely solely on numbers when audio clips are available!

4. **Give clear, honest, encouraging feedback**:
   - **Voice profile:** estimated voice type (Bass / Baritone / Tenor / Contralto / Mezzo-Soprano / Soprano) + confidence based on how many songs are recorded so far.
   - **What sounded great:** specific phrases, registers, and timbre qualities heard in the clips.
   - **Actionable next steps:** concrete, practical tips (projection, breath support, microphone distance/gain, specific timestamp moments to watch).
   - **Tailored repertoire:** recommend songs matching their actual sweet spot (`comfortLowNote`–`comfortHighNote`) and timbre (both Portuguese/BR and International, noting original key vs slight transpose if helpful).

5. **Persist feedback back to Omarchy**:
   - Call `save_feedback` with a concise `summary`, `voice_type_note`, `strengths`, `tips`, and `recommended_songs` so the Omarchy **Vocal Profile** (`Perfil vocal`) window immediately shows the updated coaching and song suggestions offline.
