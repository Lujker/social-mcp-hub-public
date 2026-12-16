"""Broker checks for documents and returned text in external-facing reactions."""
import ipaddress
import re
import socket
import unicodedata


def _normalized(text):
    return ''.join(ch for ch in unicodedata.normalize('NFKC', text).casefold()
                   if unicodedata.category(ch) != 'Cf')


_EMAIL = re.compile(r'(?<![\w.+-])[\w.+-]+@[\w.-]+\.[\w-]+')
_PHONE = re.compile(r'(?<!\w)\+?\d(?:[ ().-]*\d){9,14}(?!\w)')
_PATH = re.compile(r'(?:[a-z]:[\\/]|\\\\\w|(?:^|[\s\x22\x27(])(?:~?/)(?:home|users|mnt|root|etc|proc|run|var|private)(?:/|\b))')
_V4 = re.compile(r'(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?!\w|\.\d)')
_V6 = re.compile(r'(?<![\da-f:])[\da-f:.]*:[\da-f:.]*:[\da-f:.]*(?![\da-f:])')


def private_output_reason(text, private_terms):
    """Match literal private identifiers; prose classifications belong to the owner policy."""
    folded = _normalized(text)
    if any(_normalized(value) in folded for value in private_terms if value.strip()):
        return True
    host = _normalized(socket.gethostname())
    if host and re.search(r'(?<!\w)' + re.escape(host) + r'(?!\w)', folded):
        return True
    if _EMAIL.search(folded) or _PHONE.search(folded) or _PATH.search(folded):
        return True
    for pattern in (_V4, _V6):
        for match in pattern.finditer(folded):
            try:
                ipaddress.ip_address(match[0].rstrip('.'))
            except ValueError:
                continue
            return True
    return False


def document_request(decision):
    if not isinstance(decision, dict) or decision.get('action') != 'document':
        return None
    operation = decision.get('operation')
    fields = {'action', 'operation', 'alias', 'filename'}
    if operation in ('create', 'edit'):
        fields.add('text')
    if (operation not in ('list', 'read', 'create', 'edit') or set(decision) != fields
            or any(not isinstance(decision[key], str) for key in fields)
            or not 1 <= len(decision['alias']) <= 128 or not 1 <= len(decision['filename']) <= 256
            or len(decision.get('text', '')) > 4000):
        raise ValueError('Некорректный запрос документа')
    return decision


def perform_document(job, request):
    from reaction_documents import access_document

    request = document_request(request)
    if request is None:
        raise ValueError('Ожидался запрос документа')
    terms = job['private_terms']
    if private_output_reason(request['filename'], terms) or private_output_reason(request.get('text', ''), terms):
        raise ValueError('Документ ограничен политикой конфиденциальности')
    result = access_document(job['document_scopes'], request['operation'], request['alias'],
                             request['filename'], request.get('text'))
    if private_output_reason(result, terms):
        raise ValueError('Документ ограничен политикой конфиденциальности')
    return result[:4000]
