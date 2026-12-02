---
description: Pull full context for an Instagram reel (video, frames, transcript, caption, comments, metadata)
argument-hint: <instagram reel url> [what you want to know]
---

Use the `instagram` MCP server to understand this Instagram reel: $ARGUMENTS

1. Call `analyze_reel` with the URL.
2. If the reel's visuals matter (on-screen text, code, demos, edits), call `watch_reel` to see the whole video,
   and `get_reel_frames` with `timestamps=[...]` and `width=1080` to read any small text precisely.
3. Then answer what I asked. If I asked nothing specific, give: what the reel is about, its key points/steps
   (combining transcript, on-screen text and caption), anything shown on screen worth copying (code, commands,
   links), and what the comments say (common questions, sentiment, notable replies).
