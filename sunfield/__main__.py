"""Start Uvicorn without logging raw access URLs or exception details."""

import json
import logging
import os

import uvicorn

from .api import create_app


class SafeFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        if record.name == "sunfield.api":
            return record.getMessage()
        # Server and driver messages may include user input or bound values.
        return json.dumps({"event": "server", "level": record.levelname})


def main() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(SafeFormatter())
    logging.basicConfig(handlers=[handler], level=logging.INFO, force=True)
    try:
        uvicorn.run(
            create_app(),
            host="0.0.0.0",
            port=int(os.getenv("PORT", "8000")),
            access_log=False,
            log_config=None,
        )
    except Exception:  # noqa: BLE001 - keep startup failures free of credentials
        logging.getLogger("sunfield.api").error(json.dumps({"event": "startup_failed"}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
