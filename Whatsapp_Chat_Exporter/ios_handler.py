#!/usr/bin/python3

import base64
import json
import os
import pathlib
import logging
import shutil
import sqlite3
from contextlib import closing
from glob import glob
from typing import NamedTuple, Optional
from tqdm import tqdm
from pathlib import Path
from mimetypes import MimeTypes
from markupsafe import Markup, escape
from Whatsapp_Chat_Exporter.data_model import ChatStore, Message
from Whatsapp_Chat_Exporter.identity import (
    NO_FILTER, IdentityResolver, assign_members, member_entry, phone_jid, reaction_entry,
    start_reaction_details
)
from Whatsapp_Chat_Exporter.utility import APPLE_TIME, get_chat_condition, Device, normalize_phone_label
from Whatsapp_Chat_Exporter.utility import bytes_to_readable, convert_time_unit, safe_name, _to_html_media_path
from Whatsapp_Chat_Exporter.utility import recorded_file_size
from Whatsapp_Chat_Exporter.poll import decode_poll_from_receipt_blob, decode_protobuf_fields
from Whatsapp_Chat_Exporter.media_timestamp import process_media_with_timestamp


def contacts(db, data):
    """Process WhatsApp contacts with name and status information."""
    c = db.cursor()
    c.execute("""SELECT count() FROM ZWAADDRESSBOOKCONTACT""")
    total_row_number = c.fetchone()[0]
    logging.info(
        f"Pre-processing contacts...({total_row_number})", extra={"clear": True})

    # Check if expected columns exist before querying,
    # to handle different WhatsApp versions (mainly ZLID).
    c.execute("PRAGMA table_info(ZWAADDRESSBOOKCONTACT)")
    column_names = [info[1] for info in c.fetchall()]
    all_cols = ["ZWHATSAPPID", "ZLID", "ZFULLNAME", "ZABOUTTEXT"]
    columns = [col for col in all_cols if col in column_names]

    c.execute(f"""SELECT {', '.join(columns)} FROM ZWAADDRESSBOOKCONTACT""")
    with tqdm(total=total_row_number, desc="Processing contacts", unit="contact", leave=False) as pbar:
        while (content := c.fetchone()) is not None:
            zwhatsapp_id = content["ZWHATSAPPID"]
            if zwhatsapp_id is None:
                pbar.update(1)
                continue
            if not zwhatsapp_id.endswith("@s.whatsapp.net"):
                zwhatsapp_id += "@s.whatsapp.net"

            lid = content["ZLID"] if "ZLID" in columns and content["ZLID"] else None

            # The address book can hold several rows for one WhatsApp ID, e.g. the
            # same number saved under more than one name. Enrich the chat that is
            # already there instead of adding a second one for the same ID.
            if zwhatsapp_id in data:
                existing_chat = data.get_chat(zwhatsapp_id)
                existing_chat.name = existing_chat.name or content["ZFULLNAME"]
                existing_chat.status = existing_chat.status or content["ZABOUTTEXT"]

                if lid and lid not in existing_chat.aliases:
                    data.add_alias(lid, zwhatsapp_id)
                    existing_chat.aliases.append(lid)

                pbar.update(1)
                continue

            current_chat = ChatStore(Device.IOS)
            if content["ZFULLNAME"]:
                current_chat.name = content["ZFULLNAME"]
            if content["ZABOUTTEXT"]:
                current_chat.status = content["ZABOUTTEXT"]
            # Index by WhatsApp ID, with LID as alias if available
            data.add_chat(zwhatsapp_id, current_chat, lid)

            pbar.update(1)
        total_time = pbar.format_dict['elapsed']
    logging.info(
        f"Pre-processed {total_row_number} contacts in {convert_time_unit(total_time)}")


def process_contact_avatars(current_chat, media_folder, contact_id):
    """Process and assign avatar images for a contact."""
    path = f'{media_folder}/Media/Profile/{contact_id.split("@")[0]}'
    avatars = glob(f"{path}*")

    if 0 < len(avatars) <= 1:
        current_chat.their_avatar = avatars[0]
    else:
        for avatar in avatars:
            if avatar.endswith(".thumb") and current_chat.their_avatar_thumb is None:
                current_chat.their_avatar_thumb = avatar
            elif avatar.endswith(".jpg") and current_chat.their_avatar is None:
                current_chat.their_avatar = avatar


def get_contact_name(content):
    """Determine the appropriate contact name based on push name and partner name."""
    is_phone = content["ZPARTNERNAME"].replace(
        "+", "").replace(" ", "").isdigit()
    if content["ZPUSHNAME"] is None or (content["ZPUSHNAME"] and not is_phone):
        return content["ZPARTNERNAME"]
    else:
        return content["ZPUSHNAME"]


def _load_lid_map(media_folder):
    """Map each @lid JID in LID.sqlite to a phone JID. Empty when there is no such file."""
    path = os.path.join(media_folder, "LID.sqlite") if media_folder else None
    if path is None or not os.path.isfile(path):
        logging.info("LID.sqlite was not found; a sender stored under an @lid id keeps that id.")
        return {}
    try:
        uri = pathlib.Path(path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as lid_db:
            rows = lid_db.execute(
                "SELECT ZIDENTIFIER, ZPHONENUMBER FROM ZWAZACCOUNT WHERE ZPHONENUMBER IS NOT NULL"
            ).fetchall()
    except sqlite3.Error as e:
        logging.info(f"LID.sqlite could not be read ({e}); a sender stored under an @lid id keeps that id.")
        return {}
    return {lid: jid for lid, number in rows if (jid := phone_jid(number)) is not None}


def _load_push_names(db):
    """Map each JID in ZWAPROFILEPUSHNAME to its push name. Empty when there is no such table."""
    try:
        rows = db.execute(
            "SELECT ZJID, ZPUSHNAME FROM ZWAPROFILEPUSHNAME WHERE ZPUSHNAME IS NOT NULL"
        ).fetchall()
    except sqlite3.Error as e:
        logging.info(f"Push names could not be read ({e}); sender_push_name is left empty.")
        return {}
    return {row[0]: row[1] for row in rows if row[0]}


_OPTIONAL_COLUMN_FIELDS = {
    ("ZWAGROUPMEMBER", "ZCONTACTNAME"):
        "sender_contact_name and the members' contact_name fall back to ZFIRSTNAME, or are left empty",
    ("ZWAGROUPMEMBER", "ZFIRSTNAME"):
        "sender_contact_name and the members' contact_name come from ZCONTACTNAME alone",
    ("ZWAGROUPMEMBER", "ZISACTIVE"): "the members' active is left null",
    ("ZWAGROUPMEMBER", "ZISADMIN"): "the members' admin is left null",
    ("ZWAMESSAGE", "ZGROUPEVENTTYPE"): "group_action is set only from the text of an action",
    ("ZWAMEDIAITEM", "ZFILESIZE"): "file_size is left null",
}


def _optional_columns(db, table, *columns, quiet=()):
    """Select the named columns of `table`, or NULL for one the backup lacks.

    One log line per missing column; `quiet` names columns whose absence an
    earlier query of the same run already logged.
    """
    present = {row[1] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
    terms = []
    for column in columns:
        if column in present:
            terms.append(f"{table}.{column}")
            continue
        if column not in quiet:
            logging.info(f"{table} has no {column} column; {_OPTIONAL_COLUMN_FIELDS[(table, column)]}.")
        terms.append(f"NULL AS {column}")
    return ", ".join(terms)


def _load_member_contact_names(db, lid_to_phone):
    """Map each member to its contact name, else its first name, keyed by the phone id.

    Empty when there is no such table. A person's rows under an @lid id and under
    the phone id are one person, so the names are keyed by the phone id where
    `lid_to_phone` knows it. A contact name from any row wins over a first name;
    among rows of one kind, the first wins.
    """
    try:
        rows = db.execute(
            f"SELECT ZMEMBERJID, {_optional_columns(db, 'ZWAGROUPMEMBER', 'ZCONTACTNAME', 'ZFIRSTNAME')}"
            " FROM ZWAGROUPMEMBER ORDER BY Z_PK"
        ).fetchall()
    except sqlite3.Error as e:
        logging.info(f"Member contact names could not be read ({e}); sender_contact_name is left empty.")
        return {}
    contact_names = {}
    first_names = {}
    for member_jid, contact_name, first_name in rows:
        if not member_jid:
            continue
        person = lid_to_phone.get(member_jid, member_jid)
        if contact_name and person not in contact_names:
            contact_names[person] = contact_name
        if first_name and person not in first_names:
            first_names[person] = first_name
    return {jid: contact_names.get(jid) or first_names[jid] for jid in contact_names.keys() | first_names.keys()}


def _build_identity_resolver(db, media_folder):
    """Load what the backup knows about people, once per run."""
    lid_to_phone = _load_lid_map(media_folder)
    return IdentityResolver(
        lid_to_phone=lid_to_phone,
        contact_names=_load_member_contact_names(db, lid_to_phone),
        push_names=_load_push_names(db),
    )


def _add_group_members(db, data, identity_resolver, filter_chat=NO_FILTER):
    """Set `members` on every exported group chat: one entry per person with a member row."""
    entries = {}
    try:
        rows = db.execute(f"""
            SELECT ZWACHATSESSION.ZCONTACTJID,
                ZWAGROUPMEMBER.ZMEMBERJID,
                {_optional_columns(db, 'ZWAGROUPMEMBER', 'ZCONTACTNAME', 'ZFIRSTNAME', 'ZISACTIVE', 'ZISADMIN',
                                    quiet=('ZCONTACTNAME', 'ZFIRSTNAME'))}
            FROM ZWAGROUPMEMBER
                INNER JOIN ZWACHATSESSION
                    ON ZWAGROUPMEMBER.ZCHATSESSION = ZWACHATSESSION.Z_PK
            WHERE ZWAGROUPMEMBER.ZMEMBERJID IS NOT NULL
            ORDER BY ZWAGROUPMEMBER.Z_PK
        """).fetchall()
    except sqlite3.Error as e:
        logging.info(f"Group members could not be read ({e}); members is left null.")
        return
    for chat_jid, member_jid, contact_name, first_name, is_active, is_admin in rows:
        if data.get_chat(chat_jid) is None or not member_jid:
            continue
        # The resolver holds the best name across a person's rows, so a row
        # that carries only a first name must not shadow it; the first name
        # is the last resort.
        identity = identity_resolver.resolve(member_jid, contact_name=contact_name)
        if identity.contact_name is None and first_name:
            identity = identity._replace(contact_name=first_name)
        entries.setdefault(chat_jid, []).append(member_entry(identity, is_active, is_admin))
    assign_members(data, entries, filter_chat)


def _protobuf_fields(blob):
    """Yield (field number, wire type, value) for each field of a protobuf message.

    A varint is an int; a length-delimited field is bytes. Raises ValueError
    when the bytes are not a protobuf message.
    """
    def varint(position):
        result = shift = 0
        while True:
            if position >= len(blob) or shift > 63:
                raise ValueError("bad varint")
            byte = blob[position]
            position += 1
            result |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                return result, position

    position = 0
    while position < len(blob):
        key, position = varint(position)
        field, wire_type = key >> 3, key & 7
        if field == 0:
            raise ValueError("field number 0")
        if wire_type == 0:
            value, position = varint(position)
        elif wire_type in (1, 2, 5):
            if wire_type == 2:
                size, position = varint(position)
            else:
                size = 8 if wire_type == 1 else 4
            value = bytes(blob[position:position + size])
            position += size
            if position > len(blob):
                raise ValueError("field runs past the end")
        else:
            raise ValueError(f"wire type {wire_type}")
        yield field, wire_type, value


def _protobuf_message(blob):
    """The fields of a protobuf message as a dict, the last value of a field winning."""
    return {field: (wire_type, value) for field, wire_type, value in _protobuf_fields(blob)}


def _protobuf_value(fields, field, wire_type):
    """The value of `field` when it has the expected wire type, else None."""
    found = fields.get(field)
    return found[1] if found is not None and found[0] == wire_type else None


class ReceiptReaction(NamedTuple):
    """One reaction in a ZRECEIPTINFO blob."""
    from_me: bool
    jid: Optional[str]  # The reactor's JID as stored; None on the owner's reaction
    emoji: str
    timestamp_ms: Optional[int]


def reactions_from_receipt_info(blob):
    """Read the reactions in a ZWAMESSAGEINFO.ZRECEIPTINFO blob.

    The blob is a protobuf message. Field 7 holds the reactions: each 7.1 is a
    reaction by someone else (1 the reaction's id, 2 the reactor's JID,
    3 the emoji, 4 the time in Unix milliseconds); each 7.2 is a reaction by the
    owner of the phone (1 the reaction's id, 2 the emoji, 3 the time). An entry
    with no emoji is a withdrawn reaction and is left out.

    Returns a list of ReceiptReaction, empty when the blob holds no reaction,
    or None when the blob cannot be read.
    """
    reactions = []
    try:
        for field, wire_type, value in _protobuf_fields(blob or b""):
            if field != 7 or wire_type != 2:
                continue
            for entry_field, entry_wire_type, entry in _protobuf_fields(value):
                if entry_wire_type != 2 or entry_field not in (1, 2):
                    continue
                fields = _protobuf_message(entry)
                if entry_field == 1:
                    jid = _protobuf_value(fields, 2, 2)
                    emoji = _protobuf_value(fields, 3, 2)
                    timestamp = _protobuf_value(fields, 4, 0)
                    if not jid:
                        continue
                    jid = jid.decode("utf-8")
                else:
                    jid = None
                    emoji = _protobuf_value(fields, 2, 2)
                    timestamp = _protobuf_value(fields, 3, 0)
                if emoji:
                    reactions.append(ReceiptReaction(entry_field == 2, jid, emoji.decode("utf-8"), timestamp))
    except (ValueError, UnicodeDecodeError):
        return None
    return reactions


def _album_first_media(db):
    """Map each album's row to the row of the album's first photo or video.

    Photos and videos sent together are one album. Each is a message of its
    own, and one more row, of type 66, stands for the album as a whole: it has
    no text and no file, and a reaction to the album is stored on it. That row
    is not exported (the original skips type 66 as a poll vote update), so its
    reactions go to the album's first photo or video instead.

    The backup holds no link from the album's row to its media. The media are
    the rows that follow it in the chat's ZSORT order, from the same sender. A
    type 66 row with no photo or video (type 1 or 2) from the same sender next
    after it is not taken for an album, and nothing is mapped for it.

    Returns {album Z_PK: first media Z_PK}, empty when the backup cannot
    answer, as one without ZSORT cannot.
    """
    return {album_pk: first_pk for album_pk, first_pk, _, _ in _album_rows(db)}


def _album_first_media_ids(db):
    """Map each album row's message id to the message id of the album's first photo or video.

    A reply that quotes an album names the album row's id, which no exported
    message has. See `_album_first_media` for how the first one is found.
    """
    return {
        album_id: first_id
        for _, _, album_id, first_id in _album_rows(db)
        if album_id and first_id
    }


def _album_rows(db):
    """(album Z_PK, first media Z_PK, album ZSTANZAID, first media ZSTANZAID) for each album."""
    try:
        rows = db.execute("""
            SELECT album.Z_PK, first.Z_PK, album.ZSTANZAID, first.ZSTANZAID
            FROM ZWAMESSAGE AS album
                INNER JOIN ZWAMESSAGE AS first
                    ON first.Z_PK = (
                        SELECT following.Z_PK
                        FROM ZWAMESSAGE AS following
                        WHERE following.ZCHATSESSION = album.ZCHATSESSION
                            AND following.ZSORT > album.ZSORT
                        ORDER BY following.ZSORT ASC
                        LIMIT 1
                    )
            WHERE album.ZMESSAGETYPE = 66
                AND first.ZMESSAGETYPE IN (1, 2)
                AND first.ZISFROMME = album.ZISFROMME
                AND first.ZGROUPMEMBER IS album.ZGROUPMEMBER
        """).fetchall()
    except sqlite3.Error:
        return []
    return rows


def _add_reactions(db, data, identity_resolver):
    """Set `reaction_details` on every exported message whose receipt info holds a reaction.

    A reaction to an album is put on the album's first photo or video, after
    that message's own reactions (see `_album_first_media`).
    """
    try:
        rows = db.execute("""
            SELECT ZWACHATSESSION.ZCONTACTJID,
                ZWAMESSAGE.Z_PK,
                ZWAMESSAGEINFO.ZRECEIPTINFO
            FROM ZWAMESSAGE
                INNER JOIN ZWAMESSAGEINFO
                    ON ZWAMESSAGE.ZMESSAGEINFO = ZWAMESSAGEINFO.Z_PK
                INNER JOIN ZWACHATSESSION
                    ON ZWAMESSAGE.ZCHATSESSION = ZWACHATSESSION.Z_PK
            WHERE ZWAMESSAGEINFO.ZRECEIPTINFO IS NOT NULL
        """).fetchall()
    except sqlite3.Error as e:
        logging.info(f"Reactions could not be read ({e}); reaction_details is left null.")
        return
    start_reaction_details(data)
    album_first_media = _album_first_media(db)
    album_reactions = []  # (the first media message, the album's reactions), added after its own
    unreadable = 0
    for chat_jid, message_pk, receipt_info in rows:
        chat = data.get_chat(chat_jid)
        if chat is None:
            continue
        message = chat.get_message(message_pk)
        is_album = message is None and message_pk in album_first_media
        if is_album:
            message = chat.get_message(album_first_media[message_pk])
        if message is None:
            continue
        reactions = reactions_from_receipt_info(receipt_info)
        if reactions is None:
            unreadable += 1
            if not is_album:
                message.reaction_details = None  # Not known: the record could not be read
            continue
        entries = [
            reaction_entry(r.emoji, r.from_me, identity_resolver.resolve(r.jid), r.timestamp_ms)
            for r in reactions
        ]
        if is_album:
            album_reactions.append((message, entries))
        else:
            message.reaction_details = entries
    for message, entries in album_reactions:
        # A message whose own record could not be read stays not known.
        if message.reaction_details is not None:
            message.reaction_details.extend(entries)
    if unreadable:
        logging.info(f"{unreadable} receipt records could not be decoded; reaction_details is left null on their messages.")


def messages(db, data, media_folder, timezone_offset, filter_date, filter_chat, filter_empty):
    """Process WhatsApp messages and contacts from the database."""
    c = db.cursor()
    cursor2 = db.cursor()
    identity_resolver = _build_identity_resolver(db, media_folder)

    # Build the chat filter conditions
    chat_filter_include = get_chat_condition(
        filter_chat[0], True, ["ZWACHATSESSION.ZCONTACTJID", "ZMEMBERJID"], "ZGROUPINFO", "ios")
    chat_filter_exclude = get_chat_condition(
        filter_chat[1], False, ["ZWACHATSESSION.ZCONTACTJID", "ZMEMBERJID"], "ZGROUPINFO", "ios")
    date_filter = f'AND ZMESSAGEDATE {filter_date}' if filter_date is not None else ''

    # Process contacts first
    contact_query = f"""
        SELECT count() 
        FROM (SELECT DISTINCT ZCONTACTJID,
            ZPARTNERNAME,
            ZWAPROFILEPUSHNAME.ZPUSHNAME
        FROM ZWACHATSESSION
            INNER JOIN ZWAMESSAGE
                ON ZWAMESSAGE.ZCHATSESSION = ZWACHATSESSION.Z_PK
            LEFT JOIN ZWAPROFILEPUSHNAME
                ON ZWACHATSESSION.ZCONTACTJID = ZWAPROFILEPUSHNAME.ZJID
            LEFT JOIN ZWAGROUPMEMBER
                    ON ZWAMESSAGE.ZGROUPMEMBER = ZWAGROUPMEMBER.Z_PK
        WHERE 1=1
            {chat_filter_include}
            {chat_filter_exclude}
        GROUP BY ZCONTACTJID);
    """
    c.execute(contact_query)
    total_row_number = c.fetchone()[0]

    # Get distinct contacts
    contacts_query = f"""
        SELECT DISTINCT ZCONTACTJID,
            ZPARTNERNAME,
            ZWAPROFILEPUSHNAME.ZPUSHNAME
        FROM ZWACHATSESSION
            INNER JOIN ZWAMESSAGE
                ON ZWAMESSAGE.ZCHATSESSION = ZWACHATSESSION.Z_PK
            LEFT JOIN ZWAPROFILEPUSHNAME
                ON ZWACHATSESSION.ZCONTACTJID = ZWAPROFILEPUSHNAME.ZJID
            LEFT JOIN ZWAGROUPMEMBER
                    ON ZWAMESSAGE.ZGROUPMEMBER = ZWAGROUPMEMBER.Z_PK
        WHERE 1=1
            {chat_filter_include}
            {chat_filter_exclude}
        GROUP BY ZCONTACTJID;
    """
    c.execute(contacts_query)

    # Process each contact
    with tqdm(total=total_row_number, desc="Processing contacts", unit="contact", leave=False) as pbar:
        while (content := c.fetchone()) is not None:
            contact_name = get_contact_name(content)
            contact_id = content["ZCONTACTJID"]

            # Add or update chat
            if contact_id not in data:
                current_chat = data.add_chat(contact_id, ChatStore(
                    Device.IOS, contact_name, media_folder))
            else:
                current_chat = data.get_chat(contact_id)
                # Only overwrite name if we have a better one (not a phone number)
                # or if there's no existing name
                if current_chat.name is None or contact_name is not None:
                    is_phone = contact_name.replace(
                        "+", "").replace(" ", "").isdigit() if contact_name else True
                    if not is_phone or current_chat.name is None:
                        current_chat.name = contact_name
                current_chat.my_avatar = os.path.join(
                    media_folder, "Media/Profile/Photo.jpg")

            # Process avatar images
            process_contact_avatars(current_chat, media_folder, contact_id)
            pbar.update(1)
        total_time = pbar.format_dict['elapsed']
    logging.info(
        f"Processed {total_row_number} contacts in {convert_time_unit(total_time)}")

    # Pre-load push names for JIDs not yet in data (especially @lid group members)
    c.execute(
        """SELECT ZJID, ZPUSHNAME FROM ZWAPROFILEPUSHNAME WHERE ZPUSHNAME IS NOT NULL""")
    while (row := c.fetchone()) is not None:
        jid = row["ZJID"]
        if jid not in data:
            push_chat = ChatStore(Device.IOS)
            push_chat.name = row["ZPUSHNAME"]
            data.add_chat(jid, push_chat)
        elif data.get_chat(jid).name is None:
            data.get_chat(jid).name = row["ZPUSHNAME"]

    # Get message count
    message_count_query = f"""
        SELECT count()
        FROM ZWAMESSAGE
            INNER JOIN ZWACHATSESSION
                ON ZWAMESSAGE.ZCHATSESSION = ZWACHATSESSION.Z_PK
            LEFT JOIN ZWAGROUPMEMBER
                ON ZWAMESSAGE.ZGROUPMEMBER = ZWAGROUPMEMBER.Z_PK
        WHERE 1=1
            {date_filter}
            {chat_filter_include}
            {chat_filter_exclude}
    """
    c.execute(message_count_query)
    total_row_number = c.fetchone()[0]
    logging.info(
        f"Processing messages...(0/{total_row_number})", extra={"clear": True})

    # Fetch messages
    group_event_type = _optional_columns(db, "ZWAMESSAGE", "ZGROUPEVENTTYPE")
    messages_query = f"""
        SELECT ZCONTACTJID,
            ZWAMESSAGE.Z_PK,
            ZISFROMME,
            ZMESSAGEDATE,
            ZTEXT,
            ZMESSAGETYPE,
            {group_event_type},
            ZWAGROUPMEMBER.ZMEMBERJID,
            ZMETADATA,
            ZSTANZAID,
            ZGROUPINFO,
            ZSENTDATE,
            ZWAMESSAGE.ZPUSHNAME
        FROM ZWAMESSAGE
            LEFT JOIN ZWAGROUPMEMBER
                ON ZWAMESSAGE.ZGROUPMEMBER = ZWAGROUPMEMBER.Z_PK
            LEFT JOIN ZWAMEDIAITEM
                ON ZWAMESSAGE.Z_PK = ZWAMEDIAITEM.ZMESSAGE
            INNER JOIN ZWACHATSESSION
                ON ZWAMESSAGE.ZCHATSESSION = ZWACHATSESSION.Z_PK
        WHERE 1=1   
            {date_filter}
            {chat_filter_include}
            {chat_filter_exclude}
        ORDER BY ZMESSAGEDATE ASC;
    """
    c.execute(messages_query)

    # Get quoted replies mapping
    reply_query = """
        SELECT ZWAMESSAGE.ZSTANZAID,
               ZWAMESSAGE.ZTEXT,
               ZWAMEDIAITEM.ZTITLE,
               ZWAMESSAGE.ZMESSAGETYPE
        FROM ZWAMESSAGE
        LEFT JOIN ZWAMEDIAITEM
            ON ZWAMESSAGE.Z_PK = ZWAMEDIAITEM.ZMESSAGE
        WHERE ZWAMESSAGE.ZSTANZAID IS NOT NULL
          AND (
              (ZWAMESSAGE.ZTEXT IS NOT NULL AND ZWAMESSAGE.ZTEXT != '')
              OR (ZWAMEDIAITEM.ZTITLE IS NOT NULL AND ZWAMEDIAITEM.ZTITLE != '')
          );
    """
    cursor2.execute(reply_query)

    # Maps lookup_key -> (canonical_stanza_id, quoted_text)
    message_map = {}

    for stanza_id, text, title, msg_type in cursor2.fetchall():
        # If deleted (type 14) or empty text, set text to None so it falls back to "Message deleted"
        clean_text = text.strip() if (msg_type != 14 and text and text.strip()) else None
        entry = (stanza_id, clean_text)

        # Map primary stanza_id
        message_map[stanza_id] = entry

        # Map secondary ZTITLE reference to the exact same canonical stanza_id and text
        if title and title != stanza_id:
            message_map[title] = entry

    # A reply that quotes an album quotes the album's first photo or video.
    for album_id, first_id in _album_first_media_ids(db).items():
        message_map[album_id] = message_map.get(first_id, (first_id, None))

    # Process each message
    with tqdm(total=total_row_number, desc="Processing messages", unit="msg", leave=False) as pbar:
        while (content := c.fetchone()) is not None:
            contact_id = content["ZCONTACTJID"]
            message_pk = content["Z_PK"]
            is_group_message = content["ZGROUPINFO"] is not None

            # Ensure chat exists
            if contact_id not in data:
                current_chat = data.add_chat(contact_id, ChatStore(Device.IOS))
                process_contact_avatars(current_chat, media_folder, contact_id)
            else:
                current_chat = data.get_chat(contact_id)

            message = message_from_row(content, timezone_offset)

            # Process message data
            invalid = process_message_data(
                message, content, is_group_message, data, message_map, identity_resolver)
            message.edited = _is_edited(content["ZMESSAGETYPE"], content["ZPUSHNAME"])

            # Add valid messages to chat
            if not invalid:
                current_chat.add_message(message_pk, message)

            pbar.update(1)
        total_time = pbar.format_dict['elapsed']
    logging.info(
        f"Processed {total_row_number} messages in {convert_time_unit(total_time)}")
    _add_reactions(db, data, identity_resolver)
    _add_group_members(db, data, identity_resolver, filter_chat)


def message_from_row(content, timezone_offset):
    """A Message for a ZWAMESSAGE row. key_id is the whole stanza id."""
    ts = _message_timestamp(content["ZMESSAGEDATE"])
    message = Message(
        from_me=content["ZISFROMME"],
        timestamp=ts,
        time=ts,
        key_id=content["ZSTANZAID"],
        timezone_offset=timezone_offset,
        message_type=content["ZMESSAGETYPE"],
        received_timestamp=_received_timestamp(content["ZSENTDATE"]),
        read_timestamp=None  # TODO: Add timestamp
    )
    return message


def _message_timestamp(message_date):
    """Convert ZMESSAGEDATE (seconds since the Apple epoch) to a Unix timestamp.

    Rows with a placeholder date before the Unix epoch are clamped to 0:
    unlike _received_timestamp the timestamp is required, so the row stays
    in the export and renders as 1970-01-01 00:00.
    """
    if message_date is None:
        return 0
    timestamp = APPLE_TIME + message_date
    return timestamp if timestamp > 0 else 0


def _received_timestamp(sent_date):
    """Convert ZSENTDATE (seconds since the Apple epoch) to a Unix timestamp.

    Returns None when the date is missing or not after the Unix epoch. Some rows
    store a placeholder such as -978307200, which is 0 in Unix time.
    """
    if not sent_date:
        return None
    timestamp = APPLE_TIME + sent_date
    return timestamp if timestamp > 0 else None


def _is_edited(message_type, encoded_info):
    """Check whether a text message was edited.

    For messages, ZPUSHNAME holds base64-encoded protobuf rather than a name.
    Field 7 marks edited text messages in the backups examined.
    """
    if message_type != 0 or not encoded_info:
        return False
    try:
        fields = decode_protobuf_fields(base64.b64decode(encoded_info, validate=True))
    except ValueError:
        return False
    return any(field == 7 and wire_type == 'bytes' for field, wire_type, _ in fields)


def process_message_data(message, content, is_group_message, data, message_map,
                         identity_resolver=None):
    """Process and set message data from content row."""
    identity_resolver = identity_resolver or IdentityResolver()
    # Handle group sender info
    if is_group_message and content["ZISFROMME"] == 0:
        name = None
        if content["ZMEMBERJID"] is not None:
            if content["ZMEMBERJID"] in data:
                name = data.get_chat(content["ZMEMBERJID"]).name
            if "@" in content["ZMEMBERJID"]:
                fallback = content["ZMEMBERJID"].split('@')[0]
            else:
                fallback = None
        else:
            fallback = None
        message.sender = normalize_phone_label(name or fallback)
        identity = identity_resolver.resolve(content["ZMEMBERJID"])
        message.sender_jid = identity.jid
        message.sender_lid = identity.lid
        message.sender_contact_name = identity.contact_name
        message.sender_push_name = identity.push_name
    else:
        message.sender = None

    # Handle metadata messages
    if content["ZMESSAGETYPE"] == 6:
        return process_metadata_message(message, content, is_group_message, data, identity_resolver)

    # Handle quoted replies
    metadata = content["ZMETADATA"]
    if metadata and len(metadata) >= 2 and metadata[0] == 0x2A:
        # The byte after the 0x2A tag is the length of the quoted message ID
        quoted_len = metadata[1]
        quoted_bytes = metadata[2 : 2 + quoted_len]

        if len(quoted_bytes) == quoted_len:
            raw_key = quoted_bytes.decode("utf-8", errors="ignore").strip()

            lookup = message_map.get(raw_key, (raw_key, None))
            if isinstance(lookup, tuple):
                resolved_stanza, quoted_text = lookup
            else:
                resolved_stanza, quoted_text = raw_key, lookup

            message.reply = resolved_stanza
            message.quoted_data = quoted_text or "Message deleted"

    # Skip poll vote update messages (type 66)
    if content["ZMESSAGETYPE"] == 66:
        return True  # Invalid, skip

    # Handle poll messages (type 46) - will be enriched by polls() later
    if content["ZMESSAGETYPE"] == 46:
        message.data = "\U0001f4ca Poll"
        return False  # Valid, populated later by polls()

    # Handle stickers
    if content["ZMESSAGETYPE"] == 15:
        message.sticker = True

    # Process message text
    process_message_text(message, content)

    return False  # Message is valid


# ZGROUPEVENTTYPE values whose meaning is known, as wiggin15/whatsapp_history
# reads them. No source states any other value, so an action under another value
# has no group_action: the fork does not guess.
GROUP_EVENT_RENAMED = 1
GROUP_EVENT_JOINED = 2
GROUP_EVENT_LEFT = 3
GROUP_EVENT_PICTURE_CHANGED = 4
GROUP_EVENT_GROUPS_ADDED_TO_COMMUNITY = 51

UNSUPPORTED_INTERNAL_MESSAGE = "Unsupported WhatsApp internal message."


def _member_display_name(identity, data):
    """A member's name: the name of a chat with them, else the digits of their resolved id.

    The resolved id is the phone id wherever the backup maps an @lid id, so the
    digits of an @lid id appear only when the backup has no mapping for it.
    """
    for jid in (identity.jid, identity.lid):
        name = data.get_chat(jid).name if jid and jid in data else None
        if name:
            return name
    return identity.jid.split('@')[0] if identity.jid else None


def _row_group_action(content, data, identity_resolver):
    """The text of a group action and the resolved id of the member it names.

    The actor is the member the row points to, "You" when the owner acted.
    Either value is None where the row does not say.
    """
    ztext = content["ZTEXT"]
    event_type = content["ZGROUPEVENTTYPE"]
    from_me = bool(content["ZISFROMME"])
    actor_identity = identity_resolver.resolve(None if from_me else content["ZMEMBERJID"])
    actor_jid = actor_identity.jid
    actor = "You" if from_me else _member_display_name(actor_identity, data) or "Someone"

    if ztext is None:
        if event_type == GROUP_EVENT_LEFT:
            return f"{actor} left the group", actor_jid
        if event_type == GROUP_EVENT_PICTURE_CHANGED:
            return f"{actor} changed the group picture", actor_jid
        return None, None

    if ztext.endswith("@lid") or ztext.endswith("@s.whatsapp.net"):
        if event_type == GROUP_EVENT_JOINED:
            member = identity_resolver.resolve(ztext)
            return f"{_member_display_name(member, data)} joined the group", member.jid
        return None, None

    if ztext.startswith("{") and ztext.endswith("}"):
        try:
            metadata = json.loads(ztext)
        except json.JSONDecodeError:
            return None, None
        subject = metadata.get("subject") if isinstance(metadata, dict) else None
        if event_type == GROUP_EVENT_GROUPS_ADDED_TO_COMMUNITY and isinstance(metadata, dict):
            return _groups_added_to_community(metadata, from_me, data, identity_resolver)
        if not isinstance(subject, str) or not subject:
            return None, None
        if from_me:
            return f"You changed the group name to {subject}.", None
        # A stored author can be null; such a rename has no named author.
        author = metadata.get("author")
        if not isinstance(author, str) or not author:
            return f"Someone changed the group name to {subject}.", None
        identity = identity_resolver.resolve(author)
        return f"{_member_display_name(identity, data)} changed the group name to {subject}.", identity.jid

    if event_type == GROUP_EVENT_RENAMED:
        return f"{actor} changed the group name to {ztext}.", actor_jid
    return None, None


def _groups_added_to_community(metadata, from_me, data, identity_resolver):
    """The text of a "groups added to the community" action and the id of the member who added them.

    The row is in the community's own chat. Its JSON has `author`, the member
    who added the groups, and `linked_groups`, one entry per group with its
    `subject`. A group with no name stored is counted and not named.
    """
    author = metadata.get("author")
    if from_me:
        who, author_jid = "You", None
    elif isinstance(author, str) and author:
        identity = identity_resolver.resolve(author)
        who, author_jid = _member_display_name(identity, data) or "Someone", identity.jid
    else:
        who, author_jid = "Someone", None

    groups = metadata.get("linked_groups")
    groups = groups if isinstance(groups, list) else [groups]
    names = [
        group["subject"] for group in groups
        if isinstance(group, dict) and isinstance(group.get("subject"), str) and group["subject"]
    ]
    if len(groups) == 1 and names:
        return f'{who} added the group "{names[0]}" to the community.', author_jid
    if len(groups) == 1:
        return f"{who} added a group to the community.", author_jid
    listed = ", ".join(f'"{name}"' for name in names)
    if listed:
        return f"{who} added {len(groups)} groups to the community: {listed}.", author_jid
    return f"{who} added {len(groups)} groups to the community.", author_jid


def _is_json_without_subject(ztext):
    """True for a JSON action that names no new group name, which upstream words as a rename to "None"."""
    if not (ztext.startswith("{") and ztext.endswith("}")):
        return False
    try:
        metadata = json.loads(ztext)
    except json.JSONDecodeError:
        return False
    subject = metadata.get("subject") if isinstance(metadata, dict) else None
    return not isinstance(subject, str) or not subject


def _parse_group_action(ztext, data):
    if ztext.endswith("@lid") or ztext.endswith("@s.whatsapp.net"):
        # This is likely a group member change action
        # Not really sure actually
        name = None
        if ztext in data:
            name = data.get_chat(ztext).name
        if "@" in ztext:
            fallback = ztext.split('@')[0]
        else:
            fallback = None
        entity = name or fallback

        return f"{entity} join the group"

    elif ztext.startswith("{") and ztext.endswith("}"):
        try:
            metadata = json.loads(ztext)
        except json.JSONDecodeError:
            return ztext  # Not a JSON string, return as-is
        entity = metadata.get('author') or 'Someone'
        if entity != "Someone":
            name = None
            if entity in data:
                name = data.get_chat(entity).name
            if "@" in entity:
                fallback = entity.split('@')[0]
            else:
                fallback = None
            entity = name or fallback
        return f"{entity} changed the group name to {metadata.get('subject', 'Unknown')}."
    elif ztext == "admin_add":
        return f"The administrator has restricted participant additions to admins only."
    else:
        return UNSUPPORTED_INTERNAL_MESSAGE


def process_metadata_message(message, content, is_group_message, data, identity_resolver):
    """Process metadata messages (action_type 6).

    `message.data` is what the HTML shows, as upstream writes it. The group
    action's own text goes to `group_action`, and the id of the member it names
    to `group_action_jid`.

    One case leaves upstream's text: a JSON action that carries no new group
    name, which upstream words "... changed the group name to None." Such an
    action is not a rename, so `message.data` is the fork's `group_action`
    where it has one and the text of an internal message where it has none.
    """
    if is_group_message:
        message.group_action, message.group_action_jid = _row_group_action(content, data, identity_resolver)
        # Group
        if content["ZTEXT"] is not None:
            message.data = _parse_group_action(content["ZTEXT"], data)
            if _is_json_without_subject(content["ZTEXT"]):
                message.data = message.group_action or UNSUPPORTED_INTERNAL_MESSAGE
            message.meta = True
            return False
        else:
            message.data = None
            return False
    else:
        message.data = None
        return False


def process_message_text(message, content):
    """Process and format message text content."""
    if content["ZISFROMME"] == 1:
        if content["ZMESSAGETYPE"] == 14:
            msg = "Message deleted"
            message.meta = True
        else:
            msg = content["ZTEXT"]
            if msg is not None:
                msg = msg.replace("\r\n", "<br>").replace("\n", "<br>")
    else:
        if content["ZMESSAGETYPE"] == 14:
            msg = "Message deleted"
            message.meta = True
        else:
            msg = content["ZTEXT"]
            if msg is not None:
                msg = msg.replace("\r\n", "<br>").replace("\n", "<br>")

    message.data = msg


def media(db, data, media_folder, filter_date, filter_chat, filter_empty, separate_media=False, fix_dot_files=False,
          embed_exif=False, rename_media=False, timezone_offset=0):
    """Process media files from WhatsApp messages."""
    c = db.cursor()

    # Build filter conditions
    chat_filter_include = get_chat_condition(
        filter_chat[0], True, ["ZWACHATSESSION.ZCONTACTJID", "ZMEMBERJID"], "ZGROUPINFO", "ios")
    chat_filter_exclude = get_chat_condition(
        filter_chat[1], False, ["ZWACHATSESSION.ZCONTACTJID", "ZMEMBERJID"], "ZGROUPINFO", "ios")
    date_filter = f'AND ZMESSAGEDATE {filter_date}' if filter_date is not None else ''

    # Get media count
    media_count_query = f"""
        SELECT count()
        FROM ZWAMEDIAITEM
            INNER JOIN ZWAMESSAGE
                ON ZWAMEDIAITEM.ZMESSAGE = ZWAMESSAGE.Z_PK
            INNER JOIN ZWACHATSESSION
                ON ZWAMESSAGE.ZCHATSESSION = ZWACHATSESSION.Z_PK
            LEFT JOIN ZWAGROUPMEMBER
                ON ZWAMESSAGE.ZGROUPMEMBER = ZWAGROUPMEMBER.Z_PK
        WHERE 1=1
            {date_filter}
            {chat_filter_include}
            {chat_filter_exclude}
    """
    c.execute(media_count_query)
    total_row_number = c.fetchone()[0]
    logging.info(
        f"Processing media...(0/{total_row_number})", extra={"clear": True})

    # Fetch media items
    media_query = f"""
        SELECT ZCONTACTJID,
            ZMESSAGE,
            ZMEDIALOCALPATH,
            ZMEDIAURL,
            ZVCARDSTRING,
            ZMEDIAKEY,
            ZTITLE,
            {_optional_columns(db, "ZWAMEDIAITEM", "ZFILESIZE")}
        FROM ZWAMEDIAITEM
            INNER JOIN ZWAMESSAGE
                ON ZWAMEDIAITEM.ZMESSAGE = ZWAMESSAGE.Z_PK
            INNER JOIN ZWACHATSESSION
                ON ZWAMESSAGE.ZCHATSESSION = ZWACHATSESSION.Z_PK
            LEFT JOIN ZWAGROUPMEMBER
                ON ZWAMESSAGE.ZGROUPMEMBER = ZWAGROUPMEMBER.Z_PK
        WHERE ZMEDIALOCALPATH IS NOT NULL
            {date_filter}
            {chat_filter_include}
            {chat_filter_exclude}
        ORDER BY ZCONTACTJID ASC
    """
    c.execute(media_query)

    # Process each media item
    mime = MimeTypes()
    with tqdm(total=total_row_number, desc="Processing media", unit="media", leave=False) as pbar:
        while (content := c.fetchone()) is not None:
            process_media_item(content, data, media_folder, mime, separate_media, fix_dot_files,
                               embed_exif, rename_media, timezone_offset)
            pbar.update(1)
        total_time = pbar.format_dict['elapsed']
    logging.info(
        f"Processed {total_row_number} media in {convert_time_unit(total_time)}")


def process_media_item(content, data, media_folder, mime, separate_media, fix_dot_files=False,
                       embed_exif=False, rename_media=False, timezone_offset=0):
    """Process a single media item."""
    file_path = f"{media_folder}/Message/{content['ZMEDIALOCALPATH']}"
    current_chat = data.get_chat(content["ZCONTACTJID"])
    message = current_chat.get_message(content["ZMESSAGE"])
    message.media = True

    if current_chat.media_base == "":
        norm_base = f"{media_folder.replace(os.sep, '/').rstrip('/')}/"
        if os.path.isabs(norm_base):
            current_chat.media_base = f"file:///{norm_base.lstrip('/')}"
        else:
            current_chat.media_base = norm_base
    

    if os.path.isfile(file_path):
        # Set MIME type
        if content["ZVCARDSTRING"] is None:
            guess = mime.guess_type(file_path)[0]
            message.mime = guess if guess is not None else "application/octet-stream"
        else:
            message.mime = content["ZVCARDSTRING"]

        if fix_dot_files and file_path.endswith("."):
            extension = mime.guess_extension(message.mime)
            if message.mime == "application/octet-stream" or not extension:
                new_file_path = file_path[:-1]
            else:
                extension = mime.guess_extension(message.mime)
                new_file_path = file_path[:-1] + extension
            os.rename(file_path, new_file_path)
            file_path = new_file_path

        # Handle separate media option
        if separate_media:
            chat_display_name = safe_name(
                current_chat.name or message.sender or content["ZCONTACTJID"].split('@')[0])
            current_filename = os.path.basename(file_path)
            new_folder = os.path.join(
                media_folder, "separated", chat_display_name)
            Path(new_folder).mkdir(parents=True, exist_ok=True)
            new_path = os.path.join(new_folder, current_filename)
            # Use timestamp processing if enabled
            if embed_exif or rename_media:
                final_path = process_media_with_timestamp(
                    file_path, new_path, message.timestamp,
                    timezone_offset, embed_exif, rename_media
                )
            else:
                final_path = new_path
                shutil.copy2(file_path, final_path)
        elif embed_exif or rename_media:
            # Handle in-place processing when not separating
            final_path = process_media_with_timestamp(
                file_path, file_path, message.timestamp,
                timezone_offset, embed_exif, rename_media
            )
        else:
            final_path = file_path
        message.data = _to_html_media_path(final_path, media_folder)
    else:
        # Handle missing media
        message.data = "The media is missing"
        message.mime = "media"
        message.meta = True

    # Add caption if available
    if content["ZTITLE"] is not None:
        message.caption = content["ZTITLE"]

    # The size WhatsApp recorded, since a missing file has none to measure
    message.file_size = recorded_file_size(content, "ZFILESIZE")


def vcard(db, data, media_folder, filter_date, filter_chat, filter_empty):
    """Process vCard contacts from WhatsApp messages."""
    c = db.cursor()

    # Build filter conditions
    chat_filter_include = get_chat_condition(
        filter_chat[0], True, ["ZCONTACTJID", "ZMEMBERJID"], "ZGROUPINFO", "ios")
    chat_filter_exclude = get_chat_condition(
        filter_chat[1], False, ["ZCONTACTJID", "ZMEMBERJID"], "ZGROUPINFO", "ios")
    date_filter = f'AND ZWAMESSAGE.ZMESSAGEDATE {filter_date}' if filter_date is not None else ''

    # Fetch vCard mentions
    vcard_query = f"""
        SELECT DISTINCT ZWAVCARDMENTION.ZMEDIAITEM,
            ZWAMEDIAITEM.ZMESSAGE,
            ZCONTACTJID,
            ZVCARDNAME,
            ZVCARDSTRING
        FROM ZWAVCARDMENTION
            INNER JOIN ZWAMEDIAITEM
                ON ZWAVCARDMENTION.ZMEDIAITEM = ZWAMEDIAITEM.Z_PK
            INNER JOIN ZWAMESSAGE
                ON ZWAMEDIAITEM.ZMESSAGE = ZWAMESSAGE.Z_PK
            INNER JOIN ZWACHATSESSION
                ON ZWAMESSAGE.ZCHATSESSION = ZWACHATSESSION.Z_PK
            LEFT JOIN ZWAGROUPMEMBER
                ON ZWAMESSAGE.ZGROUPMEMBER = ZWAGROUPMEMBER.Z_PK
        WHERE 1=1
            {date_filter}
            {chat_filter_include}
            {chat_filter_exclude}
    """
    c.execute(vcard_query)
    contents = c.fetchall()
    total_row_number = len(contents)
    logging.info(
        f"Processing vCards...(0/{total_row_number})", extra={"clear": True})

    # Create vCards directory
    path = f'{media_folder}/Message/vCards'
    Path(path).mkdir(parents=True, exist_ok=True)

    # Process each vCard
    with tqdm(total=total_row_number, desc="Processing vCards", unit="vcard", leave=False) as pbar:
        for content in contents:
            process_vcard_item(content, path, data, media_folder)
            pbar.update(1)
        total_time = pbar.format_dict['elapsed']
    logging.info(
        f"Processed {total_row_number} vCards in {convert_time_unit(total_time)}")


def _resolve_vcard_path(path: str, base_name: str, vcard_string: str) -> str:
    """Return a collision-free vCard file path, reusing an identical card on disk."""
    content = vcard_string.encode("utf-8")
    candidate = os.path.join(path, f"{base_name}.vcf")
    suffix = 2
    while os.path.isfile(candidate):
        try:
            with open(candidate, "rb") as existing_file:
                if existing_file.read() == content:
                    # On case-insensitive filesystems, match the actual filename on disk
                    # so links remain valid if the export is moved to a case-sensitive host.
                    expected_name = os.path.basename(candidate)
                    try:
                        entries = os.listdir(path)
                    except OSError:
                        entries = []
                    if expected_name not in entries:
                        lowered = expected_name.casefold()
                        for entry in entries:
                            if entry.casefold() == lowered:
                                return os.path.join(path, entry)
                    return candidate
        except OSError:
            pass
        candidate = os.path.join(path, f"{base_name}_{suffix}.vcf")
        suffix += 1
    with open(candidate, "wb") as f:
        f.write(content)
    return candidate


def process_vcard_item(content, path, data, media_folder):
    """Process a single vCard item.

    The links are relative to media_folder, the pages' <base href>.
    """
    file_paths = []
    raw_names = content["ZVCARDNAME"]
    vcard_names = (
        raw_names.split("_$!<Name-Separator>!$_")
        if raw_names is not None
        else ["Undefined vCard File"]
    )
    vcard_strings = content["ZVCARDSTRING"].split("_$!<VCard-Separator>!$_")

    # If this is a list of contacts
    if len(vcard_names) > len(vcard_strings):
        # Dismiss the first element, which is the group name
        vcard_names.pop(0)

    # Save each vCard file
    for name, vcard_string in zip(vcard_names, vcard_strings):
        if not name:
            name = "Undefined vCard File"
        file_name = "".join(x for x in name if x.isalnum())
        file_name = file_name.encode('utf-8')[:230].decode('utf-8', 'ignore')
        if not file_name:
            file_name = "UndefinedvCardFile"
        file_path = _resolve_vcard_path(path, file_name, vcard_string)
        file_paths.append(file_path)

    message = data.get_chat(
        content["ZCONTACTJID"]).get_message(content["ZMESSAGE"])
    for name, file_path in zip(vcard_names, file_paths):
        link = Markup(f'<a href="{escape(_to_html_media_path(file_path, media_folder))}">{escape(name)}</a>')
        if message.mime == "text/x-vcard" and message.data:
            message.data = message.data + Markup("<br>") + link
        else:
            message.data = (
                Markup("This media include the following vCard file(s):<br>")
                + link
            )
    message.mime = "text/x-vcard"
    message.media = True
    message.meta = True


def calls(db, data, timezone_offset, filter_chat):
    """Process WhatsApp call records."""
    c = db.cursor()

    # Build filter conditions
    chat_filter_include = get_chat_condition(
        filter_chat[0], True, ["ZGROUPCALLCREATORUSERJIDSTRING"], None, "ios")
    chat_filter_exclude = get_chat_condition(
        filter_chat[1], False, ["ZGROUPCALLCREATORUSERJIDSTRING"], None, "ios")

    # Get call count
    call_count_query = f"""
        SELECT count()
        FROM ZWACDCALLEVENT
        WHERE 1=1
            {chat_filter_include}
            {chat_filter_exclude}
    """
    c.execute(call_count_query)
    total_row_number = c.fetchone()[0]
    if total_row_number == 0:
        return

    # Fetch call records
    calls_query = f"""
        SELECT ZCALLIDSTRING,
            ZGROUPCALLCREATORUSERJIDSTRING,
            ZGROUPJIDSTRING,
            ZDATE,
            ZOUTCOME,
            ZBYTESRECEIVED + ZBYTESSENT AS bytes_transferred,
            ZDURATION,
            ZVIDEO,
            ZMISSED,
            ZINCOMING
        FROM ZWACDCALLEVENT
            INNER JOIN ZWAAGGREGATECALLEVENT
                ON ZWACDCALLEVENT.Z1CALLEVENTS = ZWAAGGREGATECALLEVENT.Z_PK
        WHERE 1=1
            {chat_filter_include}
            {chat_filter_exclude}
    """
    c.execute(calls_query)

    # Create calls chat
    chat = ChatStore(Device.ANDROID, "WhatsApp Calls")

    with tqdm(total=total_row_number, desc="Processing calls", unit="call", leave=False) as pbar:
        while (content := c.fetchone()) is not None:
            process_call_record(content, chat, data, timezone_offset)
            pbar.update(1)
        total_time = pbar.format_dict['elapsed']

    # Add calls chat to data
    data.add_chat("000000000000000", chat)
    logging.info(
        f"Processed {total_row_number} calls in {convert_time_unit(total_time)}")


def process_call_record(content, chat, data, timezone_offset):
    """Process a single call record."""
    zdate = content["ZDATE"]
    ts = _message_timestamp(int(zdate) if zdate is not None else None)
    call = Message(
        from_me=content["ZINCOMING"] == 0,
        timestamp=ts,
        time=ts,
        key_id=content["ZCALLIDSTRING"],
        timezone_offset=timezone_offset
    )

    # Set sender info
    _jid = content["ZGROUPCALLCREATORUSERJIDSTRING"]
    name = data.get_chat(_jid).name if _jid in data else None
    if _jid is not None and "@" in _jid:
        fallback = _jid.split('@')[0]
    else:
        fallback = None
    call.sender = normalize_phone_label(name or fallback)

    # Set call metadata
    call.meta = True
    call.data = format_call_data(call, content)

    # Add call to chat
    chat.add_message(call.key_id, call)


def _resolve_voter_name(voter_jid, is_creator, message, data):
    """Resolve a voter JID to a display name.

    Args:
        voter_jid (str or None): The voter's JID (often LID format like '123@lid').
        is_creator (bool): Whether this voter is the poll creator.
        message (Message): The poll message object.
        data (ChatCollection): The chat data collection for name lookups.

    Returns:
        str: The resolved display name.
    """
    if voter_jid is None:
        if is_creator:
            # Field 6 in the protobuf is always the device owner's vote,
            # not the poll message sender's vote
            return "You"
        return "Unknown"

    # Try direct lookup in data
    if voter_jid in data:
        chat = data.get_chat(voter_jid)
        if chat is not None and chat.name:
            return chat.name

    # Try with @s.whatsapp.net suffix
    if "@" not in voter_jid:
        jid_with_suffix = f"{voter_jid}@s.whatsapp.net"
        if jid_with_suffix in data:
            chat = data.get_chat(jid_with_suffix)
            if chat is not None and chat.name:
                return chat.name

    # Fallback: strip domain part
    if "@" in voter_jid:
        return voter_jid.split("@")[0]
    return voter_jid


def polls(db, data, filter_date, filter_chat, filter_empty):
    """Process WhatsApp poll messages (type 46) from the database.

    Queries ZWAMESSAGEINFO.ZRECEIPTINFO for poll messages, decodes the
    protobuf blobs, and enriches the corresponding Message objects with
    structured poll data.

    Args:
        db: SQLite database connection.
        data (ChatCollection): The chat data collection.
        filter_date: Date filter SQL fragment or None.
        filter_chat: Tuple of (include_filter, exclude_filter).
        filter_empty: Whether to filter empty chats.
    """
    c = db.cursor()

    # Build filter conditions
    chat_filter_include = get_chat_condition(
        filter_chat[0], True, ["ZWACHATSESSION.ZCONTACTJID", "ZMEMBERJID"], "ZGROUPINFO", "ios")
    chat_filter_exclude = get_chat_condition(
        filter_chat[1], False, ["ZWACHATSESSION.ZCONTACTJID", "ZMEMBERJID"], "ZGROUPINFO", "ios")
    date_filter = f'AND ZWAMESSAGE.ZMESSAGEDATE {filter_date}' if filter_date is not None else ''

    # Count poll messages
    count_query = f"""
        SELECT count()
        FROM ZWAMESSAGE
            JOIN ZWAMESSAGEINFO ON ZWAMESSAGEINFO.ZMESSAGE = ZWAMESSAGE.Z_PK
            INNER JOIN ZWACHATSESSION
                ON ZWAMESSAGE.ZCHATSESSION = ZWACHATSESSION.Z_PK
            LEFT JOIN ZWAGROUPMEMBER
                ON ZWAMESSAGE.ZGROUPMEMBER = ZWAGROUPMEMBER.Z_PK
        WHERE ZWAMESSAGE.ZMESSAGETYPE = 46
            AND ZWAMESSAGEINFO.ZRECEIPTINFO IS NOT NULL
            {date_filter}
            {chat_filter_include}
            {chat_filter_exclude}
    """
    c.execute(count_query)
    total_row_number = c.fetchone()[0]

    if total_row_number == 0:
        return

    logging.info(
        f"Processing polls...(0/{total_row_number})", extra={"clear": True})

    # Fetch poll data
    poll_query = f"""
        SELECT ZWACHATSESSION.ZCONTACTJID,
            ZWAMESSAGE.Z_PK AS ZMESSAGE,
            ZWAMESSAGEINFO.ZRECEIPTINFO
        FROM ZWAMESSAGE
            JOIN ZWAMESSAGEINFO ON ZWAMESSAGEINFO.ZMESSAGE = ZWAMESSAGE.Z_PK
            INNER JOIN ZWACHATSESSION
                ON ZWAMESSAGE.ZCHATSESSION = ZWACHATSESSION.Z_PK
            LEFT JOIN ZWAGROUPMEMBER
                ON ZWAMESSAGE.ZGROUPMEMBER = ZWAGROUPMEMBER.Z_PK
        WHERE ZWAMESSAGE.ZMESSAGETYPE = 46
            AND ZWAMESSAGEINFO.ZRECEIPTINFO IS NOT NULL
            {date_filter}
            {chat_filter_include}
            {chat_filter_exclude}
        ORDER BY ZWAMESSAGE.ZMESSAGEDATE ASC
    """
    c.execute(poll_query)

    with tqdm(total=total_row_number, desc="Processing polls", unit="poll", leave=False) as pbar:
        while (content := c.fetchone()) is not None:
            contact_id = content["ZCONTACTJID"]
            message_pk = content["ZMESSAGE"]
            receipt_blob = content["ZRECEIPTINFO"]

            current_chat = data.get_chat(contact_id)
            if current_chat is None:
                pbar.update(1)
                continue

            message = current_chat.get_message(message_pk)
            if message is None:
                pbar.update(1)
                continue

            try:
                poll_data = decode_poll_from_receipt_blob(receipt_blob)
            except Exception as e:
                logging.warning(f"Failed to decode poll {message_pk}: {e}")
                pbar.update(1)
                continue

            if poll_data is None:
                pbar.update(1)
                continue

            # Build structured poll result with vote tallies
            options = poll_data['options']
            votes = poll_data['votes']

            # Tally votes per option
            option_votes = {i: [] for i in range(len(options))}
            seen_voters = set()
            for vote in votes:
                voter_name = _resolve_voter_name(
                    vote.get('voter_jid'), vote.get('is_creator', False), message, data)
                voter_key = vote.get('voter_jid') or (
                    "__creator__" if vote.get('is_creator') else "__unknown__")
                if voter_key not in seen_voters:
                    seen_voters.add(voter_key)
                for idx in vote.get('selected_indices', []):
                    if 0 <= idx < len(options):
                        option_votes[idx].append(voter_name)

            # Find max vote count for percentage calculation
            max_votes = max((len(v) for v in option_votes.values()), default=0)

            # Build option list with tallies
            option_list = []
            for i, opt_text in enumerate(options):
                voters = option_votes.get(i, [])
                vote_count = len(voters)
                vote_pct = (vote_count / max_votes *
                            100) if max_votes > 0 else 0
                option_list.append({
                    'text': opt_text,
                    'vote_count': vote_count,
                    'vote_pct': vote_pct,
                    'voters': voters,
                })

            total_voters = len(seen_voters)

            # Set poll data on message
            message.poll = {
                'type': 'poll',
                'question': poll_data['question'],
                'options': option_list,
                'total_voters': total_voters,
            }
            message.data = f"\U0001f4ca {poll_data['question']}"

            pbar.update(1)
        total_time = pbar.format_dict['elapsed']
    logging.info(
        f"Processed {total_row_number} polls in {convert_time_unit(total_time)}")


def format_call_data(call, content):
    """Format call data message based on call attributes."""
    # Basic call info
    call_data = (
        f"A {'group ' if content['ZGROUPJIDSTRING'] is not None else ''}"
        f"{'video' if content['ZVIDEO'] == 1 else 'voice'} "
        f"call {'to' if call.from_me else 'from'} "
        f"{call.sender} was "
    )

    # Call outcome
    if content['ZOUTCOME'] in (1, 4):
        call_data += "not answered." if call.from_me else "missed."
    elif content['ZOUTCOME'] == 2:
        call_data += "failed."
    elif content['ZOUTCOME'] == 0:
        call_time = convert_time_unit(int(content['ZDURATION']))
        call_bytes = bytes_to_readable(content['bytes_transferred'])
        call_data += (
            f"initiated and lasted for {call_time} "
            f"with {call_bytes} data transferred."
        )
    else:
        call_data += "in an unknown state."

    return call_data
