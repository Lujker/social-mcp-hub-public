#!/usr/bin/env node
// Harness-neutral MCP bridge: newline-delimited JSON-RPC on stdio
// <-> local Social MCP Hub over streamable HTTP with the bearer token read from a private file.
// No harness-specific paths, no secret in any config file.

import { homedir } from 'node:os';
import { readFileSync } from 'node:fs';
import { createInterface } from 'node:readline';

const HOME = homedir();
const TOKEN_FILE = process.env.SOCIAL_MCP_TOKEN_FILE || `${HOME}/.config/social-mcp-hub/hub-token`;
const URL_ = process.env.SOCIAL_MCP_URL || 'http://127.0.0.1:18880/mcp';
// A client can discard its server environment when importing a registration.
if (process.argv.includes('--reader') &&
    (!process.env.SOCIAL_MCP_TOKEN_FILE || !/^http:\/\/127\.0\.0\.1:[0-9]+\/profiles\/reader\/mcp$/.test(URL_))) {
  console.error('social-hub-bridge: --reader requires a token file and the local reader endpoint');
  process.exit(1);
}
// Must exceed the longest server-side long-poll (e.g. wait_for_new_message).
const REQUEST_TIMEOUT_MS = Number(process.env.SOCIAL_MCP_TIMEOUT_MS) || 130000;
// On stdin close, give in-flight calls this long, then abort and exit.
const DRAIN_MS = Number(process.env.SOCIAL_BRIDGE_DRAIN_MS) || 1500;

let token;
try {
  token = readFileSync(TOKEN_FILE, 'utf8').trim();
} catch (err) {
  console.error(`social-hub-bridge: cannot read token file ${TOKEN_FILE}: ${err.message}`);
  process.exit(1);
}
if (!token) {
  console.error(`social-hub-bridge: token file ${TOKEN_FILE} is empty`);
  process.exit(1);
}

const send = (obj) => {
  try {
    process.stdout.write(`${JSON.stringify(obj)}\n`);
  } catch {
    /* harness closed the pipe */
  }
};
const sendError = (msg, message) => {
  if (msg && msg.id !== undefined) {
    send({ jsonrpc: '2.0', id: msg.id, error: { code: -32603, message } });
  }
};

process.stdout.on('error', () => {});
process.stderr.on('error', () => {});

let sessionId = null;
const inflight = new Set(); // AbortControllers of running requests

function describeFetchError(err, reason) {
  if (reason.text) return reason.text;
  const cause = err && err.cause && (err.cause.code || err.cause.message);
  return `${(err && err.message) || err}${cause ? ` (${cause})` : ''}`;
}

async function emitEventStream(res, msg) {
  // Incremental SSE parse: events end with a blank line, data may span lines.
  const decoder = new TextDecoder();
  let buf = '';
  let emitted = 0;
  const handleBlock = (block) => {
    const data = [];
    for (const line of block.split(/\r?\n/)) {
      if (!line.startsWith('data:')) continue;
      data.push(line.slice(5).replace(/^ /, ''));
    }
    if (!data.length) return;
    const payload = data.join('\n').trim();
    if (!payload || payload === '[DONE]') return;
    try {
      send(JSON.parse(payload));
      emitted += 1;
    } catch {
      /* ignore malformed event payloads */
    }
  };
  for await (const chunk of res.body) {
    buf += decoder.decode(chunk, { stream: true });
    for (;;) {
      const m = buf.match(/\r?\n\r?\n/);
      if (!m) break;
      handleBlock(buf.slice(0, m.index));
      buf = buf.slice(m.index + m[0].length);
    }
  }
  buf += decoder.decode();
  if (buf.trim()) handleBlock(buf);
  if (!emitted && msg.id !== undefined) {
    sendError(msg, `social-hub-bridge: empty event stream (HTTP ${res.status})`);
  }
}

async function forward(line) {
  let msg;
  try {
    msg = JSON.parse(line);
  } catch {
    return;
  }
  const headers = {
    'content-type': 'application/json',
    accept: 'application/json, text/event-stream',
    authorization: `Bearer ${token}`,
  };
  if (sessionId) headers['mcp-session-id'] = sessionId;

  const ac = new AbortController();
  const reason = { text: '' };
  inflight.add(ac);
  const timer = setTimeout(() => {
    reason.text = `request timed out after ${REQUEST_TIMEOUT_MS} ms on ${URL_}`;
    ac.abort();
  }, REQUEST_TIMEOUT_MS);
  timer.unref?.();

  try {
    let res;
    try {
      res = await fetch(URL_, { method: 'POST', headers, body: JSON.stringify(msg), signal: ac.signal });
    } catch (err) {
      if (reason.text) {
        sendError(msg, `social-hub-bridge: ${reason.text}`);
        return;
      }
      sendError(msg, `social-hub-bridge: ${describeFetchError(err, reason)} (is the local service on ${URL_} running?)`);
      return;
    }
    const sid = res.headers.get('mcp-session-id');
    if (sid) sessionId = sid;

    const contentType = res.headers.get('content-type') || '';
    if (contentType.includes('text/event-stream') && res.body) {
      try {
        await emitEventStream(res, msg);
      } catch (err) {
        sendError(msg, `social-hub-bridge: ${describeFetchError(err, reason)}`);
      }
      return;
    }

    let text;
    try {
      text = await res.text();
    } catch (err) {
      sendError(msg, `social-hub-bridge: ${describeFetchError(err, reason)}`);
      return;
    }
    if (!text.trim()) {
      if (!res.ok) sendError(msg, `social-hub-bridge: HTTP ${res.status} with empty body`);
      return; // 202 Accepted for notifications
    }
    try {
      send(JSON.parse(text));
    } catch {
      if (res.status === 401) {
        sendError(msg, `social-hub-bridge: unauthorized - check the token in ${TOKEN_FILE}`);
      } else {
        const st = res.statusText ? ` ${res.statusText}` : '';
        sendError(msg, `social-hub-bridge: non-JSON response (HTTP ${res.status}${st})`);
      }
    }
  } finally {
    clearTimeout(timer);
    inflight.delete(ac);
  }
}

const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
const pending = new Set();
rl.on('line', (line) => {
  if (!line.trim()) return;
  const job = forward(line).catch((err) => {
    console.error(`social-hub-bridge: ${err.message || err}`);
  });
  pending.add(job);
  void job.finally(() => pending.delete(job));
});

let closing = false;
async function shutdown(code = 0) {
  if (closing) return;
  closing = true;
  // Let in-flight requests finish, but never linger: harnesses kill us after a few seconds.
  let drain;
  try {
    await Promise.race([
      Promise.allSettled([...pending]),
      new Promise((resolve) => {
        drain = setTimeout(resolve, DRAIN_MS);
      }),
    ]);
  } finally {
    clearTimeout(drain);
  }
  for (const ac of inflight) {
    try {
      ac.abort();
    } catch {
      /* already settled */
    }
  }
  process.exit(code);
}

rl.on('close', () => void shutdown(0));
process.on('SIGTERM', () => void shutdown(0));
process.on('SIGINT', () => void shutdown(0));
