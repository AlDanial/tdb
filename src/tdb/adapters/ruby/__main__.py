"""python -m tdb.adapters.ruby — run the Ruby DAP proxy on stdio."""

import asyncio

from tdb.adapters.ruby.server import RubyDapServer
from tdb.adapters.stdio import open_stdio


async def main() -> None:
    reader, writer = await open_stdio()
    await RubyDapServer(reader, writer).run()


if __name__ == "__main__":
    asyncio.run(main())
