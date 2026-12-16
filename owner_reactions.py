"""Reaction configuration tools for an explicitly trusted owner's MCP session."""
import json
import os
import re
import secrets
import tempfile


def _private_windows_path(path):
    import win32api
    import win32con
    import win32security as security

    descriptor = security.GetFileSecurity(str(path), security.OWNER_SECURITY_INFORMATION |
                                          security.DACL_SECURITY_INFORMATION)
    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        user, _ = security.GetTokenInformation(token, security.TokenUser)
    finally:
        token.Close()
    trusted = {security.ConvertSidToStringSid(user), 'S-1-5-18', 'S-1-5-32-544'}
    acl = descriptor.GetSecurityDescriptorDacl()
    if acl is None or security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner()) not in trusted:
        return False
    for index in range(acl.GetAceCount()):
        header, _, sid = acl.GetAce(index)
        if header[0] != security.ACCESS_ALLOWED_ACE_TYPE or security.ConvertSidToStringSid(sid) not in trusted:
            return False
    return True


def load_owner_token(config_dir):
    if os.name == 'nt' and not _private_windows_path(config_dir):
        raise ValueError('Unsafe reaction owner token directory')
    path = config_dir / 'reaction-owner-token'
    if not path.exists():
        # Publish only a complete credential, even across a concurrent first start.
        with tempfile.NamedTemporaryFile(mode='w', dir=config_dir) as tmp:
            tmp.write(secrets.token_urlsafe(32) + '\n')
            tmp.flush()
            os.fsync(tmp.fileno())
            try:
                os.link(tmp.name, path)
            except FileExistsError:
                pass
    private = _private_windows_path(path) if os.name == 'nt' else not (path.stat().st_mode & 0o077)
    if path.is_symlink() or not private:
        raise ValueError('Unsafe reaction owner token file')
    token = path.read_text().strip()
    if not token:
        raise ValueError('Empty reaction owner token')
    return token


def tool(name, description, properties, required):
    return {'name': name, 'description': description, 'inputSchema': {
        'type': 'object', 'properties': properties, 'required': required, 'additionalProperties': False}}


STR = {'type': 'string'}
BOOL = {'type': 'boolean'}
TOOLS = [
    tool('reaction_status', 'List registered reaction agents, installed backends, accounts and rules.', {}, []),
    tool('reaction_save_agent', 'Register or update a reaction agent only when the owner asks for a reaction agent. '
         'Simply connecting a client to Social MCP Hub requires no registration.',
         {**{key: STR for key in ('id', 'name', 'backend', 'model', 'owner_instructions', 'boundary_instructions')},
          'working_directory': {'type': 'string', 'description': 'Isolated /work or /work/<granted document alias>.'},
          'effort': {'enum':['low','medium','high']}, 'allow_history': BOOL, 'private_terms': {'type': 'array', 'items': STR, 'maxItems': 100},
          'document_scopes': {'type': 'array', 'maxItems': 16, 'items': {'type': 'object',
              'properties': {'alias': STR, 'path': STR, 'operations': {'type': 'array',
                             'items': {'enum': ['read','create','edit']}}},
              'required': ['alias','path','operations'], 'additionalProperties': False}}},
         ['id', 'name', 'backend', 'model', 'owner_instructions']),
    tool('reaction_save_workspace', 'Create or update a shared file workspace in an owner session. '
         'Inspect the rules using its id before changing permissions.',
         {'id': STR, 'name': STR, 'working_directory': STR, 'document_scopes': {
             'type': 'array', 'maxItems': 16, 'items': {'type': 'object', 'properties': {
                 'alias': STR, 'path': STR, 'kind': {'enum': ['directory', 'file']},
                 'operations': {'type': 'array', 'items': {'enum': ['list','read','create','edit']}}},
                 'required': ['alias','path','operations'], 'additionalProperties': False}}},
         ['id','name','document_scopes']),
    tool('reaction_remove_workspace', 'Remove an unused file workspace.', {'id': STR}, ['id']),
    tool('reaction_remove_agent', 'Remove an agent on owner request and disable its rules.', {'id': STR}, ['id']),
    tool('reaction_set_rule', 'Set a reaction rule. Enable immediately only when the owner asks. '
         'Resolve the exact chat through the ordinary Social MCP Hub first. Empty chat_id selects all applicable chats.',
         {'account': STR, 'kind': {'enum': ['dm', 'mention']}, 'runner': STR, 'chat_id': STR,
          'workspace_id': {'type': 'string', 'description': 'Workspace ID or empty string for no files.'},
          'chat_label': STR, 'enabled': BOOL, 'action': {'enum': ['draft', 'reply']}, 'require_confirmation': BOOL},
         ['account', 'kind', 'runner', 'chat_id', 'action']),
]
CATALOG = {item['name']: item for item in TOOLS}


def configure(store, accounts, name, args):
    if not isinstance(name, str) or name not in CATALOG or not isinstance(args, dict):
        raise ValueError()
    schema = CATALOG[name]['inputSchema']
    if not set(schema['required']) <= args.keys() <= schema['properties'].keys():
        raise ValueError()
    for key, value in args.items():
        field = schema['properties'][key]
        if (field.get('type') == 'string' and not isinstance(value, str)
                or field.get('type') == 'boolean' and type(value) is not bool
                or 'enum' in field and value not in field['enum']):
            raise ValueError()
    if name == 'reaction_status':
        profiles = [{key: value for key, value in agent.items() if key != 'private_terms'} for agent in store.agents()]
        data = {'accounts': accounts, 'agents': profiles, 'backends': store.backends(),
                'allow_autonomous': store.allow_autonomous(), 'rules': store.rules(), 'workspaces': store.workspaces()}
    elif name == 'reaction_save_agent':
        store.save_agent(**args)
        data = {'saved': args['id']}
    elif name == 'reaction_save_workspace':
        store.save_workspace(**args)
        data = {'saved': args['id']}
    elif name == 'reaction_remove_workspace':
        store.remove_workspace(args['id'])
        data = {'removed': args['id']}
    elif name == 'reaction_remove_agent':
        store.remove_agent(args['id'])
        data = {'removed': args['id']}
    else:
        account = args['account']
        enabled = args.get('enabled', False)
        if (not re.fullmatch('[a-f0-9]{16}', account) or not re.fullmatch('(-?[0-9]{1,20})?', args['chat_id'])
                or (enabled and account not in {a['account'] for a in accounts})):
            raise ValueError()
        store.rule(**{**args, 'enabled': enabled})
        data = {'saved': True, 'enabled': enabled}
    return {'content': [{'type': 'text', 'text': json.dumps(data, ensure_ascii=False)}], 'structuredContent': data}
