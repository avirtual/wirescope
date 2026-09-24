'use strict';
const fs = require('fs');
const path = require('path');
const { spawnSync } = require('child_process');

const root = path.resolve(__dirname, '..');
const suites = fs.readdirSync(root)
  .filter((f) => /^test_.*\.py$/.test(f) && fs.statSync(path.join(root, f)).isFile())
  .sort();

let pass = 0;
let fail = 0;
for (const f of suites) {
  const t0 = Date.now();
  const r = spawnSync('python3', [f], { cwd: root, encoding: 'utf8', maxBuffer: 256 * 1024 * 1024 });
  const secs = ((Date.now() - t0) / 1000).toFixed(1);
  if (r.status === 0) {
    pass++;
    console.log(`PASS ${f} (${secs}s)`);
  } else {
    fail++;
    const why = r.error ? r.error.message : r.signal ? `signal ${r.signal}` : `exit ${r.status}`;
    console.log(`FAIL ${f} (${secs}s, ${why})`);
    const tail = `${r.stdout || ''}${r.stderr || ''}`.trimEnd().split('\n').slice(-15);
    for (const line of tail) console.log(`    ${line}`);
  }
}
console.log(`TOTALS: ${pass} pass, ${fail} fail, ${suites.length} tests`);
process.exit(fail ? 1 : 0);
