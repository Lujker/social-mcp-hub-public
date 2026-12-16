"""Lossless MAX identifiers across the JSON/JavaScript boundary."""
import json
import re

MAX_SAFE = 2**53 - 1
DECIMAL = r'^-?(?:0|[1-9][0-9]*)$'
# Integer inputs in the MAX connector and hub tools. folder_id is an opaque string.
INTEGER_IDS = {'chat_id', 'user_id', 'sender_id', 'message_id', 'post_id', 'reply_to',
               'from_chat_id', 'to_chat_id', 'message_ids', 'answer_ids', 'user_ids'}


def _id_schema(node):
    if node.get('type') == 'integer':
        metadata = {k: node[k] for k in ('title', 'description', 'default') if k in node}
        integer = {k: v for k, v in node.items() if k not in metadata}
        integer['minimum'] = max(integer.get('minimum', -MAX_SAFE), -MAX_SAFE)
        integer['maximum'] = min(integer.get('maximum', MAX_SAFE), MAX_SAFE)
        return {**metadata, 'anyOf': [integer, {'type': 'string', 'pattern': DECIMAL}]}
    if 'anyOf' in node:
        return {**node, 'anyOf': [_id_schema(branch) for branch in node['anyOf']]}
    if 'items' in node:
        return {**node, 'items': _id_schema(node['items'])}
    return node


def expose_id_inputs(schema):
    properties = schema.get('properties', {})
    for key in INTEGER_IDS.intersection(properties):
        properties[key] = _id_schema(properties[key])


def _integer(value):
    if isinstance(value, str) and re.fullmatch(DECIMAL, value):
        return int(value)
    if type(value) in (float, int) and -MAX_SAFE <= value <= MAX_SAFE and value == int(value):
        return int(value)
    raise ValueError('Pass an exact MAX ID as a decimal string or a safe integer')


def upstream_ids(arguments):
    result = arguments.copy()
    for key in INTEGER_IDS.intersection(arguments):
        value = arguments[key]
        if key.endswith('_ids'):
            if not isinstance(value, list):
                raise ValueError('Expected an array of MAX IDs')
            result[key] = [_integer(item) for item in value]
        elif value is not None:
            result[key] = _integer(value)
    return result


def structured_ids(value, field=''):
    if isinstance(value, dict):
        return {key: structured_ids(item, key) for key, item in value.items()}
    if isinstance(value, list):
        return [structured_ids(item, field) for item in value]
    if (type(value) is int and abs(value) > MAX_SAFE and
            (field.endswith(('_id', '_ids')) or field in {'id', 'reply_to', 'read_up_to', 'missing', 'added'})):
        return str(value)
    return value


def expose_result_ids(result):
    original = result.get('structuredContent')
    exact = structured_ids(original)
    if exact == original:
        return
    result['structuredContent'] = exact
    # FastMCP mirrors a structured dict in its first TextContent for older clients.
    blocks = result.get('content', [])
    if blocks and blocks[0].get('type') == 'text':
        try:
            mirror = json.loads(blocks[0]['text'])
        except (ValueError, RecursionError):
            return
        if mirror == original:
            blocks[0]['text'] = json.dumps(exact, ensure_ascii=False)
