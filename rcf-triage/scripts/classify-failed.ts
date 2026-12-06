import { run } from "../../.shared/bridge.ts";
// Reads Archon's node outcomes ($NODE_OUTCOMES_FILE); the classifier's output is not passed on after a failure.
await run("triage_classify_failed");
