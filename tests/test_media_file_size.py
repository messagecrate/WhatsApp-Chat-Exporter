"""The size WhatsApp records for a media file, written as `file_size`.

WhatsApp stores the size with the message (`message_media.file_size` on
Android, `ZWAMEDIAITEM.ZFILESIZE` on an iPhone), so it is known for a file
that is missing from the backup, which has nothing on disk to measure.
These tests fail if either handler stops reading the column, drops the
size of a missing file, writes a size the backup does not record, or stops
on a backup whose table has no such column.
"""
import sqlite3

import pytest

from Whatsapp_Chat_Exporter import android_handler, ios_handler
from Whatsapp_Chat_Exporter.data_model import ChatCollection, ChatStore, Message
from Whatsapp_Chat_Exporter.utility import Device, recorded_file_size

CHAT = "15550001111@s.whatsapp.net"
IOS_MEDIA_FOLDER = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
NO_CHAT_FILTER = (None, None)


def _collection(device, row_id):
    data = ChatCollection()
    chat = data.add_chat(CHAT, ChatStore(device))
    chat.add_message(row_id, Message(from_me=False, timestamp=1700000000, time=1700000000, key_id="k"))
    return data, chat.get_message(row_id)


@pytest.mark.parametrize("recorded, expected", [
    (2048, 2048),
    (None, None),
    # A media file is never empty: zero is a size the backup does not know.
    (0, None),
    (-1, None),
    ("2048", None),
    (True, None),
])
def test_recorded_file_size_is_a_whole_number_above_zero(recorded, expected):
    assert recorded_file_size({"file_size": recorded}, "file_size") == expected


def test_recorded_file_size_of_a_row_without_the_column_is_none():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    row = db.execute("SELECT 1 AS other").fetchone()

    assert recorded_file_size(row, "file_size") is None
    assert recorded_file_size({}, "file_size") is None


# Android

def _android_db(media_columns, media_values):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(f"""
        CREATE TABLE jid (_id INTEGER PRIMARY KEY, raw_string TEXT, type INTEGER);
        CREATE TABLE chat (_id INTEGER PRIMARY KEY, jid_row_id INTEGER, hidden INTEGER);
        CREATE TABLE message (_id INTEGER PRIMARY KEY, chat_row_id INTEGER, sender_jid_row_id INTEGER,
                              timestamp INTEGER, broadcast INTEGER);
        CREATE TABLE jid_map (lid_row_id INTEGER, jid_row_id INTEGER);
        CREATE TABLE media_hash_thumbnail (media_hash TEXT, thumbnail BLOB);
        CREATE TABLE message_media ({media_columns});
        INSERT INTO jid VALUES (1, '{CHAT}', 0);
        INSERT INTO chat VALUES (1, 1, 0);
        INSERT INTO message VALUES (1, 1, NULL, 1700000000000, 0);
    """)
    db.execute(f"INSERT INTO message_media VALUES ({', '.join('?' * len(media_values))})", media_values)
    return db


ANDROID_MEDIA_COLUMNS = ("message_row_id INTEGER, file_path TEXT, message_url TEXT, mime_type TEXT, "
                         "media_key BLOB, file_hash TEXT")


def _android_media(tmp_path, db):
    data, message = _collection(Device.ANDROID, 1)
    android_handler.media(db, data, str(tmp_path), None, NO_CHAT_FILTER, False, separate_media=False)
    return message


def test_android_missing_file_keeps_its_recorded_size(tmp_path):
    db = _android_db(ANDROID_MEDIA_COLUMNS + ", file_size INTEGER",
                     (1, "Media/IMG-1.jpg", None, "image/jpeg", None, None, 2048))

    message = _android_media(tmp_path, db)

    assert message.data == "The media is missing"
    assert message.file_size == 2048


def test_android_file_in_the_backup_has_its_recorded_size(tmp_path):
    (tmp_path / "Media").mkdir()
    (tmp_path / "Media" / "IMG-1.jpg").write_bytes(b"\xff\xd8\xff")
    db = _android_db(ANDROID_MEDIA_COLUMNS + ", file_size INTEGER",
                     (1, "Media/IMG-1.jpg", None, "image/jpeg", None, None, 2048))

    message = _android_media(tmp_path, db)

    assert message.mime == "image/jpeg"
    # What WhatsApp recorded, not the three bytes on disk.
    assert message.file_size == 2048


def test_android_media_never_downloaded_keeps_its_recorded_size(tmp_path):
    db = _android_db(ANDROID_MEDIA_COLUMNS + ", file_size INTEGER",
                     (1, None, None, "video/mp4", None, None, 5_000_000))

    message = _android_media(tmp_path, db)

    assert message.data == "The media has not been downloaded"
    assert message.file_size == 5_000_000


def test_android_table_without_the_column_leaves_the_size_empty(tmp_path):
    db = _android_db(ANDROID_MEDIA_COLUMNS, (1, "Media/IMG-1.jpg", None, "image/jpeg", None, None))

    message = _android_media(tmp_path, db)

    assert message.media is True
    assert message.file_size is None


# iPhone

def _ios_db(media_columns, media_values):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(f"""
        CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT);
        CREATE TABLE ZWAGROUPMEMBER (Z_PK INTEGER PRIMARY KEY, ZMEMBERJID TEXT);
        CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZGROUPMEMBER INTEGER,
                                 ZMESSAGEDATE REAL);
        CREATE TABLE ZWAMEDIAITEM ({media_columns});
        INSERT INTO ZWACHATSESSION VALUES (1, '{CHAT}');
        INSERT INTO ZWAMESSAGE VALUES (7, 1, NULL, 0);
    """)
    db.execute(f"INSERT INTO ZWAMEDIAITEM VALUES ({', '.join('?' * len(media_values))})", media_values)
    return db


IOS_MEDIA_COLUMNS = ("ZMESSAGE INTEGER, ZMEDIALOCALPATH TEXT, ZMEDIAURL TEXT, ZVCARDSTRING TEXT, "
                     "ZMEDIAKEY BLOB, ZTITLE TEXT")
IOS_LOCAL_PATH = "Media/1@s.whatsapp.net/a/b/photo.jpg"


def _ios_media(db):
    data, message = _collection(Device.IOS, 7)
    ios_handler.media(db, data, IOS_MEDIA_FOLDER, None, NO_CHAT_FILTER, False)
    return message


def test_ios_missing_file_keeps_its_recorded_size(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = _ios_db(IOS_MEDIA_COLUMNS + ", ZFILESIZE INTEGER", (7, IOS_LOCAL_PATH, None, None, None, None, 4096))

    message = _ios_media(db)

    assert message.data == "The media is missing"
    assert message.file_size == 4096


def test_ios_file_in_the_backup_has_its_recorded_size(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / IOS_MEDIA_FOLDER / "Message" / IOS_LOCAL_PATH
    path.parent.mkdir(parents=True)
    path.write_bytes(b"jpeg")
    db = _ios_db(IOS_MEDIA_COLUMNS + ", ZFILESIZE INTEGER", (7, IOS_LOCAL_PATH, None, None, None, None, 4096))

    message = _ios_media(db)

    assert message.mime == "image/jpeg"
    # What WhatsApp recorded, not the four bytes on disk.
    assert message.file_size == 4096


def test_ios_table_without_the_column_leaves_the_size_empty(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    db = _ios_db(IOS_MEDIA_COLUMNS, (7, IOS_LOCAL_PATH, None, None, None, None))

    with caplog.at_level("INFO"):
        message = _ios_media(db)

    assert message.media is True
    assert message.file_size is None
    assert "ZWAMEDIAITEM has no ZFILESIZE column; file_size is left null." in caplog.text


# The JSON

def test_file_size_is_written_and_read_back():
    _, message = _collection(Device.ANDROID, 1)
    message.file_size = 2048

    written = message.to_json()

    assert written["file_size"] == 2048
    assert Message.from_json(written).file_size == 2048


def test_message_without_media_writes_a_null_file_size():
    _, message = _collection(Device.ANDROID, 1)

    assert message.to_json()["file_size"] is None
