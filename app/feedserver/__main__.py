"""`python -m feedserver`: the feed server on FEED_HOST:FEED_PORT (settings.py), as app/entrypoint.sh
starts it. The app goes to uvicorn by name, so uvicorn's loggers are set up before it's imported, as
the access-log filter in __init__.py needs."""

import uvicorn

from . import settings


def main() -> None:
    uvicorn.run("feedserver:app", host=settings.FEED_HOST, port=int(settings.FEED_PORT))


if __name__ == "__main__":
    main()
