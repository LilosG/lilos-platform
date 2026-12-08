import { defineConfig } from "astro/config";
import vercel from "@astrojs/vercel";
import tailwindcss from "@tailwindcss/vite";
import { execFileSync } from "node:child_process";
// Use the merged Phase 0.5 check, rather than a second staging policy.
if (
  process.env.CONSOLE_ENV === "staging" ||
  process.env.VERCEL_ENV === "preview"
) {
  // Run as a module: by path, Python cannot import the repository's `apps` package.
  execFileSync(
    "uv",
    ["run", "python", "-m", "scripts.validate_staging_console"],
    {
      cwd: new URL("../../", import.meta.url),
      stdio: "inherit",
    },
  );
}
export default defineConfig({
  output: "server",
  adapter: vercel({ maxDuration: 60 }),
  trailingSlash: "always",
  devToolbar: { enabled: false },
  vite: { plugins: [tailwindcss()] },
});
