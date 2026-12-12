// Preloaded only for the launcher race. A launcher can attach without
// spawning, so the number of losers is not necessarily clients minus one.
const { subscribe } = require('node:diagnostics_channel');

subscribe('child_process', ({ process: child }) => {
  child.once('spawn', () => {
    const args = child.spawnargs;
    if (!args.includes('--mcp') || !args.includes('--path')) return;
    process.stderr.write(`test-daemon-spawn ${child.pid}\n`);
    child.once('close', () => process.stderr.write(`test-daemon-close ${child.pid}\n`));
  });
});
