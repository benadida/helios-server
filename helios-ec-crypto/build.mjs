import * as esbuild from 'esbuild';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '..');

const targets = [
  path.join(repoRoot, 'helios', 'media', 'helios', 'ec-crypto.js'),
  path.join(repoRoot, 'heliosbooth', 'js', 'ec-crypto.js'),
  path.join(repoRoot, 'heliosverifier', 'js', 'ec-crypto.js'),
];

const result = await esbuild.build({
  entryPoints: [path.join(__dirname, 'src', 'index.ts')],
  bundle: true,
  minify: true,
  format: 'iife',
  globalName: 'HELIOS_EC',
  target: ['es2020'],
  // Legacy jscrypto/bigint.js overwrites global `BigInt = BigInteger`;
  // bind all BigInt calls in the bundle to the intrinsic native BigInt constructor.
  define: { BigInt: '__nativeBigInt' },
  banner: { js: 'var __nativeBigInt=(0n).constructor;' },
  write: false,
});

const code = result.outputFiles[0].text;

for (const dest of targets) {
  fs.mkdirSync(path.dirname(dest), { recursive: true });
  fs.writeFileSync(dest, code, 'utf8');
  console.log(`Built ${path.relative(repoRoot, dest)} (${code.length} bytes)`);
}
