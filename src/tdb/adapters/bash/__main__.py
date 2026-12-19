"""python -m tdb.adapters.bash — run the Bash DAP adapter on stdio."""

import asyncio

from tdb.adapters.bash.server import BashDapServer
from tdb.adapters.stdio import open_stdio


async def main() -> None:
    reader, writer = await open_stdio()
    await BashDapServer(reader, writer).run()


if __name__ == "__main__":
    asyncio.run(main())
