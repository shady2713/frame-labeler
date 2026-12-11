import socket

import uvicorn

from frame_labeler.api.app import create_app
from frame_labeler.config import Config


def main() -> int:
    config = Config.from_env()

    def request_shutdown() -> None:
        server.should_exit = True

    app = create_app(config, request_shutdown=request_shutdown)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=config.host,
            port=config.port,
            workers=1,
            lifespan="on",
            proxy_headers=False,
            timeout_graceful_shutdown=10,
        )
    )
    if config.host == "::":
        # Keep the launcher IPv4 loopback probe reachable for the IPv6 wildcard.
        with socket.create_server(
            ("::", config.port), family=socket.AF_INET6, dualstack_ipv6=True
        ) as listener:
            server.run(sockets=[listener])
    else:
        server.run()
    return 0 if server.started else 1


if __name__ == "__main__":
    raise SystemExit(main())
