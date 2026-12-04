// Runs dev.sh from any shell, so `npm start` / `npm stop` work in PowerShell too.
// On Windows plain `bash` is usually WSL, which has neither this conda nor Docker
// Desktop's CLI, so use the Git Bash that ships next to git.
import { execFileSync, spawnSync } from "node:child_process";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = dirname(fileURLToPath(import.meta.url));
let bash = "bash";
if (process.platform === "win32") {
  const gitCore = execFileSync("git", ["--exec-path"], { encoding: "utf8" }).trim();
  bash = resolve(gitCore, "../../../bin/bash.exe"); // <Git>/mingw64/libexec/git-core -> <Git>/bin
}

const script = join(root, "dev.sh").replaceAll("\\", "/");
const result = spawnSync(bash, [script, ...process.argv.slice(2)], { stdio: "inherit", cwd: root });
if (result.error) {
  console.error(`Could not run ${bash}: ${result.error.message}`);
  process.exit(1);
}
process.exit(result.status ?? 1);
