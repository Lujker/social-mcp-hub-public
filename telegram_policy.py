"""Private, restart-safe messenger approval state for one running gateway."""
import json
import os
import re
import sqlite3
import uuid
from contextlib import closing

from max_ids import structured_ids, upstream_ids

# Verified operations of the pinned connector; new tools require classification.
READ_TOOLS = frozenset({
    'get_me', 'get_chats', 'list_chats', 'get_chat', 'get_messages', 'list_messages',
    'get_message_context', 'search_messages', 'list_contacts', 'search_contacts',
    'get_contact_ids', 'resolve_username', 'search_public_chats', 'list_post_comments',
})
WRITE_TOOLS = {'send_message', 'send_post_comment', 'send_pilot_report'}
TOOLS = READ_TOOLS | WRITE_TOOLS
MODES = ('confirm_each', 'autonomous')


def send_args(args):
    if set(args) - {'chat_id', 'message', 'account'} or args.get('account') not in (None, 'default'):
        raise ValueError()
    recipient = args.get('chat_id')
    if isinstance(recipient, str) and re.fullmatch('[1-9][0-9]{0,18}', recipient):
        recipient = int(recipient)
    if recipient != 'me' and not (type(recipient) is int and 0 < recipient < 2**63):
        raise ValueError()
    message = args.get('message')
    if not isinstance(message, str) or not message.strip() or len(message) > 4096:
        raise ValueError()
    return {'chat_id': recipient, 'message': message}


def comment_args(args):
    if set(args) != {'channel_id', 'post_id', 'message'}:
        raise ValueError()
    channel, post = args['channel_id'], args['post_id']
    if type(channel) is not int or not -(2**53) < channel < -1000000000000:
        raise ValueError()
    if type(post) is not int or not 0 < post < 2**31:
        raise ValueError()
    send_args({'chat_id': 'me', 'message': args['message']})
    return args


SEND_TOOLS = {
    'telegram': WRITE_TOOLS,
    'max': {'max_send_message', 'max_edit_message', 'max_send_comment', 'max_send_poll',
            'max_forward_messages', 'max_send_file'},
    'vk': {'send_self'},
    'whatsapp': {'send_to_self'},
}


# Explicit classification prevents a newly added connector method from bypassing the send policy.
PUBLIC_TOOLS = {
    'telegram': TOOLS,
    'vk': {'get_me', 'list_contacts', 'self_history', 'self_events'} | SEND_TOOLS['vk'],
    'whatsapp': {'get_me', 'list_contacts', 'get_history', 'get_events'} | SEND_TOOLS['whatsapp'],
    'max': SEND_TOOLS['max'] | {
        'max_get_me', 'max_list_chats', 'max_get_chat', 'max_list_folders', 'max_read_messages',
        'max_messages_around', 'max_get_messages', 'max_chat_timeline', 'max_search_messages',
        'max_search_chats', 'max_unread_summary', 'max_list_comments', 'max_list_members',
        'max_get_users', 'max_list_contacts', 'max_resolve_link', 'max_get_attachment_info',
        'max_download_media', 'max_wait_updates', 'max_get_reactions', 'max_search_by_phone', 'max_open_dialog',
    },
}


def outgoing_args(provider, tool, args):
    if provider == 'telegram':
        if tool == 'send_pilot_report':
            if (set(args) != {'chat_id', 'filename', 'sha256'} or type(args['chat_id']) is not int
                    or not 0 < args['chat_id'] < 2**63
                    or args['filename'] not in ('first-lesson-preview.csv', 'first-lesson-feedback.csv')
                    or not re.fullmatch('[a-f0-9]{64}', str(args['sha256']))):
                raise ValueError()
            return args
        if tool == 'social_reply_to_event':
            if (set(args) != {'chat_id', 'reply_to', 'message'} or type(args['chat_id']) is not int
                    or not 0 < abs(args['chat_id']) < 2**53 or type(args['reply_to']) is not int
                    or not 0 < args['reply_to'] < 2**31):
                raise ValueError()
            send_args({'chat_id': 'me', 'message': args['message']})
            return args
        return comment_args(args) if tool == 'send_post_comment' else send_args(args)
    if provider == 'max':
        # Keep the caller's original decimal strings for the panel and for lossless replay.
        normalized = upstream_ids(args)
        fields = {
            'max_send_message': ('chat_id text', 'reply_to notify markdown'),
            'max_edit_message': ('chat_id message_id text', 'markdown'),
            'max_send_comment': ('chat_id post_id text', 'reply_to markdown'),
            'max_send_poll': ('chat_id question answers', 'revote notify'),
            'max_forward_messages': ('from_chat_id message_ids to_chat_id', 'notify'),
            'max_send_file': ('chat_id path', 'caption kind reply_to duration_s'),
        }
        required, optional = (set(names.split()) for names in fields[tool])
        if not required <= args.keys() <= required | optional or any(args[key] is None for key in required):
            raise ValueError()
        if any(type(args[key]) is not bool for key in args.keys() & {'notify', 'revote', 'markdown'}):
            raise ValueError()
        if tool == 'max_forward_messages' and not 1 <= len(normalized['message_ids']) <= 20:
            raise ValueError()
        if tool == 'max_send_file':
            if not isinstance(args['path'], str) or not args['path'] or args.get('kind', 'auto') not in ('auto', 'photo', 'file', 'voice'):
                raise ValueError()
            caption = args.get('caption')
            if caption is not None and (not isinstance(caption, str) or len(caption) > 4000):
                raise ValueError()
            duration = args.get('duration_s')
            if duration is not None and (type(duration) not in (int, float) or not 0 < duration <= 3600):
                raise ValueError()
            if args.get('kind') == 'voice' and duration is None:
                raise ValueError()
        if tool == 'max_send_poll':
            answers = args['answers']
            if (not isinstance(answers, list) or not 2 <= len(answers) <= 10
                    or any(not isinstance(a, str) or not a.strip() or len(a) > 100 for a in answers)
                    or len({a.strip().casefold() for a in answers}) != len(answers)):
                raise ValueError()
        for key, limit in [('text', 4000), ('question', 300)]:
            if key in args and (not isinstance(args[key], str) or not args[key].strip() or len(args[key]) > limit):
                raise ValueError()
        return args
    text = args.get('text')
    if set(args) != {'text'} or not isinstance(text, str) or not text.strip() or len(text) > 4096:
        raise ValueError()
    if provider == 'vk' and (len(text) > 1024 or any(ord(char) < 32 for char in text)):
        raise ValueError()
    return args


def queued_request(row):
    # Old rows predate the unified queue. Preserve their identity and exact operation.
    if row['tool']:
        return row['tool'], json.loads(row['arguments'])
    if row['post_id'] is not None:
        return 'send_post_comment', {'channel_id': int(row['recipient']), 'post_id': row['post_id'],
                                     'message': row['message']}
    return 'send_message', {'chat_id': row['recipient'], 'message': row['message']}


class TelegramPolicy:
    def __init__(self, path):
        self.path = path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with closing(self.db()) as db, db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS modes (profile TEXT PRIMARY KEY, mode TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS pending (
                    id TEXT PRIMARY KEY, account TEXT NOT NULL, profile TEXT NOT NULL,
                    recipient TEXT NOT NULL, message TEXT NOT NULL
                );
            ''')

            columns = {row['name'] for row in db.execute('PRAGMA table_info(pending)')}
            if 'post_id' not in columns:
                db.execute('ALTER TABLE pending ADD COLUMN post_id INTEGER')
            for field in ('tool', 'arguments', 'source_text', 'origin'):
                if field not in columns:
                    db.execute(f'ALTER TABLE pending ADD COLUMN {field} TEXT')

    def db(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA secure_delete=ON')
        return db

    def mode(self, profile):
        with closing(self.db()) as db:
            row = db.execute('SELECT mode FROM modes WHERE profile=?', (profile,)).fetchone()
        return row[0] if row else 'confirm_each'

    def set_mode(self, profile, mode):
        if mode not in MODES:
            raise ValueError()
        with closing(self.db()) as db, db:
            db.execute('INSERT OR REPLACE INTO modes VALUES (?,?)', (profile, mode))

    def enqueue(self, account, profile, tool, args, *, operation_id=None, source_text=None, origin=None):
        ident = operation_id or uuid.uuid4().hex
        recipient = args.get('to_chat_id', args.get('chat_id', args.get('channel_id', 'me')))
        text = args.get('message', args.get('text', args.get('question', args.get('caption') or '')))
        with closing(self.db()) as db, db:
            db.execute('INSERT INTO pending (id,account,profile,recipient,message,post_id,tool,arguments,source_text,origin) '
                       'VALUES (?,?,?,?,?,?,?,?,?,?)', (ident, account, profile, str(recipient), text,
                       args.get('post_id') if tool == 'send_post_comment' else None, tool, json.dumps(args), source_text, origin))
        return ident

    def pending_count(self, *, telegram_only=False):
        query = 'SELECT COUNT(*) FROM pending'
        if telegram_only:
            query += " WHERE account = 'telegram' OR account GLOB 'telegram_*'"
        with closing(self.db()) as db:
            return db.execute(query).fetchone()[0]

    def pending(self, *, telegram_only=False):
        result = []
        with closing(self.db()) as db:
            for row in db.execute('SELECT * FROM pending ORDER BY rowid'):
                if telegram_only and row['account'].split('_')[0] != 'telegram':
                    continue
                tool, arguments = queued_request(row)
                recipient = row['recipient']
                if 'post_id' in arguments:
                    recipient = f"Канал {recipient}, пост {arguments['post_id']}"
                item = dict(id=row['id'], account=row['account'], recipient=recipient, text=row['message'])
                if not telegram_only:
                    # Only the worker provides source_text, even when an ordinary MAX send has reply_to.
                    origin = row['origin'] or ('reaction' if row['source_text'] is not None
                                               or tool == 'social_reply_to_event' else 'outbound')
                    item.update(tool=tool, arguments=structured_ids(arguments), origin=origin)
                    if row['source_text']:
                        item['source_text'] = row['source_text']
                result.append(item)
        return result

    def get(self, ident):
        with closing(self.db()) as db:
            return db.execute('SELECT * FROM pending WHERE id=?', (ident,)).fetchone()

    def remove(self, ident):
        with closing(self.db()) as db, db:
            if db.execute('DELETE FROM pending WHERE id=?', (ident,)).rowcount != 1:
                raise ValueError()

    @staticmethod
    def receipt(ident):
        result = {'status': 'pending', 'id': ident}
        return {'content': [{'type': 'text', 'text': json.dumps(result)}], 'structuredContent': result}
