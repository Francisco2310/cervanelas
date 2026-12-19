import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, "..");

const fontsOut = path.join(root, "app", "static", "fonts");
const iconsOut = path.join(root, "app", "templates", "icons");
const jsOut = path.join(root, "app", "static", "js");

fs.mkdirSync(fontsOut, { recursive: true });
fs.mkdirSync(iconsOut, { recursive: true });
fs.mkdirSync(jsOut, { recursive: true });

const fonts = [
  ["@fontsource/alfa-slab-one/files/alfa-slab-one-latin-400-normal.woff2", "alfa-slab-one-latin-400.woff2"],
  ["@fontsource/alfa-slab-one/files/alfa-slab-one-latin-ext-400-normal.woff2", "alfa-slab-one-latin-ext-400.woff2"],
  ["@fontsource/overpass/files/overpass-latin-400-normal.woff2", "overpass-latin-400.woff2"],
  ["@fontsource/overpass/files/overpass-latin-ext-400-normal.woff2", "overpass-latin-ext-400.woff2"],
  ["@fontsource/overpass/files/overpass-latin-700-normal.woff2", "overpass-latin-700.woff2"],
  ["@fontsource/overpass/files/overpass-latin-ext-700-normal.woff2", "overpass-latin-ext-700.woff2"],
  ["@fontsource/reddit-mono/files/reddit-mono-latin-500-normal.woff2", "reddit-mono-latin-500.woff2"],
  ["@fontsource/reddit-mono/files/reddit-mono-latin-ext-500-normal.woff2", "reddit-mono-latin-ext-500.woff2"],
  ["@fontsource/reddit-mono/files/reddit-mono-latin-600-normal.woff2", "reddit-mono-latin-600.woff2"],
  ["@fontsource/reddit-mono/files/reddit-mono-latin-ext-600-normal.woff2", "reddit-mono-latin-ext-600.woff2"],
];

let copiedFonts = 0;
for (const [relSrc, destName] of fonts) {
  const src = path.join(root, "node_modules", relSrc);
  const dest = path.join(fontsOut, destName);
  if (fs.existsSync(src)) {
    fs.copyFileSync(src, dest);
    copiedFonts += 1;
  } else {
    console.warn(`font missing: ${relSrc}`);
  }
}

const iconNames = [
  "home",
  "music_note",
  "confirmation_number",
  "person",
  "qr_code_2",
  "qr_code_scanner",
  "check_circle",
  "error",
  "block",
  "warning",
  "info",
  "share",
  "content_copy",
  "light_mode",
  "dark_mode",
  "calendar_today",
  "location_on",
  "schedule",
  "image",
  "lock",
  "shield",
  "arrow_forward",
  "arrow_back",
  "close",
  "logout",
  "download",
  "settings",
  "dashboard",
  "receipt_long",
  "admin_panel_settings",
  "verified",
  "refresh",
  "search",
  "add",
  "remove",
  "badge",
  "mail",
  "visibility",
  "visibility_off",
  "local_bar",
  "event",
  "celebration",
  "graphic_eq",
  "star",
  "headphones",
  "wb_twilight",
  "hourglass_top",
  "timer_off",
  "progress_activity",
  "event_busy",
  "chevron_left",
  "chevron_right",
  "cancel",
  "currency_exchange",
  "link",
  "cameraswitch",
  "keyboard",
  "backspace",
];

const iconSrcDir = path.join(root, "node_modules", "@material-symbols", "svg-400", "outlined");
let copiedIcons = 0;
for (const name of iconNames) {
  const src = path.join(iconSrcDir, `${name}.svg`);
  const dest = path.join(iconsOut, `${name}.svg`);
  if (!fs.existsSync(src)) {
    console.warn(`icon missing: ${name}.svg`);
    continue;
  }
  let svg = fs.readFileSync(src, "utf8");
  // Normalize so icons inherit color and sizing from CSS classes.
  svg = svg
    .replace(/\swidth="[^"]*"/g, "")
    .replace(/\sheight="[^"]*"/g, "")
    .replace("<svg ", '<svg width="1em" height="1em" fill="currentColor" aria-hidden="true" class="sk-icon" ');
  fs.writeFileSync(dest, svg, "utf8");
  copiedIcons += 1;
}

// Copy local browser libraries required without external CDN.
const jsLibs = [
  ["html5-qrcode/html5-qrcode.min.js", "html5-qrcode.min.js"],
];

let copiedJs = 0;
for (const [relSrc, destName] of jsLibs) {
  const src = path.join(root, "node_modules", relSrc);
  const dest = path.join(jsOut, destName);
  if (fs.existsSync(src)) {
    fs.copyFileSync(src, dest);
    copiedJs += 1;
  } else {
    console.warn(`js lib missing: ${relSrc}`);
  }
}

console.log(`copied ${copiedFonts} font files, ${copiedIcons} icons, and ${copiedJs} js libs`);
