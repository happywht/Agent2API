#!/usr/bin/env python3
"""Generate administrator dashboard summaries from read-only relay data."""

import collections
import json
import math
import os
import pathlib
import sqlite3
import time

Path = pathlib.Path
gateway = Path(os.environ.get("RELAY_GATEWAY_DATA", "/var/lib/docker/volumes/compute-relay_gateway-data/_data"))
agent = Path(os.environ.get("RELAY_AGENT_DATA", "/var/lib/docker/volumes/compute-relay_agent2api-data/_data"))
ops = Path(os.environ.get("RELAY_OPS_DIR", "/var/lib/relay-ops"))
output = Path(os.environ.get("RELAY_OUTPUT_DIR", "/var/lib/relay-pages/api/relay-ops"))
now = int(time.time())


def database(path):
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def optional_json(path, fallback):
    try:
        with path.open(encoding="utf-8") as source:
            return json.load(source)
    except (OSError, ValueError):
        return fallback


def make_health():
    data = optional_json(ops / "health.json", {})
    labels = {
        "zero-output-charge": "近 24 小时有零输出断开扣额",
        "stream-quality": "近 24 小时断开或慢响应偏多",
        "upstream": "近一小时上游异常偏多",
        "backup": "备份已超时",
        "cert": "证书临近到期",
        "disk": "磁盘空间不足",
        "expired": "有已过期的启用账号",
    }
    health = {key: data.get(key) for key in ("at", "backup_hours", "cert_hours")}
    health["alerts"] = [labels.get(code, "巡检异常 " + str(code)) for code in data.get("alerts", [])]
    if health["at"] and now - health["at"] > 900:
        health["alerts"].append("巡检延迟超过 15 分钟")
    return health


def make_probes(g):
    data = optional_json(ops / "probes.json", {})
    probes = []
    for key, result in data.items():
        try:
            channel_id = int(key)
        except (ValueError, TypeError):
            continue
        if not isinstance(result, dict):
            continue
        channel = g.execute("SELECT name, priority FROM channels WHERE id=?", (channel_id,)).fetchone()
        if not channel:
            continue
        model = result.get("model")
        priorities = g.execute(
            'SELECT MAX(priority) FROM abilities WHERE enabled=1 AND model=?', (model,)
        ).fetchone()
        highest = priorities[0] if priorities else None
        role = "" if highest is None else ("主" if channel["priority"] == highest else "备")
        probes.append(dict(
            id=channel_id, provider=channel["name"], role=role, model=model,
            **{name: result.get(name) for name in ("at", "result", "seconds", "failures")},
        ))
    return probes


def make_accounts(a):
    try:
        names = dict(a.execute(
            """SELECT json_extract(item.value, '$.id'), json_extract(item.value, '$.name')
               FROM kv, json_each(kv.value) AS item
               WHERE kv.key='customProviders' AND json_valid(kv.value)"""
        ))
    except sqlite3.OperationalError:
        names = {}
    accounts = {}
    sql = """SELECT provider,enabled,remaining,unlimited,code,last_success_at,error
             FROM accounts LEFT JOIN account_usage_records ON account_id=id"""
    for row in a.execute(sql):
        provider = row["provider"]
        info = accounts.setdefault(provider, dict(
            provider=names.get(provider, provider), total=0, enabled=0, expired=0,
            available=0, zero=0, unknown=0, low=None, high=None,
        ))
        info["total"] += 1
        info["expired"] += int("expired" in (row["code"] or ""))
        if not row["enabled"]:
            continue
        info["enabled"] += 1
        amount = row["remaining"]
        if row["error"] or (row["last_success_at"] or 0) < (now - 86400) * 1000:
            info["unknown"] += 1
        elif row["unlimited"]:
            info["available"] += 1
        elif amount is None:
            info["unknown"] += 1
        else:
            info["available" if amount > 0 else "zero"] += 1
            info["low"] = min(amount, info["low"]) if info["low"] is not None else amount
            info["high"] = max(amount, info["high"]) if info["high"] is not None else amount
    return list(accounts.values())


def request_errors():
    errors = {}
    start = now - 14 * 86400
    for path in (gateway / "logs").glob("*.log"):
        if path.stat().st_mtime < start:
            continue
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if not line.startswith("[GIN]") or "POST /v1/chat/completions" not in line:
                    continue
                parts = [part.strip() for part in line.split("|")]
                if len(parts) < 7 or parts[6].split("?")[0] != "POST /v1/chat/completions" or parts[3] == "200":
                    continue
                try:
                    errors[parts[2]] = int(time.mktime(time.strptime(parts[0][6:], "%Y/%m/%d - %H:%M:%S")))
                except ValueError:
                    continue
    return list(errors.values())


def request_rows(g):
    rows = []
    sql = """SELECT created_at,model_name,prompt_tokens,completion_tokens,quota,other,is_stream
             FROM logs WHERE type=2 AND created_at>=?"""
    for row in g.execute(sql, (now - 14 * 86400,)):
        try:
            extra = json.loads(row["other"] or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(extra, dict) or (extra.get("request_path") or "/v1/chat/completions").split("?")[0] != "/v1/chat/completions":
            continue
        state = extra.get("stream_status") or {}
        disconnected = state.get("end_reason") == "client_gone"
        success = not row["is_stream"] or state.get("status") == "ok"
        first = (extra.get("frt") or 0) / 1000
        prompt = row["prompt_tokens"] or 0
        completion = row["completion_tokens"] or 0
        rows.append((
            row["created_at"], row["model_name"], success, disconnected,
            first if success and first > 0 else None, prompt, completion,
            extra.get("cache_tokens") or 0,
            len((extra.get("admin_info") or {}).get("use_channel") or []) > 1,
            (row["quota"] or 0) if disconnected and completion == 0 else 0,
        ))
    return rows


def summary(rows, errors=0):
    latencies = sorted(row[4] for row in rows if row[4] is not None)

    def percentile(value):
        return round(latencies[math.ceil(len(latencies) * value) - 1], 2) if latencies else None

    def total(index):
        return sum(row[index] for row in rows)

    return dict(
        requests=len(rows) + errors, ok=total(2), disconnect=total(3), errors=errors,
        p50=percentile(.5), p95=percentile(.95),
        cache=round(total(7) * 100 / total(5), 2) if total(5) else None,
        tokens=total(5) + total(6), failover=total(8), charged=total(9),
        count=sum(row[9] > 0 for row in rows),
    )


def main():
    output.mkdir(parents=True, exist_ok=True)
    with database(gateway / "one-api.db") as g, database(agent / "agent2api.db") as a:
        health = make_health()
        probes = make_probes(g)
        accounts = make_accounts(a)
        errors = request_errors()
        rows = request_rows(g)
        for days in (1, 7, 14):
            low = now - days * 86400
            selected = [row for row in rows if row[0] >= low]
            failures = [stamp for stamp in errors if stamp >= low]
            groups = collections.defaultdict(list)
            for row in selected:
                groups[row[1]].append(row)
            models = [dict(model=key, **summary(group)) for key, group in
                      sorted(groups.items(), key=lambda pair: -len(pair[1]))]
            trend = []
            step = 3600 if days == 1 else 86400
            for begin in range(low, now, step):
                trend.append(dict(
                    label=time.strftime("%H:%M" if days == 1 else "%m/%d", time.localtime(begin)),
                    **summary([row for row in selected if begin <= row[0] < begin + step],
                              sum(begin <= stamp < begin + step for stamp in failures)),
                ))
            result = dict(at=now, days=days, summary=summary(selected, len(failures)),
                          trend=trend, models=models, accounts=accounts, probes=probes, health=health)
            temp = output / (str(days) + ".tmp")
            temp.write_text(json.dumps(result, ensure_ascii=False, allow_nan=False), encoding="utf-8")
            if os.name != "nt":
                temp.chmod(0o640)
            temp.replace(output / (str(days) + ".json"))
            print(days, result["summary"])


if __name__ == "__main__":
    main()
