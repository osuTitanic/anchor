
from twisted.words.protocols import irc
from app.handlers.irc.decorators import *
from app.helpers import is_ignored_message
from app.common.database import messages
from app.clients.irc import IrcClient
from app.common import officer
from app import session

@register("LIST")
@ensure_authenticated
def handle_list_command(
    client: IrcClient,
    prefix: str,
    *args
) -> None:
    client.enqueue_command(
        irc.RPL_LISTSTART,
        "Channels :Users Name"
    )

    for channel in session.channels.values():
        if channel.public and channel.can_read(client):
            client.enqueue_command(
                irc.RPL_LIST,
                channel.name,
                f"{channel.user_count}",
                f":{channel.topic}"
            )

    client.enqueue_command(
        irc.RPL_LISTEND,
        ":End of /LIST"
    )

@register("TOPIC")
@ensure_authenticated
def handle_topic_command(
    client: IrcClient,
    prefix: str,
    channel_name: str = None,
    *args
) -> None:
    if not channel_name:
        client.enqueue_command(irc.ERR_NEEDMOREPARAMS, "TOPIC", ":Not enough parameters")
        return

    if not (channel := session.channels.by_name(channel_name)):
        client.enqueue_channel_revoked(channel_name)
        return

    if not channel.can_read(client):
        client.enqueue_channel_revoked(channel_name)
        return

    if not channel.topic:
        client.enqueue_command(
            irc.RPL_NOTOPIC,
            channel.name, ":No topic is set"
        )
        return

    client.enqueue_command(
        irc.RPL_TOPIC,
        channel.name,
        ":" + channel.topic
    )
    client.enqueue_command(
        "333", # RPL_TOPICWHOTIME
        channel.name,
        channel.owner,
        f'{int(channel.created_at)}'
    )

@register("JOIN")
@ensure_authenticated
def handle_join_command(
    client: IrcClient,
    prefix: str,
    channels: str = None,
    *args
) -> None:
    if not channels:
        client.enqueue_command(irc.ERR_NEEDMOREPARAMS, "JOIN", ":Not enough parameters")
        return

    for channel_name in channels.split(","):
        if not (channel := session.channels.by_name(channel_name)):
            client.enqueue_channel_revoked(channel_name)
            return

        if not channel.public and not client.is_staff:
            client.enqueue_channel_revoked(channel_name)
            return

        channel.add(client)

@register("PART")
@ensure_authenticated
def handle_part_command(
    client: IrcClient,
    prefix: str,
    channels: str = None,
    *args
) -> None:
    if not channels:
        client.enqueue_command(irc.ERR_NEEDMOREPARAMS, "PART", ":Not enough parameters")
        return

    for channel_name in channels.split(","):
        if not (channel := session.channels.by_name(channel_name)):
            client.enqueue_channel_revoked(channel_name)
            return

        channel.remove(client)

@register("MODE")
def handle_mode_command(
    client: IrcClient,
    prefix: str,
    *args
) -> None:
    if len(args) <= 0:
        client.enqueue_command(irc.ERR_NEEDMOREPARAMS, "MODE", ":Not enough parameters")
        return

    is_self = args[0] == client.local_prefix

    if is_self:
        return client.enqueue_command(irc.RPL_UMODEIS, "+i")

    if not (channel := session.channels.by_name(args[0])):
        return client.enqueue_command(irc.ERR_USERSDONTMATCH, ":Cannot change mode for this user")

    if len(args) > 1:
        return

    client.enqueue_command(
        irc.RPL_CHANNELMODEIS,
        channel.name,
        "+nt"
    )
    client.enqueue_command(
        "329", # RPL_CREATIONTIME
        channel.name,
        f'{int(channel.created_at)}'
    )

@register("PRIVMSG")
def handle_privmsg_command(
    sender: IrcClient,
    prefix: str,
    target_name: str = None,
    message: str = None,
    *args
) -> None:
    if not sender.logged_in:
        sender.handle_osu_login_callback(message)
        return

    if not target_name:
        sender.enqueue_command(irc.ERR_NORECIPIENT, ":No recipient given (PRIVMSG)")
        return

    if not message:
        sender.enqueue_command(irc.ERR_NOTEXTTOSEND, ":No text to send")
        return

    if sender.silenced:
        sender.logger.info('Failed to send message: Sender is silenced')
        sender.enqueue_command(irc.ERR_CANNOTSENDTOCHAN, target_name, ":You are silenced.")
        return

    if target_name.startswith("#"):
        channel = session.channels.by_name(target_name)

        if not channel:
            sender.enqueue_channel_revoked(target_name)
            return

        channel.send_message(sender, message)
        return

    if not (target := session.players.by_name_safe(target_name)):
        sender.enqueue_command(irc.ERR_NOSUCHNICK, target_name, ":No such nick/channel")
        return

    if target.id == sender.id:
        sender.enqueue_command(irc.ERR_NOSUCHNICK, target_name, ":You cannot send messages to yourself.")
        return

    if sender.id in target.blocked:
        sender.logger.info('Failed to send private message: Sender was blocked by target')
        sender.enqueue_command(irc.ERR_NOSUCHNICK, target_name, ":You are blocked by this user.")
        return

    if target.id in sender.blocked:
        sender.logger.info('Failed to send private message: Target was blocked by sender')
        sender.enqueue_command(irc.ERR_NOSUCHNICK, target_name, ":You have blocked this user.")
        return

    if target.silenced:
        sender.logger.info('Failed to send private message: Target was silenced')
        sender.enqueue_command(irc.ERR_NOSUCHNICK, target_name, ":User is silenced.")
        return

    if target.friendonly_dms and sender.id not in target.friends:
        sender.logger.info('Failed to send private message: Target only accepts DMs from friends')
        sender.enqueue_command(irc.ERR_NOSUCHNICK, target_name, ":User is in friend-only mode.")
        return

    if not sender.is_bot and not sender.message_limiter.allow():
        sender.silence(60, 'Chat spamming')
        return

    # Apply chat filters to the message
    message, timeout = session.filters.apply(message)

    if timeout is not None:
        sender.silence(timeout, 'Inappropriate discussion in private messages')
        officer.call(f"Message: {message}")
        return

    parsed_message = message.strip()
    has_command_prefix = parsed_message.startswith('!')

    if has_command_prefix or target is session.banchobot:
        return session.tasks.do_later(
            session.banchobot.process_and_send_response,
            parsed_message, sender, target, priority=3
        )

    if len(message) > 512:
        # Limit message size
        message = message[:497] + '... (truncated)'

    sender.logger.info(
        f'[PM -> {target.name}]: {message}'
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
            message,
            sender,
            sender.name
        )

    if is_ignored_message(message):
        return

    session.tasks.do_later(
        messages.create_private,
        sender.id,
        target.id,
        message,
        priority=4
    )

    if target.away_message:
        sender.enqueue_away_message(target)

@register("INVITE")
@ensure_authenticated
def handle_invite_command(
    client: IrcClient,
    prefix: str,
    nick: str = None,
    channel_name: str = None,
    *args
) -> None:
    if not nick or not channel_name:
        client.enqueue_command(irc.ERR_NEEDMOREPARAMS, "INVITE", ":Not enough parameters")
        return

    if not (channel := session.channels.by_name(channel_name)):
        client.enqueue_command(irc.ERR_NOSUCHCHANNEL, channel_name, ":No such channel")
        return

    if client not in channel.users:
        client.enqueue_command(irc.ERR_NOTONCHANNEL, channel_name, ":You're not on that channel")
        return

    if not (target := session.players.by_name_safe(nick)):
        client.enqueue_command(irc.ERR_NOSUCHNICK, nick, ":No such nick/channel")
        return

    if target in channel.users:
        client.enqueue_command(irc.ERR_USERONCHANNEL, nick, channel_name, ":is already on channel")
        return

    client.enqueue_command(irc.RPL_INVITING, channel_name, target.local_prefix)
    inviter_prefix = f"{client.local_prefix}!cho@{session.config.DOMAIN_NAME}"

    for irc_session in session.players.by_id_irc_all(target.id):
        irc_session.enqueue_command_raw(
            "INVITE",
            prefix=inviter_prefix,
            params=[irc_session.local_prefix, channel_name]
        )

    # TODO: Implement invites for osu sessions too?

@register("KICK")
@ensure_authenticated
def handle_kick_command(
    client: IrcClient,
    prefix: str,
    channel_name: str = None,
    nick: str = None,
    reason: str = None,
    *args
) -> None:
    if not channel_name or not nick:
        client.enqueue_command(irc.ERR_NEEDMOREPARAMS, "KICK", ":Not enough parameters")
        return

    if not (channel := session.channels.by_name(channel_name)):
        client.enqueue_command(irc.ERR_NOSUCHCHANNEL, channel_name, ":No such channel")
        return

    if not client.is_staff:
        client.enqueue_command(irc.ERR_CHANOPRIVSNEEDED, channel_name, ":You're not a channel operator")
        return

    if not (target := session.players.by_name_safe(nick)):
        client.enqueue_command(irc.ERR_NOSUCHNICK, nick, ":No such nick/channel")
        return

    if target is session.banchobot:
        client.enqueue_command(irc.ERR_CHANOPRIVSNEEDED, channel_name, ":You cannot kick BanchoBot")
        return

    if target not in channel.users:
        client.enqueue_command(irc.ERR_USERNOTINCHANNEL, nick, channel_name, ":They aren't on that channel")
        return

    reason = reason or "No reason given"
    kick_sender_prefix = f"{client.local_prefix}!cho@{session.config.DOMAIN_NAME}"

    for user in channel.irc_users:
        user.enqueue_command_raw(
            "KICK",
            prefix=kick_sender_prefix,
            params=[channel.name, user.resolve_username(target), f":{reason}"]
        )

    channel.remove(target)
