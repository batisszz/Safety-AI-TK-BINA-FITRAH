/**
 * Standalone Static Web Server untuk Website Monitoring Safety AI
 * Memungkinkan website dijalankan terpisah dari modul AI (misal di port 3000).
 *
 * Jalankan dengan: node web/server.js (atau npm start dari folder web)
 *
 * CATATAN: server ini HANYA static + proxy /api/*. Endpoint seperti
 * /api/health, /api/auth/*, dan /api/cameras dimiliki oleh server Python
 * (safety_ai.api.server). Set API target lewat SAFETY_API_URL bila beda port.
 */
const http = require('http');
const https = require('https');
const fs = require('fs');
const path = require('path');

const PORT = process.env.PORT || 3000;
const WEB_DIR = __dirname;
const API_TARGET = process.env.SAFETY_API_URL || 'http://127.0.0.1:8000';

const MIME_TYPES = {
  '.html': 'text/html; charset=UTF-8',
  '.css': 'text/css; charset=UTF-8',
  '.js': 'application/javascript; charset=UTF-8',
  '.json': 'application/json',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.svg': 'image/svg+xml',
  '.ico': 'image/x-icon',
};

// Teruskan /api/* ke server Python. Sebelumnya request ini dianggap nama file
// dan berujung 404, sehingga /api/health terasa "selalu error".
function proxyApi(req, res) {
  let target;
  try {
    target = new URL(API_TARGET);
  } catch (e) {
    res.writeHead(500, { 'Content-Type': 'text/plain; charset=UTF-8' });
    res.end(`SAFETY_API_URL tidak valid: ${API_TARGET}`);
    return;
  }

  const client = target.protocol === 'https:' ? https : http;
  const port = target.port || (target.protocol === 'https:' ? 443 : 80);
  const headers = { ...req.headers, host: target.host };

  const upstream = client.request({
    hostname: target.hostname,
    port,
    path: req.url,
    method: req.method,
    headers,
  }, (up) => {
    // pipe langsung (tanpa buffer) agar SSE / MJPEG tetap streaming.
    res.writeHead(up.statusCode || 502, up.headers);
    up.pipe(res);
  });

  upstream.on('error', (err) => {
    if (res.headersSent) {
      res.destroy();
      return;
    }
    res.writeHead(503, { 'Content-Type': 'text/plain; charset=UTF-8' });
    res.end(
      `API Safety AI belum jalan di ${API_TARGET} (${err.code || err.message}).\n` +
      `Jalankan dulu: python -m safety_ai.api.server`
    );
  });

  req.pipe(upstream);
}

const server = http.createServer((req, res) => {
  // API ditangani lebih dulu, sebelum pencarian file statis.
  // /health ikut diproxy karena server Python punya alias healthcheck di sana.
  const pathname = req.url.split('?')[0];
  if (pathname === '/health' || pathname === '/api' || pathname.startsWith('/api/')) {
    proxyApi(req, res);
    return;
  }

  // Parsing path
  let safePath = path.normalize(decodeURI(req.url.split('?')[0])).replace(/^(\.\.[\/\\])+/, '');
  if (safePath === '/' || safePath === '\\') {
    safePath = '/index.html';
  }

  const filePath = path.join(WEB_DIR, safePath);
  const ext = path.extname(filePath).toLowerCase();
  const contentType = MIME_TYPES[ext] || 'application/octet-stream';

  fs.readFile(filePath, (err, content) => {
    if (err) {
      if (err.code === 'ENOENT') {
        res.writeHead(404, { 'Content-Type': 'text/plain; charset=UTF-8' });
        res.end('404 Not Found');
      } else {
        res.writeHead(500, { 'Content-Type': 'text/plain; charset=UTF-8' });
        res.end(`500 Server Error: ${err.code}`);
      }
    } else {
      res.writeHead(200, {
        'Content-Type': contentType,
        'Access-Control-Allow-Origin': '*',
        'Cache-Control': 'no-cache',
      });
      res.end(content);
    }
  });
});

server.listen(PORT, () => {
  console.log(`\n======================================================`);
  console.log(`  Safety AI Website Dashboard (Standalone Web Server)`);
  console.log(`======================================================`);
  console.log(`  Website URL : http://localhost:${PORT}`);
  console.log(`  API proxy   : ${API_TARGET}  (/api/*)`);
  console.log(`  Health      : http://localhost:${PORT}/api/health`);
  console.log(`======================================================\n`);
});
