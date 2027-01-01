"""外部只支持 stdio MCP 客户端的轻量转发桥（开发态或独立 Python 环境）。"""

from __future__ import annotations

import argparse
import json
import os
import sys

import requests


def run_stdio_bridge(*, url: str, token: str, timeout: float = 130.0) -> int:
    """从 stdin 逐行读取 JSON-RPC 2.0 请求转发到本地 MCP HTTP 服务，仅把响应写到 stdout。"""
    session = requests.Session()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            resp = session.post(url, data=line.encode("utf-8"), headers=headers, timeout=timeout)
        except Exception as exc:
            sys.stderr.write(f"[aalc-mcp-stdio] 请求本地 MCP 服务失败: {exc}\n")
            sys.stderr.flush()
            continue
        if resp.status_code == 202 or not resp.content:
            continue
        try:
            parsed = resp.json()
            sys.stdout.write(json.dumps(parsed, ensure_ascii=False) + "\n")
            sys.stdout.flush()
        except Exception as exc:
            sys.stderr.write(f"[aalc-mcp-stdio] 解析响应失败 (status={resp.status_code}): {exc}\n")
            sys.stderr.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AALC Angela stdio-to-HTTP MCP bridge")
    parser.add_argument("--url", required=True, help="Local AALC MCP HTTP endpoint")
    parser.add_argument("--token-env", default="AALC_MCP_TOKEN", help="Env var holding Bearer token")
    args = parser.parse_args(argv)
    token = os.environ.get(args.token_env, "").strip()
    if not token:
        sys.stderr.write(f"[aalc-mcp-stdio] 缺少环境变量 {args.token_env}\n")
        return 2
    return run_stdio_bridge(url=args.url, token=token)


if __name__ == "__main__":
    raise SystemExit(main())
