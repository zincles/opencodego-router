"""启动入口：python main.py"""
from __future__ import annotations

from lib import config
from lib.web import create_app


def main() -> None:
    app = create_app()
    print(f"OpenCode GO Router listening on http://{config.LISTEN_HOST}:{config.LISTEN_PORT}")
    print(f"  upstream : {config.UPSTREAM}")
    print(f"  strategy : {config.DEFAULT_STRATEGY}")
    print(f"  admin    : http://{config.LISTEN_HOST}:{config.LISTEN_PORT}/admin "
          f"({'local-only' if not config.ADMIN_TOKEN else 'token-protected'})")
    app.run(host=config.LISTEN_HOST, port=config.LISTEN_PORT, threaded=True)


if __name__ == "__main__":
    main()