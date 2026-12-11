// Cross-platform desktop installer builder:
// - Windows x64: builds the NSIS installer only (avoids WiX MSI 2 GB CAB limits).
// - macOS arm64: builds .app and .dmg, then runs clean-bundle.mjs (LZMA recompression + cleanup).
// - Other OS: delegates directly to `tauri build`.
import { spawnSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const extraArgs = process.argv.slice(2);
const hasExplicitBundles = extraArgs.some((arg) => arg === "--bundles" || arg === "-b" || arg.startsWith("--bundles="));

const tauriArgs = ["build"];
if (!hasExplicitBundles) {
  if (process.platform === "win32") tauriArgs.push("--bundles", "nsis");
  else if (process.platform === "darwin") tauriArgs.push("--bundles", "dmg,app");
}
tauriArgs.push(...extraArgs);

const npx = process.platform === "win32" ? "npx.cmd" : "npx";
const build = spawnSync(npx, ["tauri", ...tauriArgs], {
  cwd: root,
  stdio: "inherit",
  shell: process.platform === "win32",
});
if (build.status !== 0) process.exit(build.status ?? 1);

if (process.platform === "darwin") {
  const clean = spawnSync(process.execPath, [path.join(root, "scripts", "clean-bundle.mjs")], {
    cwd: root,
    stdio: "inherit",
  });
  if (clean.status !== 0) process.exit(clean.status ?? 1);
}
