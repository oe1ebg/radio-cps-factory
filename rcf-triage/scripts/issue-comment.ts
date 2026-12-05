import { run } from "../../.shared/bridge.ts";
// event, issue, source, route and reason come from the node's with: values. The gate posts only for a run from an issue.
await run("issue_comment", { workflow: "triage" });
