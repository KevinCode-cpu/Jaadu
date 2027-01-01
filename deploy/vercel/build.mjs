import { accessSync, copyFileSync, cpSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';

// Use the same UI as FastAPI. Only public assets belong in Vercel's output.
const root = new URL('../../', import.meta.url);
const output = new URL('./dist/', import.meta.url);
const template = readFileSync(new URL('templates/index.html', root), 'utf8');
const html = template.replaceAll('{{ app_name }}', 'Jaadu');
if (html.includes('{{') || html.includes('{%')) {
  throw new Error('The homepage contains unresolved server-side template expressions.');
}

mkdirSync(output, { recursive: true });
writeFileSync(new URL('index.html', output), html);
cpSync(new URL('static/', root), new URL('static/', output), { recursive: true });
copyFileSync(new URL('app/favicon.png', root), new URL('favicon.png', output));

// Fail the build if the page would ship with missing local assets.
for (const [, path] of html.matchAll(/(?:src|href)=["']\/(?!\/)([^"'?#]+)/g)) {
  accessSync(new URL(path, output));
}
