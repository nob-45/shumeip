#!/usr/bin/env python3
"""Store 豆包 credentials in ``config/doubao.json`` (no daily ``export``).

    # write / update both values
    ./.venv/bin/python tools/doubao_creds.py --app-id 123456 --token AbC...

    # keep the token out of the shell history
    ./.venv/bin/python tools/doubao_creds.py --app-id 123456 --token-stdin < /tmp/tok

    # show what the assistant would load (masked)
    ./.venv/bin/python tools/doubao_creds.py --show

The file is written with mode 0600 and is read by
``assistant.doubao.DoubaoConfig.from_env()`` whenever the matching
``DOUBAO_*`` environment variable is unset — real environment variables always
win.  ``--path`` writes somewhere else (``DOUBAO_CONFIG`` can point at it).

Exit codes: 0 = saved/printed, 1 = nothing to do / bad input.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from assistant.doubao import (PROJECT_ROOT, DoubaoConfig,          # noqa: E402
                              DoubaoConfigError, mask_token)

DEFAULT_PATH = PROJECT_ROOT / "config" / "doubao.json"


def load(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        print(f"  ✗ 读取 {path} 失败: {exc}", flush=True)
        return {}
    return {str(k): str(v or "") for k, v in (data or {}).items()
            if isinstance(v, (str, int, float))}


def save(path: Path, data: dict[str, str]) -> None:
    """Write the JSON atomically with mode 0600 (it holds a secret)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def show(dcfg: DoubaoConfig, path: Path) -> int:
    print(f"  凭据文件: {path}（{'存在' if path.exists() else '不存在'}）",
          flush=True)
    mode = oct(path.stat().st_mode & 0o777) if path.exists() else "-"
    print(f"  权限    : {mode}（期望 0o600）", flush=True)
    print(f"  app_id  : {dcfg.app_id or '（空）'}", flush=True)
    print(f"  token   : {mask_token(dcfg.access_token) or '（空）'}", flush=True)
    print(f"  secret  : {mask_token(dcfg.secret_key) or '（空，可留空）'}",
          flush=True)
    print(f"  configured = {dcfg.configured}"
          f"（False 时 --online 回退本地引擎）", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="保存豆包 APP_ID / Access Token")
    ap.add_argument("--app-id", default="", help="控制台里的 App ID")
    ap.add_argument("--token", default="", help="Access Token")
    ap.add_argument("--token-stdin", action="store_true",
                    help="从标准输入读取 token（避免留在 shell 历史里）")
    ap.add_argument("--secret-key", default="", help="Secret Key（可选，本实现不用）")
    ap.add_argument("--path", default=str(DEFAULT_PATH),
                    help=f"凭据文件路径（默认 {DEFAULT_PATH}）")
    ap.add_argument("--show", action="store_true", help="只显示当前生效的凭据（打码）")
    args = ap.parse_args()

    path = Path(args.path).expanduser()
    if args.show:
        try:
            return show(DoubaoConfig.from_env(), path)
        except DoubaoConfigError as exc:
            print(f"  ✗ {exc}", flush=True)
            return 1

    token = args.token
    if args.token_stdin:
        token = sys.stdin.readline().strip()
    data = load(path)
    changed = False
    for key, value in (("app_id", args.app_id),
                       ("access_token", token),
                       ("secret_key", args.secret_key)):
        if value:
            data[key] = value
            changed = True
    if not changed:
        print("  ⚠ 没有提供任何值；用法：\n"
              "    ./.venv/bin/python tools/doubao_creds.py "
              "--app-id 你的APPID --token 你的TOKEN", flush=True)
        return 1
    missing = [k for k in ("app_id", "access_token") if not data.get(k)]
    save(path, data)
    print(f"  ✅ 已写入 {path}（权限 0600）", flush=True)
    print(f"     app_id={data.get('app_id') or '（空）'} "
          f"token={mask_token(data.get('access_token', '')) or '（空）'}",
          flush=True)
    if missing:
        print(f"  ⚠ 还缺 {', '.join(missing)}；补齐后 --online 才会启用云端",
              flush=True)
        return 1
    print("  现在直接 ./tools/run.sh --online --wake 即可，无需 export。",
          flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
