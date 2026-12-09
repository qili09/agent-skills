# Field Notes — time-report

Friction observed during runs that SKILL.md didn't anticipate. Append a dated entry at the
moment of surprise; keep it to what happened and what would have prevented it. Entries get
codified into SKILL.md when a pattern recurs and the user approves, then removed from here.
A clean run adds nothing.

Entry format:

```
## YYYY-MM-DD — <one-line summary> (<ticket ref>)
- What happened:
- What would have prevented it:
- Codify? (leave blank until retro)
```

---

<!-- No open notes. -->
<!-- 2026-09-09 Jira-native worklog leaves Tempo billing key empty: codified (Tempo REST posting path, SKILL.md step 6 + Guardrails). -->
<!-- 2026-10-29 nudge never reached the model: codified (hook additionalContext + stop_hook_active guard, 120-min cooldown, post_worklog extend/mark, SKILL.md description + step 6 + Nudge section). -->
<!-- 2026-11-05 late-evening UTC 'now' filed under the next day: codified (post_worklog derives Tempo startDate in local time; SKILL.md step 6). -->
<!-- 2026-11-19 compaction summary nominated a story: codified (session_time.py skips isCompactSummary/preamble records; SKILL.md step 2 + Guardrails). -->
<!-- 2026-11-20 transcript continued under a new session id after a folder rename: codified (session_time.py predecessor lineage + covered_until cutoff, `lineage` output; SKILL.md step 2). -->
<!-- 2026-12-08 mark instruction nominated the story it marked: codified (session_time.py ALREADY_LOGGED_RE + late_mention flag, nudge asks instead of posting; SKILL.md step 2). -->
