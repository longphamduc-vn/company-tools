"""Entry point for Mail Rule Studio local web app.

Defaults to REAL mode (Outlook Classic COM + clean `data/` directory) on Windows.
Pass `--demo` to run in isolated Sandbox Demo mode (`data_sandbox/`).
"""

from __future__ import annotations

import argparse
import secrets
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

import uvicorn

from mail_rule_studio.api.app import create_app


def _find_free_port(host: str, preferred: int) -> int:
    for port in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def main() -> None:
    parser = argparse.ArgumentParser(description="Mail Rule Studio — Local Tree-as-Rule Email & PST Manager")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Preferred port (default: 8765)")
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Run in isolated Sandbox Demo mode with sample emails & virtual PSTs (data_sandbox/)",
    )
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser tab")
    parser.add_argument("--no-token", action="store_true", help="Disable local session token guard")
    parser.add_argument("--data-dir", type=str, default="", help="Custom directory for real YAML configs & audit.db")
    args = parser.parse_args()

    # Real Outlook Classic mode is default on Windows; --demo (or non-Windows) runs isolated Sandbox
    mode = "demo" if (args.demo or sys.platform != "win32") else "real"

    port = _find_free_port(args.host, args.port)
    token = None if args.no_token else secrets.token_urlsafe(24)
    project_root = Path(__file__).resolve().parent
    data_dir = Path(args.data_dir) if args.data_dir else (project_root / "data")
    sandbox_dir = project_root / "data_sandbox"

    app = create_app(
        data_dir=data_dir,
        sandbox_data_dir=sandbox_dir,
        web_dir=project_root / "web",
        samples_dir=project_root / "samples",
        auth_token=token,
        mode=mode,
    )

    url = f"http://{args.host}:{port}/" + (f"?token={token}" if token else "")
    active_dir = sandbox_dir if mode == "demo" else data_dir
    print("=" * 72)
    print("  Mail Rule Studio — Local Tree-as-Rule & PST Store Manager")
    print(f"  Mode: {'DEMO / SANDBOX (Sample Data)' if mode == 'demo' else 'REAL / OUTLOOK CLASSIC (Clean User Data)'}")
    print(f"  URL:  {url}")
    print(f"  Data: {active_dir}")
    print("  Press Ctrl+C to stop.")
    print("=" * 72)

    if not args.no_browser:
        def _open() -> None:
            time.sleep(0.9)
            webbrowser.open(url)

        threading.Thread(target=_open, daemon=True).start()

    uvicorn.run(app, host=args.host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
