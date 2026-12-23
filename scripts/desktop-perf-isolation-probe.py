#!/usr/bin/env python3
"""One-shot probe: launch the desktop SUT once and report whether isolation held.

Isolation *logic* is unit-tested; "does it hold on this machine" can only be measured.
真实跑一次是 P0 的验收动作 —— 判定通过但机器上漏写，等于没做。

    uv run python scripts/desktop-perf-isolation-probe.py ^
        --executable <repo>/apps/sime-desktop/node_modules/electron/dist/electron.exe ^
        --app-path <repo>/apps/sime-desktop ^
        --temp-root <scratch>/iso-probe ^
        --agent-url http://127.0.0.1:59999

``--agent-url`` 指向一个不存在的端口，阻止壳 spawn 本地 runtime：探测只关心目录落点，
顺便验证 ``SIACT_DESKTOP_AGENT_URL`` 那条通道可用。

退出码：0 隔离成立；3 隔离未成立（InvalidCallError 语义）；2 启动失败。
"""

from __future__ import annotations

import argparse
import json
import sys

from agent_eval.benchmark.desktop_perf.runner import LaunchSpec, probe_launch


def main() -> int:
    parser = argparse.ArgumentParser(description="Desktop SUT isolation probe")
    parser.add_argument("--executable", required=True, help="electron.exe or packaged exe")
    parser.add_argument("--temp-root", required=True, help="scratch root for the isolated dirs")
    parser.add_argument("--app-path", default=None, help="dev mode: the Electron app directory")
    parser.add_argument("--app-name", default="si-octo")
    parser.add_argument(
        "--protected-paths-file",
        default=None,
        help="real paths.json that must stay untouched (default: ~/.siact/paths.json)",
    )
    parser.add_argument("--agent-url", default=None, help="external agent endpoint (skip spawn)")
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--json", action="store_true", help="dump the full report as JSON")
    args = parser.parse_args()

    overrides = {"SIACT_DESKTOP_AGENT_URL": args.agent_url} if args.agent_url else {}
    spec = LaunchSpec(
        executable=args.executable,
        temp_root=args.temp_root,
        app_path=args.app_path,
        app_name=args.app_name,
        protected_paths_file=args.protected_paths_file,
        env_overrides=overrides,
        timeout_s=args.timeout,
    )
    try:
        result = probe_launch(spec)
    except OSError as exc:
        print(f"launch failed: {exc}", file=sys.stderr)
        return 2

    payload = result.model_dump()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if result.ok else 3

    print(f"ok={result.ok} pid={result.pid}")
    print(f"log={result.log_path}")
    for item in payload["report"]["assertions"]:
        mark = "PASS" if item["passed"] else "FAIL"
        detail = f" — {item['detail']}" if item["detail"] else ""
        print(f"  [{mark}] {item['id']} {item['name']}{detail}")
    print(f"  observed_changes={len(payload['report']['observed_changes'])} (noise only)")
    return 0 if result.ok else 3


if __name__ == "__main__":
    sys.exit(main())
