import { run } from "../../.shared/bridge.ts";
// Runs after result also when it failed. It reads Archon's node outcomes, the run state and the baseline record, and
// binds no node output: Archon never passes a failed node's output on.
await run("issue_failed", { workflow: "deliver" });
