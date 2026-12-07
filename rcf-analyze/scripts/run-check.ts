// Tool script of the result agent: Archon passes the tool input as JSON on stdin.
import { run } from "../../.shared/bridge.ts";
const input = JSON.parse((await new Response(Bun.stdin.stream()).text()) || "{}");
await run("analyze_run_check", { id: input.id });
