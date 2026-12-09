"""Convertarr v10 Phase 1 entry point: tray + web UI + encoder supervisor in one process.

Run from C:\\EncodeAutomation\\v10\\ (see INSTALL-v10-phase1.txt):
  python -m convertarr_app --install-dir C:\\EncodeAutomation

Flags:
  --no-tray        run headless (server + supervisor only)
  --no-encoder     do not auto-start the encoder (testing)
  --port N         override the Config port (default 6969)
"""
from __future__ import annotations

import argparse
import sys
import threading
import webbrowser
from pathlib import Path

from .icon import write_icons
from .resources import default_install_dir
from .server import ConvertarrApp, serve
from .supervisor import EncoderSupervisor


def _open_browser(port: int) -> None:
    try:
        webbrowser.open(f"http://127.0.0.1:{port}/")
    except Exception:
        pass


def generate_admin_recovery_code(app: ConvertarrApp) -> str:
    """Tray "Reset admin password": mint a one-time recovery code.

    The code is shown only on this PC's screen (tray dialog);
    only its hash is stored, it expires in 15 minutes, and the
    generation is written to app-actions (never the code).
    """
    code = app.auth.generate_recovery_code()
    app.actions.log_action(
        "Admin recovery code generated from the tray menu "
        "(single use, expires in 15 minutes).")
    return code


def _show_recovery_code(code: str) -> None:
    text = ("Convertarr admin password recovery\n\n"
            f"Recovery code: {code}\n\n"
            "On the sign-in page choose \"Forgot your password?\", "
            "enter this code with your admin username and a new "
            "password. The code works once and expires in 15 "
            "minutes. Anyone with this code can reset the admin "
            "password — keep it on this screen only.")
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                0, text, "Convertarr — Reset admin password", 0x40)
            return
        except Exception:
            pass
    print(text)


def run_tray(app: ConvertarrApp, port: int, on_shutdown) -> bool:
    """Returns True if the tray ran (blocking). False if pystray is unavailable."""
    try:
        import pystray
        from PIL import Image
    except Exception:
        return False
    png_path, _ico = write_icons(app.v10_dir)
    image = Image.open(png_path)

    def _shutdown(icon, _item):
        # Patch 6: same clean stop + action log as the web UI's
        # Config → Restart/Shutdown (encoder tree stopped, then exit).
        app.power_action("shutdown-convertarr")
        icon.stop()
        on_shutdown()

    def _restart(icon, _item):
        app.power_action("restart-convertarr")
        icon.stop()

    def _reset_admin_password(icon, _item):
        _show_recovery_code(generate_admin_recovery_code(app))

    menu = pystray.Menu(
        pystray.MenuItem("Open Web Interface", lambda icon, item: _open_browser(port), default=True),
        pystray.MenuItem("Open Diagnostic Mode", lambda icon, item: app.supervisor.open_diagnostic()),
        pystray.MenuItem("Reset admin password", _reset_admin_password),
        pystray.MenuItem("Restart Convertarr", _restart),
        pystray.MenuItem("Shut Down Convertarr", _shutdown),
    )
    icon = pystray.Icon("Convertarr", image, "Convertarr", menu)
    icon.run()
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="convertarr_app")
    parser.add_argument("--install-dir", default=str(default_install_dir()),
                        help="Folder holding Encode-Automation.ps1 / config.json "
                             "(default: parent of the v10 folder / exe folder)")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--no-tray", action="store_true")
    parser.add_argument("--no-encoder", action="store_true")
    parser.add_argument("--encoder-command", default=None,
                        help="Testing only: command used instead of the PowerShell encoder")
    parser.add_argument("--open", action="store_true",
                        help="Open the web interface: if Convertarr is already running, "
                             "just open the browser; otherwise start everything, then open it")
    args = parser.parse_args(argv)

    install_dir = Path(args.install_dir)

    if args.open:
        import socket, webbrowser
        probe_port = args.port or 6969
        # If the configured port differs, the probe below still covers the default;
        # a running instance on a custom port is detected via the app config read.
        try:
            probe_app = ConvertarrApp(install_dir, supervisor=None)
            probe_port = args.port or int(probe_app.appearance().get("port") or 6969)
        except Exception:
            pass
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", probe_port)) == 0:
                webbrowser.open(f"http://127.0.0.1:{probe_port}/")
                return 0
    supervisor = None
    if args.encoder_command:
        supervisor = EncoderSupervisor(install_dir, command_override=args.encoder_command.split())
    app = ConvertarrApp(install_dir, supervisor=supervisor)
    write_icons(app.v10_dir)
    port = args.port or int(app.appearance().get("port") or 6969)

    httpd = serve(app, host=args.host, port=port)
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    print(f"Convertarr v10 Phase 1: web UI on http://127.0.0.1:{port}/ (install dir {install_dir})")
    if args.open:
        import webbrowser
        webbrowser.open(f"http://127.0.0.1:{port}/")

    if not args.no_encoder:
        result = app.supervisor.start()
        print(result["message"])

    def shutdown() -> None:
        app.supervisor.stop()
        httpd.shutdown()

    if not args.no_tray and sys.platform == "win32":
        if run_tray(app, port, shutdown):
            return 0
        print("Tray unavailable (pystray/Pillow missing) — running headless. "
              "Install with: pip install pystray Pillow")
    try:
        server_thread.join()
    except KeyboardInterrupt:
        shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
