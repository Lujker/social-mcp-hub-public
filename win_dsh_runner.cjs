// A single text-only request using the installed DSH provider, without its agent runtime.
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { randomUUID } = require('node:crypto');

async function generate(sdk, headers, input) {
  const connection = sdk.resolveAdapterOptions({ defaults: { thinking: 'disabled' }, maxTokens: 2048 });
  const adapter = new sdk.DeepSeekAdapter({
    options: () => connection,
    resolveAuth: async () => ({ headers }),
    resolveUserId: () => randomUUID(),
    prepareExtensions: async () => ({ fields: {}, accept: async () => {} }),
  });
  let output = '';
  let stopped = false;
  for await (const chunk of adapter.stream({
    provider: 'social-hub', model: input.model, system: input.instructions,
    messages: [{ role: 'user', content: [{ type: 'text', text: JSON.stringify(input.event) }] }],
    maxTokens: 2048, signal: AbortSignal.timeout(90000),
  })) {
    if (chunk.type === 'tool-call-delta') throw new Error('Unexpected tool call');
    if (chunk.type === 'text-delta') output += chunk.text;
    if (output.length > 16000) throw new Error('Response too long');
    if (chunk.type === 'finish') stopped = chunk.reason.kind === 'stop';
  }
  if (!stopped || !output.trim()) throw new Error('Incomplete response');
  return output.trim();
}

async function main() {
  const root = path.join(path.dirname(process.execPath), 'node_modules', '@deepseek-ai', 'dsh', 'node_modules', '@deepseek-ai');
  const load = name => import(pathToFileURL(path.join(root, name, 'lib', 'index.js')).href);
  const [{ Context }, { LocalCredentialProvider }, { DeepSeekAccount }, sdk] = await Promise.all([
    load('cordis'), load('dsh-credentials-local'), load('dsh-deepseek-account'), load('dsh-llm-deepseek'),
  ]);
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  const input = JSON.parse(Buffer.concat(chunks).toString('utf8'));
  const ctx = new Context();
  try {
    await ctx.plugin(LocalCredentialProvider, { watch: false });
    // Resolve only the account's inference grant; do not initialize account management or mutate it.
    const account = await DeepSeekAccount.prototype.resolveToken.call(
      { closed: false, removing: undefined, inferenceOrigin: 'https://api.deepseek.com', ctx }, sdk.PUBLIC_BASE_URL);
    const key = account ? undefined : (await ctx.credentials.resolve('DEEPSEEK_API_KEY'))?.value;
    if (!account && !key) throw new Error('Missing model credential');
    const headers = account ? { 'x-dsh-auth-token': account } : { 'x-api-key': key };
    process.stdout.write(await generate(sdk, headers, input));
  } finally {
    await ctx.fiber.dispose();
  }
}

if (require.main === module) main().catch(() => { process.stderr.write('DSH model request failed\n'); process.exitCode = 1; });
module.exports = { generate };
