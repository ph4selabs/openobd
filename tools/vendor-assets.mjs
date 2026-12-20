// Copy the terminal assets into openobd/site/vendor (the app serves only local files).
import { copyFileSync, mkdirSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const out = join(root, 'openobd', 'site', 'vendor');
mkdirSync(out, { recursive: true });
const files = [
  ['@xterm/xterm/lib/xterm.js', 'xterm.js'], ['@xterm/xterm/css/xterm.css', 'xterm.css'],
  ['@xterm/xterm/LICENSE', 'xterm-LICENSE'],
  ['@xterm/addon-fit/lib/addon-fit.js', 'addon-fit.js'], ['@xterm/addon-fit/LICENSE', 'addon-fit-LICENSE'],
];
for (const [from, to] of files) copyFileSync(join(root, 'node_modules', from), join(out, to));
console.log(`Vendored ${files.length} files into ${out}`);
