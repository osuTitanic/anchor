
from app.common.database.repositories import wrapper, messages
from app.objects.channel import Channel, MultiplayerChannel
from app.clients.osu import OsuClient
from app.common import officer
from app import session

from chio import PacketType, Message
from typing import Callable

def register(packet: PacketType) -> Callable:
    def wrapper(func) -> Callable:
        session.osu_handlers[packet] = func
        return func
    return wrapper

@wrapper.exception_wrapper()
def resolve_channel(channel_name: str, client: OsuClient) -> Channel | None:
    if channel_name == '#spectator':
        # Select spectator chat
        return (
            client.spectating.spectator_chat
            if client.spectating else
               client.spectator_chat
        )

    elif channel_name == '#multiplayer':
        # Select multiplayer chat
        return client.match.chat

    # Resolve channel by name
    if not (channel := session.channels.by_name(channel_name)):
        return

    is_multiplayer = type(channel) is MultiplayerChannel

    if not is_multiplayer:
        return channel

    if not channel_name.startswith('#multi_'):
        return channel

    if client.id in channel.match.referee_players:
        # Only referee players should ever be able
        # to use #multi_<id> channels
        # Otherwise force them to use #multiplayer
        return channel

    client.enqueue_channel_revoked(channel_name)

    # Check if client is in match
    if client.match is not channel.match:
        return

    # Force player to join #multiplayer instead
    client.enqueue_channel_join_success('#multiplayer')

@register(PacketType.OsuChannelJoin)
def handle_channel_join(client: OsuClient, channel_name: str):
    client_channels = (
        '#userlog',
        '#highlight'
    )

    if channel_name in client_channels:
        client.enqueue_channel_join_success(channel_name)
        return

    if not (channel := resolve_channel(channel_name, client)):
        client.enqueue_channel_revoked(channel_name)
        return

    channel.add(client)

@register(PacketType.OsuChannelLeave)
def channel_leave(client: OsuClient, channel_name: str, kick: bool = False):
    if not (channel := resolve_channel(channel_name, client)):
        client.enqueue_channel_revoked(channel_name)
        return

    if kick:
        client.enqueue_channel_revoked(channel_name)

    channel.remove(client)

@register(PacketType.OsuMessage)
def send_message(client: OsuClient, message: Message):
    client_channels = (
        '#userlog',
        '#highlight'
    )

    if message.target in client_channels:
        return

    if not (channel := resolve_channel(message.target, client)):
        client.enqueue_channel_revoked(message.target)
        return

    if message.content.startswith('/me'):
        message.content = f'\x01ACTION{message.content.removeprefix("/me")}\x01'

    channel.send_message(client, message.content.strip())

@register(PacketType.OsuPrivateMessage)
def send_private_message(sender: OsuClient, message: Message):
    if message.target == 'peppy':
        # This could be an internal osu! anti-cheat message
        officer.call(f'{sender.name} tried to message peppy: "{message.content}"')
        return

    if not (target := session.players.by_name(message.target)):
        sender.enqueue_channel_revoked(message.target)
        return

    if target.id == sender.id:
        return

    if sender.id in target.blocked:
        sender.logger.info('Failed to send private message: Sender was blocked by target')
        sender.enqueue_packet(PacketType.BanchoUserDmsBlocked, target.name)
        return

    if target.id in sender.blocked:
        sender.logger.info('Failed to send private message: Target was blocked by sender')
        sender.enqueue_packet(PacketType.BanchoUserDmsBlocked, target.name)
        return

    if sender.silenced:
        sender.logger.warning('Failed to send private message: Sender was silenced')
        return

    if target.silenced:
        sender.logger.info('Failed to send private message: Target was silenced')
        sender.enqueue_packet(PacketType.BanchoTargetIsSilenced, target.name)
        return

    if target.friendonly_dms and sender.id not in target.friends:
        sender.logger.info('Failed to send private message: Target only accepts DMs from friends')
        sender.enqueue_packet(PacketType.BanchoUserDmsBlocked, target.name)
        return

    if not sender.is_bot and not sender.message_limiter.allow():
        sender.silence(60, 'Chat spamming')
        return

    parsed_message = message.content.strip()
    has_command_prefix = parsed_message.startswith('!')

    if has_command_prefix or target is session.banchobot:
        return session.tasks.do_later(
            session.banchobot.process_and_send_response,
            parsed_message, sender, target, priority=3
        )

    # Apply chat filters to the message
    message.content, timeout = session.filters.apply(message.content)

    if timeout is not None:
        sender.silence(timeout, 'Inappropriate discussion in private messages')
        officer.call(f"Message: {message.content}")
        return False

    if len(message.content) > 512:
        # Limit message size
        message.content = message.content[:497] + '... (truncated)'

    if message.content.startswith('betasharp-join-v1 '):
        # Hide this message sent automatically by Digital Client
        if client := session.players.by_id_osu(target.id):
            client.enqueue_message(message.content, sender, sender.name)
        return

    sender.logger.info(
        f'[PM -> {target.name}]: {message.content}'
    )

    # Enqueue to irc & osu!
    recipients = [
        session.players.by_id_osu(target.id),
        *session.players.by_id_irc_all(target.id)
    ]

    for recipient in recipients:
        if not recipient:
            continue

        recipient.enqueue_message(
            message.content,
            sender,
            sender.name
        )

    # If the target supports the /osu-markasread.php endpoint,
    # we mark the message as unread in the database, since
    # we want to wait until the target actually reads it
    is_read = False if target.supports_markasread else True

    session.tasks.do_later(
        messages.create_private,
        sender.id,
        target.id,
        message.content[:512],
        is_read,
        priority=4
    )

    if target.away_message:
        sender.enqueue_away_message(target)

@register(PacketType.OsuSetIrcAwayMessage)
def away_message(client: OsuClient, message: Message):
    if client.away_message is None and message.content == "":
        return

    if message.content != "":
        client.logger.info(f'Player was marked as being away: {message.content}')
        client.away_message = message.content
        client.enqueue_message(
            f'You have been marked as away: {message.content}',
            session.banchobot,
            session.banchobot.name
        )
        return

    client.logger.info('Player is no longer marked as being away.')
    client.away_message = None
    client.enqueue_message(
        'You are no longer marked as being away',
        session.banchobot,
        session.banchobot.name
    )
