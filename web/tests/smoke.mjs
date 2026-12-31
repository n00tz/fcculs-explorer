// Loads the built SPA in headless Chrome and fails on client-side crashes,
// which `vite build` alone does not catch. Run after `npm run build`.
// CHROME overrides the browser binary.
import { execFile } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { extname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const run = promisify(execFile);
const root = fileURLToPath(new URL('../build', import.meta.url));
const types = { '.js': 'text/javascript', '.css': 'text/css', '.html': 'text/html', '.svg': 'image/svg+xml' };

// route -> text that must be rendered (the API stub answers 404 to everything)
const routes = {
	'/': '',
	'/amateur': '',
	'/amateur/AJ7NS': 'No record found for AJ7NS',
	'/gmrs': '',
	'/gmrs/TEST123': 'record found for TEST123',
	'/aircraft/TEST123': 'record found for TEST123',
	'/ship/TEST123': 'record found for TEST123',
	'/towers': '',
	'/towers/1000001': 'No record found for registration 1000001',
	'/identity/frn/0000000000': '',
	'/auth/callback?token=smoke': '',
	'/watches': '',
	'/admin': '',
	'/new-hams': '',
	'/field-definitions': '',
	'/help': '',
	'/login': ''
};

const server = createServer(async (req, res) => {
	const path = new URL(req.url, 'http://localhost').pathname;
	if (path.startsWith('/api/')) {
		res.writeHead(404, { 'Content-Type': 'application/json' });
		return res.end('{"detail":"Not Found"}');
	}
	let file = join(root, path);
	let body = await readFile(file).catch(() => null);
	if (body === null) {
		file = join(root, 'index.html');
		body = await readFile(file);
	}
	res.writeHead(200, { 'Content-Type': types[extname(file)] ?? 'application/octet-stream' });
	res.end(body);
});
await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
const base = `http://127.0.0.1:${server.address().port}`;

let failures = 0;
for (const [route, expected] of Object.entries(routes)) {
	const { stdout, stderr } = await run(
		process.env.CHROME || 'google-chrome',
		['--headless=new', '--no-sandbox', '--disable-gpu', '--enable-logging=stderr', '--v=0',
			'--virtual-time-budget=5000', '--dump-dom', base + route],
		{ timeout: 60000, maxBuffer: 20 * 1024 * 1024 }
	);
	const errors = stderr
		.split('\n')
		.filter((l) => l.includes('CONSOLE') && /Uncaught|svelte\.dev\/e\/|TypeError|ReferenceError/.test(l));
	if (!stdout.includes('<nav')) errors.push('app did not render');
	if (stdout.includes('Internal Error')) errors.push('SvelteKit error page');
	if (!stdout.includes(expected)) errors.push(`missing text: ${expected}`);
	if (errors.length) failures++;
	console.log(`${errors.length ? 'FAIL' : 'ok  '} ${route}${errors.length ? '\n  ' + errors.join('\n  ') : ''}`);
}
server.close();
process.exit(failures ? 1 : 0);
