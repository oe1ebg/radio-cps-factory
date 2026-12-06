import { run } from "../../.shared/bridge.ts";
// event, issue, source, ok, status, codes and open come from the node's with: values. The gate posts only for a run that started from an issue.
await run("issue_comment", { workflow: "analyze" });
