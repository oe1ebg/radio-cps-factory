// Tool script of the specification node: Archon passes the tool input as JSON on stdin.
import { run } from "../../.shared/bridge.ts";
const input = JSON.parse((await new Response(Bun.stdin.stream()).text()) || "{}");
await run("co_changes", { paths: input.paths });
