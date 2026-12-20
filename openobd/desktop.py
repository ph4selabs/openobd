"""Open the installed workstation in a dedicated Linux desktop window."""

import argparse
from http.client import HTTPConnection, HTTPException
import os
from pathlib import Path
import shutil
import subprocess
import time


APP_ID = "openobd"
SERVICE = f"{APP_ID}.service"
HOST = "127.0.0.1"
PORT = 8765
ORIGIN = f"http://{HOST}:{PORT}"


def wait_for_workstation():
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        connection = HTTPConnection(HOST, PORT, timeout=.5)
        try:
            connection.request("GET", "/")
            response = connection.getresponse()
        except (OSError, HTTPException):
            time.sleep(.15)
        else:
            if not response.getheader("Server", "").startswith("OpenOBD "):
                raise RuntimeError(f"{ORIGIN} is in use by another application")
            if response.status == 200:
                return
            raise RuntimeError(f"The recorder returned HTTP {response.status}")
        finally:
            connection.close()
    raise TimeoutError(f"The recorder did not respond at {ORIGIN}")


def display_platform():
    display = os.environ.get("WAYLAND_DISPLAY")
    if display:
        socket = Path(display)
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        if (socket.is_absolute() or runtime) and (Path(runtime or "/") / socket).is_socket():
            return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--headless", action="store_true", help="Start the background recorder without opening a window")
    args = parser.parse_args()
    os.umask(0o077)
    chromium = None
    platform = None
    if not args.headless:
        chromium = shutil.which("chromium") or shutil.which("chromium-browser")
        if not chromium:
            parser.exit(1, "Chromium is required to open the desktop window. Use --headless to start only the recorder.\n")
        platform = display_platform()
        if not platform:
            parser.exit(1, "No graphical session is available. Use --headless from SSH.\n")
    try:
        subprocess.run(["systemctl", "--user", "start", SERVICE], check=True, timeout=15)
        wait_for_workstation()
        if args.headless:
            print(f"OpenOBD recorder: {ORIGIN}")
            return
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home()/".local/state")
        profile = state/APP_ID/"desktop-profile"
        profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.execv(chromium, [chromium, f"--app={ORIGIN}", f"--class={APP_ID}", f"--ozone-platform={platform}",
                            f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                            "--disable-background-mode"])
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"OpenOBD: {error}\n")


if __name__ == "__main__":
    main()
