// Serve only files confined to a composition, block external requests, and record loaded dependencies.
const crypto = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');

const types = {
  '.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.mjs': 'text/javascript',
  '.json': 'application/json', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png',
  '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp', '.woff2': 'font/woff2',
  '.woff': 'font/woff', '.ttf': 'font/ttf', '.otf': 'font/otf',
  '.mp4': 'video/mp4', '.webm': 'video/webm',
};

function toRelPosix(root, file) {
  return path.relative(root, file).split(path.sep).join('/');
}

function sha256FileSync(filePath) {
  const hash = crypto.createHash('sha256');
  const fd = fs.openSync(filePath, 'r');
  try {
    const buffer = Buffer.allocUnsafe(1024 * 1024);
    while (true) {
      const read = fs.readSync(fd, buffer, 0, buffer.length, null);
      if (read <= 0) break;
      hash.update(read === buffer.length ? buffer : buffer.subarray(0, read));
    }
  } finally {
    fs.closeSync(fd);
  }
  return hash.digest('hex');
}

function safeRequestedRelPath(root, pathname) {
  try {
    const decoded = decodeURIComponent(pathname || '/');
    const resolved = path.resolve(root, '.' + decoded);
    if (!resolved.startsWith(root + path.sep)) return null;
    return toRelPosix(root, resolved);
  } catch {
    return null;
  }
}

function asset(root, pathname, rangeHeader) {
  if (pathname === '/favicon.ico') return {status: 204};
  try {
    const file = fs.realpathSync(path.resolve(root, '.' + decodeURIComponent(pathname)));
    if (!file.startsWith(root + path.sep)) return {status: 403};
    const stat = fs.statSync(file);
    if (!stat.isFile()) return {status: 404, missingRel: safeRequestedRelPath(root, pathname)};
    const headers = {
      'Content-Type': types[path.extname(file).toLowerCase()] || 'application/octet-stream',
      'Accept-Ranges': 'bytes',
      'Cache-Control': 'no-store',
    };
    const rel = toRelPosix(root, file);
    const range = /^bytes=(\d+)-(\d*)$/.exec(rangeHeader || '');
    if (!range) return {status: 200, headers: {...headers, 'Content-Length': stat.size}, file, rel};
    const start = Number(range[1]);
    const end = Math.min(stat.size - 1, range[2] ? Number(range[2]) : stat.size - 1);
    if (start > end) return {status: 416, headers: {'Content-Range': `bytes */${stat.size}`, 'Cache-Control': 'no-store'}, rel};
    return {
      status: 206, file, rel, range: {start, end},
      headers: {...headers, 'Content-Range': `bytes ${start}-${end}/${stat.size}`, 'Content-Length': end - start + 1},
    };
  } catch {
    return {status: 404, missingRel: safeRequestedRelPath(root, pathname)};
  }
}

async function openAssets(work) {
  const root = fs.realpathSync(work);
  const loadedFiles = new Map();
  const missingPaths = new Set();

  const recordDependency = (result) => {
    if (result.file && result.rel && (result.status === 200 || result.status === 206)) {
      if (!loadedFiles.has(result.rel)) {
        try {
          loadedFiles.set(result.rel, sha256FileSync(result.file));
        } catch {
          // If hashing fails due to concurrent removal, mark sentinel so Python detects mismatch.
          loadedFiles.set(result.rel, '');
        }
      }
    } else if (result.status === 404 && result.missingRel) {
      missingPaths.add(result.missingRel);
    }
  };

  const server = http.createServer((request, response) => {
    const pathname = new URL(request.url, 'http://localhost').pathname;
    const result = asset(root, pathname, request.headers.range);
    recordDependency(result);
    response.writeHead(result.status, result.headers);
    if (!result.file || request.method === 'HEAD') response.end();
    else fs.createReadStream(result.file, result.range).on('error', () => response.destroy()).pipe(response);
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  const origin = `http://127.0.0.1:${server.address().port}`;
  return {
    origin,
    resetDependencies() {
      loadedFiles.clear();
      missingPaths.clear();
    },
    getDependencies() {
      const files = [...loadedFiles.entries()]
        .sort((a, b) => a[0].localeCompare(b[0]))
        .map(([relPath, sha256]) => ({path: relPath, sha256}));
      const missing = [...missingPaths].sort((a, b) => a.localeCompare(b));
      return {files, missing, complete: true};
    },
    async attach(page, errors) {
      await page.setRequestInterception(true);
      page.on('request', async request => {
        try {
          const url = new URL(request.url());
          if (['data:', 'blob:'].includes(url.protocol)) await request.continue();
          else if (url.origin !== origin) {
            errors.push(`External resource blocked: ${url.href}`);
            await request.abort();
          } else await request.continue();
        } catch (error) {
          errors.push(String(error));
          if (!request.isInterceptResolutionHandled()) await request.abort().catch(() => {});
        }
      });
    },
    async close() {
      if (server.listening) await new Promise(resolve => server.close(resolve));
    },
  };
}

module.exports = { openAssets };
