import { run } from "../../.shared/bridge.ts";
// classification is the classifier's output (with:). The gate reads the policy again and decides.
await run("triage_route");
