"""Owner-only stdio MCP for the native Social MCP Hub panel."""
from pathlib import Path
from typing import Literal

import aiohttp
from mcp.server.mcpserver import MCPServer

PANEL = 'http://127.0.0.1:18881'
GATEWAY = 'http://127.0.0.1:18880'
PASSWORD = Path.home() / '.config/social-mcp-hub/hub-admin-password'
mcp = MCPServer('Social Hub administration')

Section = Literal['connections', 'tasks', 'agents', 'reactions', 'expectations', 'sends/policy', 'operations']


async def request(path, data=None, *, gateway=False):
    password = PASSWORD.read_text(encoding='utf-8-sig').strip()
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True),
                                     timeout=aiohttp.ClientTimeout(total=130)) as session:
        headers = {'Origin': PANEL}
        if gateway:
            headers = {'Authorization': 'Bearer ' + password}
        else:
            async with session.post(PANEL + '/api/unlock', json={'password': password},
                                    headers=headers, allow_redirects=False) as response:
                if response.status != 200:
                    raise ValueError(f'Panel sign-in failed (HTTP {response.status})')
        try:
            async with session.request('GET' if data is None else 'POST',
                                       (GATEWAY if gateway else PANEL) + '/api/' + path,
                                       headers=headers, json=data, allow_redirects=False) as response:
                if response.status != 200:
                    raise ValueError(f'Operation rejected (HTTP {response.status})')
                result = await response.json()
                # Private terms are entered by the owner in the local panel.
                for agent in result.get('agents', []) if isinstance(result, dict) else ():
                    agent.pop('private_terms', None)
                return result
        finally:
            if not gateway:
                try:
                    async with session.post(PANEL + '/api/logout', json={}, headers=headers, allow_redirects=False):
                        pass
                except (aiohttp.ClientError, TimeoutError):
                    pass


@mcp.tool()
async def panel_read(section: Section) -> dict:
    """Inspect connected accounts, tasks/runs, agents/workspaces, reactions, expectations, approvals or operations."""
    return await request(section)


@mcp.tool()
async def manage_task(action: Literal['save', 'remove', 'pause', 'resume', 'run', 'preview', 'preview-crm', 'install-crm-pilot'],
                      fields: dict) -> dict:
    """Use id for run/pause/resume/remove. Save requires id, name, runner, instruction, schedule and timezone;
    optional workspace_id, enabled, catch_up, send_mode (none/confirm/auto) and dialog_config (mode: finish/collect/dialog, question, prompt, participant_grant: boolean for verified task recipients with auto sends, report_mode: none/summary/immediate/alerts_digest, report_account: Telegram profile ID, report_recipient: numeric user ID; waiting limits are specified in prompt; model and effort come from runner).
    Preview takes schedule and timezone. Install-crm-pilot accepts filial_id (positive integer) and
    branch_name, or {} for the legacy pilot. A newly installed task is paused. Use preview-crm
    with the task id to check the CRM cohort without sending, even if the task is enabled. Inspect panel_read(tasks) for IDs and schedule shapes."""
    if action == 'preview':
        return await request('tasks/preview', fields)
    return await request('tasks', {**fields, 'op': action})


@mcp.tool()
async def manage_profile(action: Literal['save_agent', 'remove_agent', 'save_workspace', 'remove_workspace'],
                         fields: dict) -> dict:
    """Inspect panel_read(agents) for existing IDs, catalog and values. Remove takes id.
    Agent fields: id,name,backend,model,effort,owner_instructions,boundary_instructions,allow_history,document_scopes,
    private_terms,working_directory. Workspace fields: id,name,document_scopes,working_directory."""
    return await request('agents', {**fields, 'op': action})


@mcp.tool()
async def manage_reaction(action: Literal['rule', 'remove_rule', 'settings'], fields: dict) -> dict:
    """Set a rule with account,kind (dm/mention),chat_id,runner,enabled,action (draft/reply),
    require_confirmation and optional workspace_id. Remove uses account,kind,chat_id. Settings uses allow_autonomous."""
    return await request('reactions', {**fields, 'op': action})


@mcp.tool()
async def set_send_mode(account: str, mode: Literal['confirm_each', 'autonomous']) -> dict:
    """Change this account's general mode only on explicit owner request. Account is the connector name."""
    return await request('sends/mode', {'account': account, 'mode': mode})


@mcp.tool()
async def decide_send(id: str, decision: Literal['approve', 'reject']) -> dict:
    """Review panel_read(sends/policy) first. Approve sends the exact pending item. Requires explicit owner decision."""
    return await request('sends/decision', {'id': id, 'decision': decision})


@mcp.tool()
async def resolve_answer(account: str, provider: str, chat_id: str, user_id: str, message_id: str, op_id: str) -> dict:
    """Attach an ambiguous incoming answer to a candidate question from panel_read(expectations)."""
    return await request('expectations', dict(account=account, provider=provider, chat_id=chat_id,
                                               user_id=user_id, message_id=message_id, op_id=op_id))


@mcp.tool()
async def start_test_survey(proof_id: str, run_id: str) -> dict:
    """Start an automatic Telegram test in exactly one private conversation, with no manager notifications.
    Verify the requested Telegram username via social-hub resolve_username and match its numeric user ID to
    a matched direct expectation in panel_read(expectations). Pass that op_id as proof_id. Supply a fresh
    UUID4 hex as run_id and keep the same run_id for retries. Sends immediately."""
    return await request('survey-test/start', {'proof_id': proof_id, 'run_id': run_id}, gateway=True)


@mcp.tool()
async def test_survey_status(run_id: str) -> dict:
    """Read the progress of one test survey by its original run_id."""
    return await request('survey-test/status', {'run_id': run_id}, gateway=True)


@mcp.tool()
async def cancel_test_survey(run_id: str) -> dict:
    """Stop further messages for one survey run. An already delivered message stays in the conversation."""
    return await request('survey-test/cancel', {'run_id': run_id}, gateway=True)


@mcp.tool()
async def manage_task_dialog(action: Literal['start', 'status', 'list', 'revoke', 'authorize'], fields: dict) -> dict:
    """Start an owner-only private test with task_id, proof_id and run_id (UUID hex). Test reports stay local.
    List with {}, status with run_id; revoke with task_id to stop permission for the scenario. Authorize with task_id to restore permission for future runs."""
    return await request('task-dialog/' + action, fields)


if __name__ == '__main__':
    mcp.run()
