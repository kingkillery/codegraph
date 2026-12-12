/**
 * Test-only teardown for a server process a suite spawned and therefore owns.
 *
 * `child.kill('SIGKILL')` only REQUESTS termination. On Windows the process
 * tree keeps its working directory open until it has actually been torn down,
 * so removing the suite's temp dir straight after `kill()` fails the teardown
 * with `EBUSY ... rmdir` — which is how every test in mcp-initialize,
 * mcp-roots and mcp-subproject-adoption failed there.
 *
 * The condition to wait for is the child's `'close'`, not its `'exit'`.
 * Without `--liftoff-only` the CLI re-execs itself once (wasm-runtime-flags),
 * so the process the test spawned is a thin launcher and the real server is
 * its child — sharing the launcher's cwd and its inherited stdio pipes.
 * `'exit'` reports the launcher alone; `'close'` needs every holder of those
 * pipes gone, which covers the re-exec'd server as well.
 */
import type { ChildProcess } from 'child_process';
import { once } from 'events';
import * as fs from 'fs';
import { setTimeout as delay } from 'timers/promises';

export async function killAndAwaitClose(child: ChildProcess, timeoutMs = 5000): Promise<void> {
  // `'close'` has already fired once the process exited AND each stdio stream
  // closed — waiting for it again would only ever hit the deadline.
  const exited = child.exitCode !== null || child.signalCode !== null;
  if (exited && [child.stdin, child.stdout, child.stderr].every((stream) => !stream || stream.closed)) return;

  // A deadline rather than an open-ended wait: a child that never closes must
  // fail the teardown by name instead of hanging it into the hook timeout.
  const closed = once(child, 'close', { signal: AbortSignal.timeout(timeoutMs) });
  child.kill('SIGKILL');
  try {
    await closed;
  } catch (err) {
    if ((err as Error).name !== 'AbortError') throw err;
    throw new Error(
      `Spawned process ${child.pid} did not emit 'close' within ${timeoutMs}ms of SIGKILL ` +
      `(exitCode=${child.exitCode}, signalCode=${child.signalCode}); it or a descendant still holds its stdio.`,
      { cause: err },
    );
  }
}

/** Call only after closing the owned children. An idle daemon or a CLI
 * grandchild can lose its PID and pipes before Windows releases its cwd.
 * Claim the whole fixture before deleting anything; only EBUSY means wait. */
export async function removeServerFixture(dir: string): Promise<void> {
  if (process.platform === 'win32') {
    const released = `${dir}.closed`;
    const deadline = Date.now() + 5000;
    for (;;) {
      try {
        fs.renameSync(dir, released);
        dir = released;
        break;
      } catch (err) {
        if ((err as NodeJS.ErrnoException).code !== 'EBUSY' || Date.now() >= deadline) throw err;
        await delay(25);
      }
    }
  }
  fs.rmSync(dir, { recursive: true, force: true });
}
