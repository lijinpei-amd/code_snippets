#!/usr/bin/env python3
"""Report session costs and prompt-cache hit rates from local agent transcripts.

Claude Code and Codex costs use API list prices. Pi uses saved costs.
Antigravity CLI (agy) contributes token counts. Costs may differ from
gateway billing.
"""

import argparse
import collections
import contextlib
import datetime
import json
import os
import pathlib
import re
import sqlite3
from dataclasses import dataclass, field
from urllib.parse import unquote, urlparse

# model prefix -> (input, output, cache_read) in $ per 1M tokens.
# Cache writes: 5m = 1.25x input, 1h = 2x input. Longest prefix wins.
PRICES = {
    "claude-fable-5-1": (10, 50, 0.25),
    "claude-mythos-5-1": (10, 50, 0.25),
    "claude-fable-5": (10, 50, 1.00),
    "claude-mythos-5": (10, 50, 1.00),
    "claude-opus-5-5": (4, 20, 0.20),
    "claude-opus-5": (5, 25, 0.50),
    "claude-opus-4-8": (5, 25, 0.50),
    "claude-opus-4-7": (5, 25, 0.50),
    "claude-opus-4-6": (5, 25, 0.50),
    "claude-opus-4-5": (5, 25, 0.50),
    "claude-opus-4": (15, 75, 1.50),
    "claude-sonnet-5-5": (2, 10, 0.10),
    "claude-sonnet-5": (2, 10, 0.20),
    "claude-sonnet-4": (3, 15, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),  # <=100K-token prompt tier
    "claude-haiku-4-5": (1, 5, 0.10),
    "claude-3-5-haiku": (0.80, 4, 0.08),
}

# Standard API rates for requests up to and above 272K input tokens.
# Input, output, cache read, and 30-minute cache write per million tokens.
# https://developers.openai.com/api/docs/pricing#token-prices
SOL_RATES = ((2, 10, 0.10, 2.50), (4, 15, 0.20, 5))
CODEX_PRICES = {
    "gpt-6.2-sol": SOL_RATES,
    "gpt-6.1-sol": SOL_RATES,
    "gpt-5.6-sol": ((5, 30, 0.50, 6.25), (10, 45, 1, 12.50)),
}


def price_for(model):
    model = re.sub(r"\[.*\]$", "", model)
    for prefix in sorted(PRICES, key=len, reverse=True):
        if model.startswith(prefix):
            return PRICES[prefix]
    return None


class Usage:
    def __init__(self):
        self.cost = 0.0
        self.input = self.output = self.cache_read = self.cache_write = 0
        self.models = collections.Counter()
        self.unpriced = collections.Counter()

    @property
    def prompt_tokens(self):
        return self.input + self.cache_read + self.cache_write

    def record(self, model, inp, out, cr, cw, cost):
        if not (inp or out or cr or cw or cost):
            return
        self.input += inp
        self.output += out
        self.cache_read += cr
        self.cache_write += cw
        self.models[model] += 1
        if cost is None:
            self.unpriced[model] += 1
        else:
            self.cost += cost

    def add(self, other):
        self.cost += other.cost
        self.input += other.input
        self.output += other.output
        self.cache_read += other.cache_read
        self.cache_write += other.cache_write
        self.models.update(other.models)
        self.unpriced.update(other.unpriced)


def json_lines(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict):
                yield entry


def message_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return next((b.get("text", "") for b in content if b.get("type") == "text"), "")
    return ""


def read_transcript(path):
    """Returns (Usage, first_timestamp, first_user_text) for one jsonl file."""
    # Streaming writes several entries per message id; keep the last one.
    by_id = {}
    first_ts = None
    first_text = ""
    for line, entry in enumerate(json_lines(path)):
        if first_ts is None and entry.get("timestamp"):
            first_ts = entry["timestamp"]
        msg = entry.get("message")
        if not isinstance(msg, dict):
            continue
        if not first_text and entry.get("type") == "user":
            first_text = message_text(msg.get("content"))
        if "usage" in msg and msg.get("model") not in (None, "<synthetic>"):
            by_id[msg.get("id") or line] = (msg["model"], msg["usage"])

    total = Usage()
    for model, u in by_id.values():
        cw = u.get("cache_creation") or {}
        cw_5m = cw.get("ephemeral_5m_input_tokens", 0)
        cw_1h = cw.get("ephemeral_1h_input_tokens", 0)
        if not cw:
            cw_5m = u.get("cache_creation_input_tokens", 0)
        inp = u.get("input_tokens", 0)
        out = u.get("output_tokens", 0)
        cr = u.get("cache_read_input_tokens", 0)
        p = price_for(model)
        cost = None
        if p:
            p_in, p_out, p_cr = p
            cost = (inp * p_in + out * p_out + cr * p_cr
                    + cw_5m * p_in * 1.25 + cw_1h * p_in * 2) / 1e6
        total.record(re.sub(r"\[.*\]$", "", model), inp, out, cr, cw_5m + cw_1h, cost)
    return total, first_ts, first_text


CODEX_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens")


def record_codex(total, model, prompt, out, cr, cw):
    # The Responses API includes both cache categories in input_tokens.
    cr = min(cr, prompt)
    cw = min(cw, prompt - cr)
    inp = prompt - cr - cw
    rates = CODEX_PRICES.get(re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model))
    cost = None
    if rates:
        p_in, p_out, p_cr, p_cw = rates[prompt > 272_000]
        cost = (inp * p_in + out * p_out + cr * p_cr + cw * p_cw) / 1e6
    total.record(model, inp, out, cr, cw, cost)


def read_codex(path):
    total, fallback = Usage(), Usage()
    meta, model, prompt = {}, "unknown", ""
    previous = None
    seen = set()
    for entry in json_lines(path):
        kind, data = entry.get("type"), entry.get("payload", {})
        if kind == "session_meta":
            meta = data
        elif kind == "turn_context":
            model = data.get("model") or model
        elif kind == "token_usage_record" and data.get("usage"):
            response_id = data.get("response_id")
            if response_id and response_id in seen:
                continue
            if response_id:
                seen.add(response_id)
            record_codex(total, data.get("model") or model,
                         *(data["usage"].get(k, 0) for k in CODEX_TOKEN_FIELDS))
        elif kind == "event_msg" and data.get("type") == "user_message":
            prompt = prompt or data.get("message", "")
        elif kind == "event_msg" and data.get("type") == "token_count":
            info = data.get("info") or {}
            cumulative = info.get("total_token_usage")
            if not cumulative:
                continue
            current = tuple(cumulative.get(k, 0) for k in CODEX_TOKEN_FIELDS)
            if previous is None or any(a < b for a, b in zip(current, previous)):
                # The first event in a resumed segment can carry prior usage.
                last = info.get("last_token_usage") or cumulative
                delta = tuple(last.get(k, 0) for k in CODEX_TOKEN_FIELDS)
            else:
                delta = tuple(a - b for a, b in zip(current, previous))
            previous = current
            record_codex(fallback, model, *delta)
    return total if total.models else fallback, meta, prompt


def read_pi(path):
    total = Usage()
    meta, prompt, fork_time = {}, "", ""
    seen = set()
    for entry in json_lines(path):
        if entry.get("type") == "session":
            meta = entry
            # Forked sessions retain the original entries and timestamps.
            if meta.get("parentSession"):
                fork_time = meta.get("timestamp", "")
        if entry.get("type") != "message":
            continue
        msg = entry.get("message", {})
        if msg.get("role") == "user":
            prompt = prompt or message_text(msg.get("content"))
        usage = msg.get("usage")
        if msg.get("role") != "assistant" or not usage or entry.get("timestamp", "") < fork_time:
            continue
        entry_id = entry.get("id")
        if entry_id and entry_id in seen:
            continue
        if entry_id:
            seen.add(entry_id)
        cost = usage.get("cost") or {}
        dollars = cost.get("total") if cost.get("total") or cost.get("totalFromProvider") else None
        total.record(msg.get("model") or "unknown",
                     *(usage.get(k, 0) for k in ("input", "output", "cacheRead", "cacheWrite")),
                     dollars)
    return total, meta, prompt


def varint(data, offset):
    value = 0
    for shift in range(0, 64, 7):
        if offset >= len(data):
            break
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7f) << shift
        if byte < 0x80:
            return value, offset
    raise ValueError("invalid protobuf varint")


def proto_fields(data, wanted):
    """Read the selected scalar fields in an agy metadata protobuf."""
    fields = {}
    offset = 0
    while offset < len(data):
        tag, offset = varint(data, offset)
        field, wire = divmod(tag, 8)
        if wire == 0:
            value, offset = varint(data, offset)
        else:
            if wire == 2:
                size, offset = varint(data, offset)
            elif wire in (1, 5):
                size = 8 if wire == 1 else 4
            else:
                raise ValueError("unsupported protobuf wire type")
            end = offset + size
            if end > len(data):
                raise ValueError("truncated protobuf field")
            value = data[offset:end] if field in wanted else None
            offset = end
        if field in wanted:
            fields[field] = value
    return fields


def read_agy(path):
    total = Usage()
    seen = set()
    with contextlib.closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
        for (data,) in db.execute("SELECT data FROM gen_metadata"):
            # CortexStepGeneratorMetadata.chat_model -> ChatModelMetadata.usage.
            gen = proto_fields(data or b"", {1})
            chat = proto_fields(gen.get(1, b""), {3, 4, 19, 21, 22})
            # ModelUsageStats: input, output, cache writes, cache reads, and IDs.
            usage = proto_fields(chat.get(4, b""), {2, 3, 4, 5, 7, 11})
            response_id = usage.get(11) or usage.get(7)
            if response_id and response_id in seen:
                continue
            if response_id:
                seen.add(response_id)
            label = chat.get(22) or chat.get(19) or chat.get(21)
            model = label.decode(errors="replace") if label else f"model {chat.get(3, '?')}"
            total.record(model, *(usage.get(k, 0) for k in (2, 3, 5, 4)), None)
    return total


def short(text, n):
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def fmt_tokens(n):
    if n < 1_000:
        return str(n)
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}K"


def fmt_hit_rate(usage):
    prompt = usage.prompt_tokens
    return f"{usage.cache_read / prompt:.1%}" if prompt else "—"


def fmt_cost(usage):
    if not usage.unpriced:
        return f"{usage.cost:,.2f}"
    if sum(usage.unpriced.values()) == sum(usage.models.values()):
        return "—"
    return f"{usage.cost:,.2f}+"


@dataclass
class Session:
    client: str
    id: str
    timestamp: str | None
    project: str
    prompt: str
    main: Usage
    sub: Usage = field(default_factory=Usage)

    @property
    def total(self):
        usage = Usage()
        usage.add(self.main)
        usage.add(self.sub)
        return usage


def claude_sessions(root, project, cutoff):
    sessions = []
    subagents = []  # (usage, ts, project, sid, agent_type, desc)
    if not root.is_dir():
        return sessions, subagents
    for proj in root.iterdir():
        if not proj.is_dir() or project not in proj.name:
            continue
        proj_name = proj.name.replace("-mnt-nvme2-jinpli-workspace-home-jinpli", "~")
        for main_file in proj.glob("*.jsonl"):
            sid = main_file.stem
            sub_dir = proj / sid
            files = [main_file] + list(sub_dir.rglob("agent-*.jsonl"))
            if max(f.stat().st_mtime for f in files) < cutoff:
                continue
            main_u, ts, prompt = read_transcript(main_file)
            sub_total = Usage()
            for sf in files[1:]:
                u, sts, _ = read_transcript(sf)
                meta_file = sf.with_suffix(".meta.json")
                meta = json.loads(meta_file.read_text()) if meta_file.exists() else {}
                agent_type = meta.get("agentType", "?")
                subagents.append((u, sts or ts, proj_name, sid, agent_type,
                                  meta.get("description", "")))
                sub_total.add(u)
            sessions.append(Session("claude", sid, ts, proj_name, prompt, main_u, sub_total))
    return sessions, subagents


def jsonl_sessions(client, paths, reader, project, cutoff):
    sessions = {}
    for path in sorted(paths):
        if path.stat().st_mtime < cutoff:
            continue
        usage, meta, prompt = reader(path)
        cwd = meta.get("cwd") or ""
        if not usage.models or project not in cwd:
            continue
        sid = meta.get("id") or path.stem
        if sid in sessions:
            sessions[sid].main.add(usage)
        else:
            sessions[sid] = Session(client, sid, meta.get("timestamp"), cwd, prompt, usage)
    return list(sessions.values())


def agy_sessions(root, project, cutoff):
    summaries = {}
    summary_path = root / "conversation_summaries.db"
    if summary_path.is_file():
        with contextlib.closing(sqlite3.connect(summary_path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            summaries = {
                sid: (modified, workspaces, preview)
                for sid, modified, workspaces, preview in db.execute(
                    "SELECT conversation_id, last_modified_time, workspace_uris, preview "
                    "FROM conversation_summaries"
                )
            }
    sessions = []
    for path in (root / "conversations").glob("*.db"):
        modified, workspaces, preview = summaries.get(path.stem, ("", "[]", ""))
        if modified:
            activity = datetime.datetime.fromisoformat(modified)
        else:
            activity = datetime.datetime.fromtimestamp(path.stat().st_mtime)
        cwd = ", ".join(unquote(urlparse(uri).path) for uri in json.loads(workspaces))
        if activity.timestamp() < cutoff or project not in cwd:
            continue
        usage = read_agy(path)
        if usage.models:
            sessions.append(Session("agy", path.stem, activity.isoformat(), cwd, preview, usage))
    return sessions


def main():
    home = pathlib.Path.home()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=float, default=7,
                    help="include sessions active in the last N days (default 7)")
    ap.add_argument("--project", default="", help="substring filter on project dir name")
    ap.add_argument("--top", type=int, default=15, help="rows per table (default 15)")
    ap.add_argument("--root", type=pathlib.Path, default=home / ".claude/projects",
                    help="Claude Code projects directory")
    ap.add_argument("--client", action="append", choices=("claude", "codex", "pi", "agy", "all"),
                    help="select transcript sources (repeat to combine, default claude)")
    args = ap.parse_args()

    clients = set(args.client or ["claude"])
    if "all" in clients:
        clients = {"claude", "codex", "pi", "agy"}
    cutoff = datetime.datetime.now().timestamp() - args.days * 86400
    sessions, subagents = [], []
    if "claude" in clients:
        sessions, subagents = claude_sessions(args.root, args.project, cutoff)
    if "codex" in clients:
        root = pathlib.Path(os.environ.get("CODEX_HOME") or home / ".codex")
        paths = (
            p for name in ("sessions", "archived_sessions")
            for p in (root / name).rglob("rollout-*.jsonl")
        )
        sessions.extend(jsonl_sessions("codex", paths, read_codex, args.project, cutoff))
    if "pi" in clients:
        root = pathlib.Path(os.environ.get("PI_CODING_AGENT_DIR") or home / ".pi/agent")
        paths = (root / "sessions").rglob("*.jsonl")
        sessions.extend(jsonl_sessions("pi", paths, read_pi, args.project, cutoff))
    if "agy" in clients:
        sessions.extend(agy_sessions(home / ".gemini/antigravity-cli", args.project, cutoff))

    summary = {client: Usage() for client in sorted(clients)}
    grand = Usage()
    counts = collections.Counter(s.client for s in sessions)
    rows = [(s, s.total) for s in sessions]
    for session, usage in rows:
        summary[session.client].add(usage)
        grand.add(usage)
    print(f"Last {args.days:g} days: {len(sessions)} sessions, {len(subagents)} Claude subagents")
    print(f"{'client':<7} {'sessions':>8} {'prompt':>8} {'cacheR':>8} {'cache hit':>9} {'est. USD':>10}")
    if len(summary) > 1:
        summary["total"] = grand
        counts["total"] = len(sessions)
    for client, usage in summary.items():
        print(f"{client:<7} {counts[client]:8} {fmt_tokens(usage.prompt_tokens):>8} "
              f"{fmt_tokens(usage.cache_read):>8} {fmt_hit_rate(usage):>9} {fmt_cost(usage):>10}")

    print("\n== Top sessions by cost")
    print(f"{'client':<7} {'$total':>8} {'$main':>8} {'$subs':>8} {'out':>6} {'cache hit':>9}  "
          f"{'date':<10} {'session':<8} project / preview")
    for session, usage in sorted(rows, key=lambda row: -row[1].cost)[:args.top]:
        project = session.project
        if project.startswith(f"{home}/"):
            project = "~" + project[len(str(home)):]
        print(f"{session.client:<7} {fmt_cost(usage):>8} {fmt_cost(session.main):>8} "
              f"{fmt_cost(session.sub):>8} {fmt_tokens(usage.output):>6} {fmt_hit_rate(usage):>9}  "
              f"{(session.timestamp or '')[:10]:<10} {session.id[:8]:<8} "
              f"{short(project, 40)} / {short(session.prompt, 50)}")

    if "claude" in clients:
        print("\n== Top Claude subagent runs by cost")
        print(f"{'$cost':>8} {'out':>6} {'cacheR':>7}  "
              f"{'date':<10} {'session':<8} {'type':<18} model / description")
        for u, ts, proj, sid, atype, desc in sorted(subagents, key=lambda s: -s[0].cost)[:args.top]:
            model = ",".join(m.replace("claude-", "") for m in u.models)
            print(f"{fmt_cost(u):>8} {fmt_tokens(u.output):>6} {fmt_tokens(u.cache_read):>7}  "
                  f"{(ts or '')[:10]:<10} {sid[:8]:<8} {short(atype, 18):<18} {model} / {short(desc, 50)}")

        print("\n== Claude subagent cost by type")
        print(f"{'$cost':>9} {'runs':>5} {'$/run':>7}  type")
        by_type = collections.defaultdict(Usage)
        sub_counts = collections.Counter()
        for usage, _, _, _, atype, _ in subagents:
            by_type[atype].add(usage)
            sub_counts[atype] += 1
        for atype, usage in sorted(by_type.items(), key=lambda kv: -kv[1].cost):
            count = sub_counts[atype]
            mean = f"{usage.cost / count:.2f}" if not usage.unpriced else "—"
            print(f"{fmt_cost(usage):>9} {count:5d} {mean:>7}  {atype}")

    if grand.unpriced:
        print(f"\nCost unavailable for {', '.join(sorted(grand.unpriced))}. "
              "A trailing + indicates a partial total.")


if __name__ == "__main__":
    main()
