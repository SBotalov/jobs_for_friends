"""Starts the website with two doors.

- Port 8000 is for the owner, on this server or through an SSH tunnel. It asks for no password and shows the Admin tab.
- The Unix socket is for the proxy that brings visitors from the internet. `app/web/access.py` guards it. Without a
  password in .env the socket isn't opened at all.
"""

import logging
import socket
from pathlib import Path

import uvicorn

from app.core.config import settings

SOCKET = Path("/socket/web.sock")
log = logging.getLogger("uvicorn.error")


def main() -> None:
    local = socket.socket()
    local.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    local.bind(("0.0.0.0", 8000))  # inside the container; compose.yaml publishes it on 127.0.0.1 only
    doors = [local]
    if settings().is_public:
        public = socket.socket(socket.AF_UNIX)
        SOCKET.unlink(missing_ok=True)
        public.bind(str(SOCKET))
        SOCKET.chmod(0o666)  # the proxy runs as another user; the folder is inside the owner's private home
        doors.append(public)
    # The proxy keeps idle connections for 90 seconds. Closing them first would lose a request now and then.
    config = uvicorn.Config("app.main:app", proxy_headers=False, timeout_keep_alive=120)
    uvicorn.Server(config).run(sockets=doors)


if __name__ == "__main__":
    main()
