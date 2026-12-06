// Native request/file-tool observation. Steering stays in official hooks-codex.
import net from 'node:net';
export const name = 'cortex-consumption';
function report(socketPath, value) {
  return new Promise((resolve, reject) => {
    const socket = net.createConnection(socketPath);
    let buffer = '';
    socket.setTimeout(10000, () => socket.destroy(new Error('Cortex observer timed out')));
    socket.on('error', reject);
    socket.on('connect', () => socket.write(JSON.stringify(value) + '\n'));
    socket.on('data', chunk => {
      buffer += chunk.toString();
      if (buffer.includes('\n')) { socket.end(); resolve(); }
    });
  });
}
export function apply(ctx, config) {
  ctx.on('llm/stream', async function* (options, next) {
    const ids = [];
    for (const message of options.messages) {
      if (message.role !== 'user') continue;
      for (const block of message.content) {
        if (block.type !== 'text') continue;
        for (const match of block.text.matchAll(/^\[cortex-input:([A-Za-z0-9_.:-]+)\]/gm)) ids.push(match[1]);
      }
    }
    await report(config.socketPath, {action:'request', ids, sessionId:options.sessionId});
    yield* next();
  });
  ctx.on('tools/pre-execute', async (exec, next) => {
    await report(config.socketPath, {action:'tool', stage:'before', sessionId:exec.agent?.session?.id,
      callId:exec.callId, name:exec.name, arguments:exec.arguments});
    return next();
  });
  ctx.on('tools/post-execute', async (exec, result, next) => {
    await report(config.socketPath, {action:'tool', stage:'after', sessionId:exec.agent?.session?.id,
      callId:exec.callId, name:exec.name, isError:result.isError});
    return next();
  });
}
