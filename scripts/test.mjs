import { spawnSync } from "node:child_process";
import { stagedRuntime } from "./python.mjs";
const language = spawnSync(
  process.execPath,
  ["--experimental-strip-types", "--test", "scripts/test-language.mjs", "scripts/test-api.mjs", "scripts/test-keys.mjs", "scripts/test-library.mjs", "scripts/test-visual-generation.mjs", "scripts/test-workspace-tabs.mjs", "scripts/test-autorun.mjs", "scripts/test-youtube.mjs", "scripts/test-workflow.mjs"],
  { stdio: "inherit" },
);
if (language.status !== 0) process.exit(language.status ?? 1);
const { python, env } = stagedRuntime(process.cwd());
const result = spawnSync(
  python,
  ["-m", "unittest", "discover", "-s", "backend/tests", "-v"],
  { stdio: "inherit", env },
);
process.exitCode = result.status ?? 1;
