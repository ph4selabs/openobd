"""Start the local OpenOBD console."""

import argparse
import fcntl
import os
from pathlib import Path
import signal
import subprocess
from threading import Thread

from .server import Server, State


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765, help="Loopback HTTP port (default: 8765)")
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get(
        "XDG_DATA_HOME") or Path.home()/".local/share")/"openobd")
    parser.add_argument("--browser", action="store_true", help="Open the workstation in the default browser")
    args = parser.parse_args()
    if args.port != 0 and not 1024 <= args.port <= 65535:
        parser.error("choose an unprivileged port (1024–65535), or 0 for an available port")
    os.umask(0o077)
    root = args.data_dir.expanduser().resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root/"instance.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, f"Another diagnostic process already owns {root}\n")
        state = State(root)
        try:
            with Server(args.port, state) as server:
                signal.signal(signal.SIGTERM, lambda *_: Thread(target=server.shutdown, daemon=True).start())
                print(f"OpenOBD: {server.origin}", flush=True)
                print(f"Local evidence: {state.store.path}", flush=True)
                if args.browser:
                    try:
                        subprocess.Popen(["xdg-open", server.origin], start_new_session=True)
                    except FileNotFoundError:
                        print("Open the loopback URL in a browser.")
                server.serve_forever(poll_interval=.2)
        except KeyboardInterrupt:
            pass
        finally:
            state.close()


if __name__ == "__main__":
    main()
