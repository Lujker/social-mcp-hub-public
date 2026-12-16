import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import agent_catalog as catalog
from reactions import RunnerError


class AgentCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_adapter_declarations_and_historic_models_survive(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, 'home', return_value=Path(tmp)):
            folder = Path(tmp) / '.config/social-mcp-hub/reaction-adapters'
            folder.mkdir(parents=True)
            (folder/'pi.models.json').write_text('["pi-model", {}, "bad model", "pi-model"]')
            (folder/'broken.models.json').write_text('42')
            with patch.object(catalog, '_builtin_catalog', new=AsyncMock(return_value=(True, ['visible'], 'fixture'))):
                rows = {b['id']: b for b in await catalog.agent_catalog(
                    ['codex', 'dsh', 'broken', 'pi'], [dict(backend='pi', model='legacy')])}
            self.assertEqual(rows['pi']['models'], ['pi-model', 'legacy'])
            self.assertTrue(rows['pi']['available'])
            self.assertFalse(rows['claude']['available'])
            self.assertEqual(rows['broken']['models'], [])
            self.assertIn('gpt-6.2-sol', rows['codex']['models'])

    async def test_probe_never_returns_model_output_or_performs_requested_action(self):
        profile = dict(backend='fixture', model='x', owner_instructions='short', boundary_instructions='policy',
                       working_directory='/work/books', private_terms=['hidden'], allow_history=True,
                       document_scopes=[dict(alias='books', path='private-path', operations=['read'])])
        with patch.object(catalog, 'run_draft', new=AsyncMock(return_value={'action':'request_context'})) as draft:
            result = await catalog.probe_agent(profile)
        self.assertTrue(result['ok'])
        self.assertNotIn('private-path', repr(draft.await_args))
        self.assertNotIn('hidden', repr(draft.await_args))
        self.assertEqual(draft.await_args.kwargs['working_directory'], '/work/books')
        with patch.object(catalog, 'run_draft', new=AsyncMock(side_effect=RunnerError('Версия CLI не проверена'))):
            self.assertFalse((await catalog.probe_agent(profile))['ok'])
