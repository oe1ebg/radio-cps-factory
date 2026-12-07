import { run } from "../../.shared/bridge.ts";
// event, issue, source, ok and status come from the node's with: values. The gate posts only for a run that started from an issue.
await run("issue_comment", { workflow: "deliver" });
