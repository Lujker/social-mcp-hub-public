"""Recognize replies to messages actually published by a reaction in this chat."""
import sqlite3
from contextlib import closing


def remember_reply(path, operation_id, message_id):
    if not message_id or not path.is_file():
        return
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""INSERT OR IGNORE INTO published_replies(account,chat_id,message_id,event_id)
                      SELECT account,chat_id,?,id FROM events WHERE operation_id=? AND action='reply'""",
                   (str(message_id), operation_id))


def is_published_reply(path, account, chat_id, message_id):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("""SELECT 1 FROM published_replies
                             WHERE account=? AND chat_id=? AND message_id=?""",
                          (account, str(chat_id), str(message_id))).fetchone() is not None
