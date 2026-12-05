import { run } from "../../.shared/bridge.ts";
// The issue input arrives as INPUTS_ISSUE. A triage run needs an issue: the run's message is not a request here.
await run("triage_request");
