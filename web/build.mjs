import { copyFile, mkdir } from "node:fs/promises";
import { build } from "esbuild";

const dist = "../api/static/workbench";
await mkdir(dist, { recursive: true });
await build({
  entryPoints: ["src/app.tsx"],
  outfile: dist + "/app.js",
  bundle: true,
  jsx: "automatic",
  minify: true,
  legalComments: "inline",
  define: { "process.env.NODE_ENV": JSON.stringify("production") },
  target: "es2022",
});
await copyFile("index.html", dist + "/index.html");
