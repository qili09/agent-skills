#!/usr/bin/env python3
"""Compute time spent per Jira story from a Claude Code session transcript.

Usage:
  session_time.py <transcript.jsonl> [--issue KEY] [--gap-min 20] [--round-min 15] [--json]
  session_time.py <transcript.jsonl> --nudge [--stop-hook-active] [--cooldown-min 120]
        # Stop-hook mode: print a hookSpecificOutput/additionalContext JSON (which Claude Code feeds
        # back to the model so the skill runs autonomously) or nothing. --stop-hook-active mirrors the
        # hook input flag of the same name and always prints nothing (loop guard).

Rules (approved 2026-09-09):
  * Jira keys are taken only from user-authored text (slash-command args and prose),
    never from tool results, system reminders, or assistant output.
  * Active time = sum of gaps between consecutive timestamped records that are <= gap-min.
  * Rounded to the nearest round-min, minimum one round-min.
  * Time is charged to the story the conversation was on at each moment (a user message naming
    a story switches the current story); one session across several stories → one allocation each.
  * (2026-10-29) A story already posted via Tempo *today* from this session is "extendable": the
    allocation names that Tempo worklog id and the new total, so the skill updates the existing
    entry instead of adding a second one for the same day.
  * (2026-11-19) Compaction summaries are user-role records but recount context, not work: they
    never nominate a story (flag `isCompactSummary`, or text starting with the continuation preamble).
  * (2026-12-08) A user message that is itself an instruction about already-logged time ("mark
    them", "I logged X manually", "already entered", "don't log") nominates nothing; and a story
    whose first mention is the session's *last* user message is flagged `late_mention` — the
    nudge then asks which story to charge instead of posting.
  * (2026-11-20) A session that continues under a new id (compaction, often after a project-folder
    rename) names its predecessor in the compaction record's `session_id`; active time before the
    predecessor's last ledger post is excluded (`lineage` in the output) so it is not charged twice.
"""
import json, os, re, sys, time
from datetime import datetime, timezone

LEDGER = os.path.expanduser("~/.claude/time-report/ledger.jsonl")
NUDGE_STATE = os.path.expanduser("~/.claude/time-report/nudge-state.json")
CONFIG = os.path.expanduser("~/.claude/time-report/config.json")  # optional: {"projects": ["PROJ"]}
KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,9}-\d{1,6})\b")
# Things that look like Jira keys but never are (hash names, standards, CVEs, model names...)
NOT_PROJECTS = {"SHA", "MD", "UTF", "ISO", "RFC", "TLS", "SSL", "AES", "RSA", "CVE", "HTTP", "HTTPS",
                "GPT", "IEEE", "ANSI", "ASCII", "X", "P", "V", "TCP", "UDP", "IP", "IPV", "AWS", "GCP",
                "ID", "UUID", "COVID", "OAUTH", "HMAC", "PKCS", "ECDSA", "TLSV", "SSLV"}


def allowed_projects():
    try:
        return set(json.load(open(CONFIG)).get("projects") or [])
    except Exception:
        return set()


def is_issue_key(key):
    proj = key.split("-")[0]
    if proj in NOT_PROJECTS:
        return False
    allow = allowed_projects()
    return proj in allow if allow else True
SYSREM_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
CMD_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.S)
COMPACT_PREAMBLE = "This session is being continued from a previous conversation"
# A message that tells the skill about time already logged (or not to log) is bookkeeping, not work.
ALREADY_LOGGED_RE = re.compile(
    r"\bmark(?:ed)?\s+(?:them|it|this|that|these|those|[A-Z][A-Z0-9]{1,9}-\d{1,6})\b"
    r"|\blogged\b[^.\n]{0,80}?\bmanually\b|\bmanually\s+(?:logged|entered)\b"
    r"|\balready\s+(?:logged|entered)\b|\b(?:don'?t|do not)\s+log\b|\bnot\s+billable\b", re.I)


def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def user_text(rec):
    """Return user-authored text from a transcript record, or '' if none."""
    if rec.get("type") != "user":
        return ""
    if rec.get("isCompactSummary"):
        return ""  # compaction summary: context recap, never a story nomination (2026-11-19)
    msg = rec.get("message") or {}
    content = msg.get("content")
    parts = []
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
            # tool_result blocks are deliberately ignored
    text = "\n".join(parts)
    text = SYSREM_RE.sub("", text)
    if "[SYSTEM NOTIFICATION" in text or "<task-notification>" in text:
        return ""
    if text.lstrip().startswith(COMPACT_PREAMBLE):
        return ""
    return text


def load(path):
    recs = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if d.get("timestamp"):
                recs.append(d)
    recs.sort(key=lambda r: r["timestamp"])
    return recs


def predecessor_sessions(recs, session_id):
    """Session ids this transcript continues from: the compaction record written at a hand-over
    carries the *old* id in `session_id` next to the new `sessionId` (observed 2026-11-20)."""
    out = []
    for r in recs:
        if r.get("isCompactSummary"):
            old = r.get("session_id")
            if old and old != session_id and old != r.get("sessionId") and old not in out:
                out.append(old)
    return out


def covered_until(pred_sessions):
    """Latest ledger post made under any predecessor session: everything before it is already
    charged (the predecessor posted its full remainder at that moment)."""
    if not pred_sessions or not os.path.exists(LEDGER):
        return None
    latest = None
    with open(LEDGER) as fh:
        for line in fh:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("session_id") in pred_sessions and e.get("posted_at"):
                t = parse_ts(e["posted_at"])
                latest = t if latest is None or t > latest else latest
    return latest


def analyse(path, gap_min=20, round_min=15):
    """Attribute active time to the story the conversation was on at each moment.

    A user message that names a story (slash-command args or prose) switches the *current*
    story; time between consecutive records is charged to the current story. Time before
    the first mention goes to the first story mentioned. One session that moves across
    several stories therefore yields several allocations (user rule, 2026-09-09).
    """
    recs = load(path)
    if not recs:
        return {"error": "no timestamped records", "transcript": path}
    session_id = next((r.get("sessionId") for r in recs if r.get("sessionId")), None)
    ts = [parse_ts(r["timestamp"]) for r in recs]
    wall = (ts[-1] - ts[0]).total_seconds()

    # Pass 1: which story is "current" at each record, plus mention counts.
    counts, cmd_keys, current = {}, set(), None
    current_at = []
    first_idx, last_user_idx = {}, None
    for i, r in enumerate(recs):
        t = user_text(r)
        if t and ALREADY_LOGGED_RE.search(t):
            t = ""  # bookkeeping instruction about already-logged time: nominates nothing (2026-12-08)
        if t:
            last_user_idx = i
            keys_here = []
            for m in CMD_ARGS_RE.findall(t):
                for k in filter(is_issue_key, KEY_RE.findall(m)):
                    cmd_keys.add(k)
                    counts[k] = counts.get(k, 0) + 3
                    keys_here.append(k)
            for k in filter(is_issue_key, KEY_RE.findall(t)):
                counts[k] = counts.get(k, 0) + 1
                keys_here.append(k)
            for k in keys_here:
                first_idx.setdefault(k, i)
            if keys_here:
                # switch to the first key named in this message unless the current story is also named
                if current not in keys_here:
                    current = keys_here[0]
        current_at.append(current)
    first_story = next((c for c in current_at if c), None)
    current_at = [c or first_story for c in current_at]

    # Lineage: time already charged under a predecessor session is excluded (2026-11-20).
    preds = predecessor_sessions(recs, session_id)
    cutoff = covered_until(preds)
    excluded = 0.0

    # Pass 2: charge gaps to the story current at the *start* of each gap.
    active_by = {}
    seen_by = {}
    active = 0.0
    for i in range(len(ts) - 1):
        gap = (ts[i + 1] - ts[i]).total_seconds()
        if 0 <= gap <= gap_min * 60:
            if cutoff and ts[i] < cutoff:
                excluded += gap
                continue
            active += gap
            k = current_at[i]
            if k:
                active_by[k] = active_by.get(k, 0.0) + gap
        k = current_at[i]
        if k:
            fs, ls = seen_by.get(k, (ts[i], ts[i]))
            seen_by[k] = (min(fs, ts[i]), max(ls, ts[i + 1]))

    unit = round_min * 60
    def rnd(sec):
        return max(unit, int(round(sec / unit)) * unit)

    allocations = []
    for k, sec in sorted(active_by.items(), key=lambda kv: -kv[1]):
        fs, ls = seen_by[k]
        logged = logged_for(session_id, k)
        logged_sec = sum(int(e.get("seconds", 0)) for e in logged)
        remainder = max(0, int(sec) - logged_sec)
        # remainder rounds to the same 15-min grid; below half a unit it is not worth an entry
        rem_rounded = int(round(remainder / unit)) * unit if logged else rnd(sec)
        ext = extendable_entry(logged)
        allocations.append({
            "issue": k,
            "active_seconds": int(sec),
            "rounded_seconds": rnd(sec),
            "rounded_human": human(rnd(sec)),
            "started": fs.isoformat(),
            "ended": ls.isoformat(),
            "mentions": counts.get(k, 0),
            "from_command_args": k in cmd_keys,
            "already_logged": logged,
            "logged_seconds": logged_sec,
            "unlogged_seconds": remainder,
            "unlogged_rounded_seconds": rem_rounded,
            "unlogged_human": human(rem_rounded) if rem_rounded else "0m",
            "extendable": ext,
            "extend_to_seconds": (ext["seconds_so_far"] + rem_rounded) if ext else None,
            # first named only in the session's last user message: the time predates the mention (2026-12-08)
            "late_mention": first_idx.get(k) is not None and first_idx.get(k) == last_user_idx and len(active_by) == 1,
        })
    primary = allocations[0]["issue"] if allocations else None
    return {
        "transcript": path,
        "session_id": session_id,
        "started": ts[0].isoformat(),
        "ended": ts[-1].isoformat(),
        "records": len(recs),
        "wall_clock_seconds": int(wall),
        "active_seconds": int(active),
        "rounded_seconds": rnd(active),
        "rounded_human": human(rnd(active)),
        "primary_issue": primary,
        "primary_mentions": counts.get(primary, 0) if primary else 0,
        "from_command_args": primary in cmd_keys if primary else False,
        "referenced_issues": [k for k in sorted(counts, key=lambda k: -counts[k]) if k not in active_by],
        "allocations": allocations,
        "already_logged": logged_for(session_id, primary),
        "lineage": ({"predecessor_sessions": preds, "covered_until": cutoff.isoformat(),
                     "excluded_seconds": int(excluded)} if cutoff else None),
    }


def local_day(iso):
    """Local calendar day of an ISO timestamp (naive → UTC)."""
    try:
        dt = parse_ts(iso)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().date().isoformat()


def extendable_entry(logged):
    """The Tempo worklog posted *today* (local day) for this session+story, if any, with the
    seconds already attributed to it across the ledger (original post + later extensions)."""
    today = datetime.now().astimezone().date().isoformat()
    todays = [e for e in logged if e.get("tempo_worklog_id") and local_day(e.get("posted_at", "")) == today]
    if not todays:
        return None
    tid = todays[-1]["tempo_worklog_id"]
    so_far = sum(int(e.get("seconds", 0)) for e in logged if e.get("tempo_worklog_id") == tid)
    return {"tempo_worklog_id": tid, "seconds_so_far": so_far, "posted_at": todays[-1].get("posted_at")}


def human(sec):
    h, m = divmod(int(sec) // 60, 60)
    return ((f"{h}h " if h else "") + (f"{m}m" if m or not h else "")).strip()


def logged_for(session_id, issue):
    if not (session_id and issue) or not os.path.exists(LEDGER):
        return []
    out = []
    with open(LEDGER) as fh:
        for line in fh:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("session_id") == session_id and e.get("issue") == issue:
                out.append(e)
    return out


def nudge(path, stop_hook_active=False, min_active_min=1, cooldown_min=120):
    """Any real work on a story is worth logging (Qi, 2026-09-09): nudge as soon as there is
    at least one minute of active time on any story that has no ledger entry yet.

    2026-10-29: the nudge is returned as Stop-hook `additionalContext`, which Claude Code feeds
    back to the model (a `systemMessage` is only printed to the user and was being missed), so
    the skill runs on its own. Cooldown 120 min per session (user rule, 2026-10-29); later
    nudges in the same session extend the day's existing Tempo entry. `stop_hook_active` is
    the hook-input flag set when the model is already continuing because of a Stop hook — we
    then stay silent so the hook can never loop."""
    if stop_hook_active:
        return None
    r = analyse(path)
    if r.get("error"):
        return None
    pending = [a for a in r.get("allocations", [])
               if a["active_seconds"] >= min_active_min * 60 and a["unlogged_rounded_seconds"] > 0]
    if not pending:
        return None
    state = {}
    if os.path.exists(NUDGE_STATE):
        try:
            state = json.load(open(NUDGE_STATE))
        except Exception:
            state = {}
    last = state.get(r["session_id"], 0)
    now = time.time()
    if now - last < cooldown_min * 60:
        return None
    state[r["session_id"]] = now
    os.makedirs(os.path.dirname(NUDGE_STATE), exist_ok=True)
    json.dump(state, open(NUDGE_STATE, "w"))
    if all(a.get("late_mention") for a in pending):
        state[r["session_id"]] = now
        os.makedirs(os.path.dirname(NUDGE_STATE), exist_ok=True)
        json.dump(state, open(NUDGE_STATE, "w"))
        a = pending[0]
        text = (f"time-report nudge: {a['unlogged_human']} of unlogged work in this session, but the only story "
                f"named ({a['issue']}) first appears in the last user message, so the time may not belong to it. "
                f"Ask the user which story to charge (or none); do not post until they answer. "
                f"transcript: {path}; session: {r['session_id']}.")
        return {"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": text}}

    def describe(a):
        s = f"{a['unlogged_human']} on {a['issue']}"
        if a.get("extendable"):
            s += (f" (extend today's Tempo worklog {a['extendable']['tempo_worklog_id']} "
                  f"by {a['unlogged_human']})")
        elif a["already_logged"]:
            s += " (since last entry)"
        return s
    parts = "; ".join(describe(a) for a in pending)
    text = (f"time-report nudge: unlogged work in this session — {parts}. "
            f"Invoke the time-report skill now and post autonomously (no confirmation gate); "
            f"transcript: {path}; session: {r['session_id']}.")
    return {"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": text}}


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    path = argv[1]
    args = argv[2:]
    if "--nudge" in args:
        cd = int(args[args.index("--cooldown-min") + 1]) if "--cooldown-min" in args else 120
        out = nudge(path, stop_hook_active="--stop-hook-active" in args, cooldown_min=cd)
        if out:
            print(json.dumps(out))
        return 0
    gap = int(args[args.index("--gap-min") + 1]) if "--gap-min" in args else 20
    rnd = int(args[args.index("--round-min") + 1]) if "--round-min" in args else 15
    r = analyse(path, gap, rnd)
    if "--issue" in args:
        # --issue KEY charges the WHOLE session to KEY (2026-09-16 field note): the per-story
        # split is replaced by a single allocation, never filtered down to KEY's own slice.
        k = args[args.index("--issue") + 1]
        unit = rnd * 60
        logged = logged_for(r.get("session_id"), k)
        logged_sec = sum(int(e.get("seconds", 0)) for e in logged)
        remainder = max(0, r["active_seconds"] - logged_sec)
        rem_rounded = int(round(remainder / unit)) * unit if logged else r["rounded_seconds"]
        prior = next((a for a in r.get("allocations", []) if a["issue"] == k), None)
        ext = extendable_entry(logged)
        r["primary_issue"] = k
        r["already_logged"] = logged
        r["allocations"] = [{
            "issue": k, "active_seconds": r["active_seconds"], "rounded_seconds": r["rounded_seconds"],
            "rounded_human": r["rounded_human"], "started": r["started"], "ended": r["ended"],
            "mentions": prior["mentions"] if prior else 0,
            "from_command_args": prior["from_command_args"] if prior else False,
            "already_logged": logged, "logged_seconds": logged_sec,
            "unlogged_seconds": remainder, "unlogged_rounded_seconds": rem_rounded,
            "unlogged_human": human(rem_rounded) if rem_rounded else "0m",
            "extendable": ext, "extend_to_seconds": (ext["seconds_so_far"] + rem_rounded) if ext else None,
            "note": "issue forced by --issue; whole-session active time charged to it"}]
    print(json.dumps(r, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
