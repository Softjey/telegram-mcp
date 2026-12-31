"""python -m telegram_mcp.multiuser [serve | invite [DAYS] | copy OLD_URL NEW_URL]"""

import asyncio
import os
import sys
import time

USAGE = __doc__


async def _invite(days: float) -> None:
    from telegram_mcp.multiuser import vault
    from telegram_mcp.multiuser.store import Invite, open_store

    store = open_store(os.getenv("DATABASE_URL", "sqlite:///data/telegram-mcp.db"))
    code = vault.new_token()
    await store.add(Invite(vault.fingerprint(code), time.time() + days * 86400))
    await store.close()
    print(code)


async def _copy(old: str, new: str) -> None:
    from telegram_mcp.multiuser.store import copy_store, open_store

    source, target = open_store(old), open_store(new)
    print(f"{await copy_store(source, target)} records copied")
    await source.close()
    await target.close()


def main(args: list[str]) -> None:
    match args:
        case [] | ["serve"]:
            from telegram_mcp.multiuser.app import serve

            asyncio.run(serve())
        case ["invite"]:
            asyncio.run(_invite(7))
        case ["invite", days]:
            asyncio.run(_invite(float(days)))
        case ["copy", old, new]:
            asyncio.run(_copy(old, new))
        case _:
            raise SystemExit(USAGE)


if __name__ == "__main__":
    main(sys.argv[1:])
