"""Short retries for idempotent reads while the watcher reconnects."""

import asyncio


async def read_messages(client, item):
    delays = iter((1, 2, 4, 8))
    while True:
        try:
            values = await client.get_messages(item.source, ids=list(item.message_ids))
        except (ConnectionError, asyncio.IncompleteReadError):
            delay = next(delays, None)
            if delay is None:
                raise
            await asyncio.sleep(delay)
        else:
            return list(values) if isinstance(values, (list, tuple)) else [values]
