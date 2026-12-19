import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { Resvg } from "@resvg/resvg-js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, "..", "..");
const brandDir = path.join(root, "app", "static", "brand");

function renderPng(svgFile, outFile, width, background = undefined) {
  const svgPath = path.join(brandDir, svgFile);
  const svg = fs.readFileSync(svgPath, "utf8");
  const opts = {
    fitTo: { mode: "width", value: width },
  };
  if (background) {
    opts.background = background;
  }
  const resvg = new Resvg(svg, opts);
  const pngData = resvg.render();
  const outPath = path.join(brandDir, outFile);
  fs.writeFileSync(outPath, pngData.asPng());
  console.log(`rendered ${path.relative(root, outPath)} (${pngData.width}x${pngData.height})`);
}

renderPng("marca-qr.svg", "marca-512.png", 512);
renderPng("favicon.svg", "favicon-64.png", 64);

// Optional review previews in scripts/brand/_work (gitignored)
const workDir = path.join(__dirname, "_work");
fs.mkdirSync(workDir, { recursive: true });
for (const [svg, out, bg] of [
  ["brasao-claro.svg", "preview-claro.png", "#FFFFFF"],
  ["brasao-escuro.svg", "preview-escuro.png", "#141112"],
  ["marca.svg", "preview-marca.png", "#FFFFFF"],
  ["marca-escura.svg", "preview-marca-escura.png", "#141112"],
]) {
  const svgData = fs.readFileSync(path.join(brandDir, svg), "utf8");
  const resvg = new Resvg(svgData, { fitTo: { mode: "width", value: 600 }, background: bg });
  const png = resvg.render();
  fs.writeFileSync(path.join(workDir, out), png.asPng());
}
console.log("rendered previews in scripts/brand/_work/");
