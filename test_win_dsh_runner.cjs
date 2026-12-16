const assert = require('node:assert/strict');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { generate } = require('./win_dsh_runner.cjs');

(async () => {
  const root = path.join(path.dirname(process.execPath), 'node_modules', '@deepseek-ai', 'dsh', 'node_modules', '@deepseek-ai');
  const sdk = await import(pathToFileURL(path.join(root, 'dsh-llm-deepseek', 'lib', 'index.js')).href);
  let called = false;
  global.fetch = async (url, request) => {
    called = true;
    assert.equal(url, 'https://api.deepseek.com/anthropic/v1/messages');
    assert.equal(request.redirect, 'error');
    assert.equal(request.headers['x-dsh-auth-token'], 'fixture');
    const body = JSON.parse(request.body);
    assert.equal(body.model, 'deepseek-flash');
    assert.equal(body.system, 'instruction');
    assert.equal(Object.hasOwn(body, 'tools'), false);
    assert.match(JSON.stringify(body.messages), /synthetic/);
    return new Response([
      'event: message_start\ndata: {"type":"message_start","message":{"id":"a","model":"deepseek-flash","usage":{"input_tokens":1,"output_tokens":0}}}',
      'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
      'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"{\\"action\\":\\"skip\\"}"}}',
      'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}',
      'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}',
      'event: message_stop\ndata: {"type":"message_stop"}', '',
    ].join('\n\n'), { status: 200, headers: { 'content-type': 'text/event-stream' } });
  };
  const result = await generate(sdk, { 'x-dsh-auth-token': 'fixture' },
    { model: 'deepseek-flash', instructions: 'instruction', event: { message: 'synthetic' } });
  assert.equal(result, '{"action":"skip"}');
  assert.equal(called, true);
  console.log('DSH text-only HTTP contract passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
