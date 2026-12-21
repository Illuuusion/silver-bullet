"""Native process admission and delegation to the networkless decoder."""

import os
import sys


def media_process_command(*command: str) -> tuple[str, ...]:
    if os.environ.get("SB_MEDIA_DECODER_SOCKET"):
        return (sys.executable, "-m", "app.infrastructure.media_decoder_client", *command)
    # Development native fixtures do not require a Docker service. The real
    # bootstrap always sets the socket and never falls back to this path.
    return command


def media_process_environment() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "HOME": "/tmp",
        "OMP_THREAD_LIMIT": "2",
        "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
        **(
            {"SB_MEDIA_DECODER_SOCKET": os.environ["SB_MEDIA_DECODER_SOCKET"]}
            if "SB_MEDIA_DECODER_SOCKET" in os.environ
            else {}
        ),
    }
