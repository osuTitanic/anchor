
from app.common.config import config_instance as config
from typing import Any, Iterable
from chio import PacketType

def is_ignored_message(content: str) -> bool:
    """Check if a message matches any configured ignored message prefix."""
    return any(
        content.startswith(prefix)
        for prefix in config.IGNORED_MESSAGE_PREFIXES
        if prefix
    )

def enqueue_packet_cached(clients: Iterable[Any], packet: PacketType, *args) -> None:
    """Encode one packet per BanchoIO version and enqueue it to all clients."""
    data_cache = {}

    for client in clients:
        enqueue = getattr(client, "enqueue", None)

        if enqueue is None:
            # We can't enqueue to this client
            continue

        data = data_cache.get(client.io.version)

        if data is None:
            data = client.io.write_packet_to_bytes(packet, *args)
            data_cache[client.io.version] = data

        enqueue(data)
