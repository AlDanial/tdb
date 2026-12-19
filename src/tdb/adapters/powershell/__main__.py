"""python -m tdb.adapters.powershell — run the PowerShell DAP proxy on stdio."""

import asyncio

from tdb.adapters.powershell.server import PowerShellDapServer
from tdb.adapters.stdio import open_stdio


async def main() -> None:
    reader, writer = await open_stdio()
    await PowerShellDapServer(reader, writer).run()


if __name__ == "__main__":
    asyncio.run(main())
