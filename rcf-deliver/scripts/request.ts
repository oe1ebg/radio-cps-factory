import { run } from "../../.shared/bridge.ts";
// ARGUMENTS is the run's message: Archon delivers it to a script as an environment variable.
await run("request", { message: process.env.ARGUMENTS ?? "" });
