// Runs one gate action of rcf.py. Every INPUTS_<NAME> variable becomes data[<name>], parsed as JSON when it is JSON.
// `extra` adds fields, for example a tool's input.
import { join } from "node:path";
export async function run(action: string, extra: Record<string, unknown> = {}) {
  const data: Record<string, unknown> = { ...extra };
  for (const [key, value] of Object.entries(process.env)) {
    if (!key.startsWith("INPUTS_") || value === undefined) continue;
    const name = key.slice(7).toLowerCase();
    try { data[name] = JSON.parse(value); } catch { data[name] = value; }
  }
  const entry = join(import.meta.dir, "rcf.py");
  const child = Bun.spawn(["python3", "-I", entry, action], { stdin: "ignore", stdout: "pipe", stderr: "pipe",
    env: { ...process.env, INPUTS_DATA: JSON.stringify(data), PYTHONDONTWRITEBYTECODE: "1" } });
  const [out, err, code] = await Promise.all([new Response(child.stdout).text(), new Response(child.stderr).text(), child.exited]);
  if (out) process.stdout.write(out);
  if (err) process.stderr.write(err);
  process.exitCode = code;
}
