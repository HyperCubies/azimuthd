// Cortex public-group filesystem fence for native DSH.
//
// The deny list and allow roots are computed once by the host policy
// (`cortex_qq.native_policy._public_filesystem_permissions`, the same source
// Codex's public profile consumes) and handed to this plugin as a JSON file.
// This module only applies that decision to the model-facing read surface:
// every `ctx.fs` read path (read/read_image/glob/grep/list/stat) refuses a
// canonical target under a denied root, matching the bwrap mount masks the
// same policy produces for shell children.
export const name = 'cortex-public-fence';
export const inject = ['fs'];

import { readFileSync, realpathSync } from 'node:fs';
import { resolve as resolvePath } from 'node:path';
import { FsError } from '__CORTEX_FS_MODULE__';

function normalize(path) {
  return path.length > 1 && path.endsWith('/') ? path.slice(0, -1) : path;
}

export function apply(ctx, config) {
  if (!config || typeof config.maskFile !== 'string' || !config.maskFile) {
    throw new Error('cortex-public-fence: maskFile is required');
  }
  const spec = JSON.parse(readFileSync(config.maskFile, 'utf8'));
  const deny = (spec.deny ?? []).map(normalize).filter((p) => p.startsWith('/'));
  const allow = (spec.allow ?? []).map(normalize).filter((p) => p.startsWith('/'));
  const workspace = normalize(String(config.workspace || ''));

  const under = (path, root) => path === root || path.startsWith(root === '/' ? '/' : root + '/');

  function isDenied(candidate) {
    if (typeof candidate !== 'string' || !candidate.startsWith('/')) return false;
    const path = normalize(candidate);
    if (allow.some((root) => under(path, root))) return false;
    return deny.some((root) => under(path, root));
  }

  function realpathOrSelf(path) {
    try {
      return realpathSync(path);
    } catch (_missing) {
      return path;
    }
  }

  function denyPath(candidate, action) {
    if (!isDenied(candidate)) return;
    throw new FsError(
      `cannot ${action} "${candidate}": file access denied under public-group isolation`,
      'FS_SANDBOX_DENIED',
    );
  }

  const fs = ctx.fs;
  const targetPath = (target) => {
    const path = typeof fs.processPath === 'function' ? fs.processPath(target) : target?.displayPath;
    return typeof path === 'string' ? path : String(path ?? '');
  };
  const checkTarget = (target, action) => denyPath(targetPath(target), action);
  const checkRawPath = (path, action, opts) => {
    const base = typeof opts?.cwd === 'string' && opts.cwd ? opts.cwd : workspace;
    const absolute = resolvePath(base, String(path));
    denyPath(absolute, action);
    denyPath(realpathOrSelf(absolute), action);
  };

  const direct = {
    stat: ['stat'],
    listDir: ['list'],
    readText: ['read'],
    streamText: ['read'],
    readBytes: ['read'],
    readByteRange: ['read'],
    watch: ['watch'],
  };
  for (const [method, [action]] of Object.entries(direct)) {
    const original = fs[method];
    if (typeof original !== 'function') continue;
    const bound = original.bind(fs);
    fs[method] = (...args) => {
      checkTarget(args[0], action);
      return bound(...args);
    };
  }
  const originalLstat = fs.lstat;
  if (typeof originalLstat === 'function') {
    const bound = originalLstat.bind(fs);
    fs.lstat = (path, opts, signal) => {
      checkRawPath(path, 'stat', opts);
      return bound(path, opts, signal);
    };
  }
}
