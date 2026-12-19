"""python -m tdb.adapters.perl — run the Perl DAP adapter on stdio."""

import asyncio

from tdb.adapters.perl.server import PerlDapServer
from tdb.adapters.stdio import open_stdio


async def main() -> None:
    reader, writer = await open_stdio()
    await PerlDapServer(reader, writer).run()


if __name__ == "__main__":
    asyncio.run(main())
