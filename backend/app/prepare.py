"""Prepare the bank documents: `python -m app.prepare`. Safe to run again."""

import asyncio

from app import db
from app.city.client import CityClient
from app.privacy import setup_logging
from app.rules.library import prepare_library


async def main() -> None:
    setup_logging()
    await db.open_pool()
    city = CityClient()
    try:
        print("documents still missing:", await prepare_library(city))
    finally:
        await city.close()
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
