// Draws the built-in logo choices (Settings → Appearance → App icon) into heliograph/logos/.
//   node tools/make_logos.mjs            writes <key>.svg (rounded, for the page) and tools/logos-render.html
// Then render the home-screen PNGs (180 and 512 px, square: phones round the corners themselves):
//   msedge --headless=new --dump-dom file:///…/tools/logos-render.html > dom.txt
//   python tools/save_logo_pngs.py dom.txt
import { writeFileSync, mkdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const out = join(here, "..", "heliograph", "logos");
mkdirSync(out, { recursive: true });

const SUN = "#ffb627", A = "#4d9fff", B = "#a66bff";
const f = v => (+v).toFixed(2);
const pt = (r, deg, cx = 32, cy = 32) => { const a = deg * Math.PI / 180; return [cx + r * Math.cos(a), cy + r * Math.sin(a)]; };
const arc = (r, a0, a1) => { const p = pt(r, a0), q = pt(r, a1); return `M${f(p[0])} ${f(p[1])} A${r} ${r} 0 0 1 ${f(q[0])} ${f(q[1])}`; };
const defs = (rounded) => `<defs><radialGradient id="t" cx="30%" cy="20%" r="90%"><stop offset="0" stop-color="#1e2749"/><stop offset="1" stop-color="#0b0e15"/></radialGradient>` +
  `<linearGradient id="g" gradientUnits="userSpaceOnUse" x1="8" y1="8" x2="56" y2="56"><stop offset="0" stop-color="${A}"/><stop offset="1" stop-color="${B}"/></linearGradient>` +
  `<radialGradient id="s"><stop offset="0" stop-color="${SUN}" stop-opacity=".5"/><stop offset="1" stop-color="${SUN}" stop-opacity="0"/></radialGradient>` +
  `<linearGradient id="b" gradientUnits="userSpaceOnUse" x1="19" y1="0" x2="62" y2="0"><stop offset="0" stop-color="${SUN}" stop-opacity=".38"/><stop offset="1" stop-color="${SUN}" stop-opacity="0"/></linearGradient></defs>` +
  (rounded ? `<rect width="64" height="64" rx="14" fill="url(#t)"/><rect x=".5" y=".5" width="63" height="63" rx="13.5" fill="none" stroke="#fff" stroke-opacity=".09"/>`
           : `<rect width="64" height="64" fill="url(#t)"/>`);
const sun = (cx, cy, r) => `<circle cx="${cx}" cy="${cy}" r="${f(r * 2.1)}" fill="url(#s)"/><circle cx="${cx}" cy="${cy}" r="${r}" fill="${SUN}"/>` +
  `<circle cx="${f(cx - r * .32)}" cy="${f(cy - r * .32)}" r="${f(r * .38)}" fill="#fff" opacity=".32"/>`;

const marks = {
  corona() {
    let o = "";
    for (let i = 0; i < 8; i++) {
      const d = i * 45 - 90;
      if (i % 2 === 0) { const p = pt(15, d), q = pt(23, d); o += `<line x1="${f(p[0])}" y1="${f(p[1])}" x2="${f(q[0])}" y2="${f(q[1])}"/>`; }
      else { const c = pt(19, d); o += `<circle cx="${f(c[0])}" cy="${f(c[1])}" r="2.7" fill="url(#g)" stroke="none"/>`; }
    }
    return sun(32, 32, 9.5) + `<g stroke="url(#g)" stroke-width="4.6" stroke-linecap="round">${o}</g>`;
  },
  sync: () => `<g fill="none" stroke-width="4.5" stroke-linecap="round"><path d="M13.5 28 A19 19 0 0 1 44.2 17.4" stroke="url(#g)"/><path d="M50.5 36 A19 19 0 0 1 19.8 46.6" stroke="${SUN}"/></g>` +
    `<polygon points="47.3,20 46.3,13.4 40.5,20.2" fill="${B}"/><polygon points="16.7,44 17.7,50.6 23.5,43.8" fill="${SUN}"/>` + sun(32, 32, 6.5) +
    `<g stroke="${SUN}" stroke-width="2.4" stroke-linecap="round" opacity=".9"><path d="M41 32H43.5M23 32H20.5M32 41V43.5M32 23V20.5"/></g>`,
  flash: () => `<polygon points="19,32 62,20 62,44" fill="url(#b)"/>` + sun(19, 32, 8.5) +
    `<circle cx="33" cy="32" r="2.9" fill="url(#g)"/><line x1="40" y1="32" x2="47.5" y2="32" stroke="url(#g)" stroke-width="5.8" stroke-linecap="round"/><circle cx="54.5" cy="32" r="2.9" fill="url(#g)"/>`,
  // Flash with the Pride flag's six stripes as its beam, brightened a little for the dark tile
  pride(rounded) {
    const stripes = ["#f0283c", "#ff8c1a", "#ffe11a", "#1fae4b", "#2f6bff", "#a03fe0"], top = 10, h = 44 / 6;
    const fan = stripes.map((c, i) => `<polygon points="19,32 64,${f(top + i * h)} 64,${f(top + (i + 1) * h)}" fill="${c}" stroke="${c}" stroke-width=".12"/>`).join("");
    const clip = rounded ? `<clipPath id="c"><rect width="64" height="64" rx="14"/></clipPath><g clip-path="url(#c)">${fan}</g>` : fan;
    return clip + sun(19, 32, 8.5) + `<g fill="#fff"><circle cx="33" cy="32" r="2.9"/><circle cx="54.5" cy="32" r="2.9"/></g>` +
      `<line x1="40" y1="32" x2="47.5" y2="32" stroke="#fff" stroke-width="5.8" stroke-linecap="round"/>`;
  },
  page() {
    let o = "";
    [-150, -120, -90, -60, -30].forEach((d, i) => {
      if (i % 2 === 0) { const p = pt(13, d, 32, 27), q = pt(18, d, 32, 27); o += `<line x1="${f(p[0])}" y1="${f(p[1])}" x2="${f(q[0])}" y2="${f(q[1])}"/>`; }
      else { const c = pt(15.5, d, 32, 27); o += `<circle cx="${f(c[0])}" cy="${f(c[1])}" r="2" fill="${SUN}" stroke="none"/>`; }
    });
    return sun(32, 27, 8.5) + `<g stroke="${SUN}" stroke-width="3.4" stroke-linecap="round">${o}</g>` +
      `<path d="M32 31 C25 27 17 27 10 29 V47 C17 45 25 45 32 49 Z" fill="${A}"/><path d="M32 31 C39 27 47 27 54 29 V47 C47 45 39 45 32 49 Z" fill="${B}"/>` +
      `<path d="M32 31 C25 27 17 27 10 29 M32 31 C39 27 47 27 54 29" fill="none" stroke="#fff" stroke-opacity=".45" stroke-width="1.2"/><line x1="32" y1="31" x2="32" y2="49" stroke="#0b0e15" stroke-width="1.6"/>`;
  },
  "signal-h": () => `<ellipse cx="32" cy="32" rx="16" ry="9" fill="url(#s)"/><rect x="13" y="13" width="9.5" height="38" rx="4.75" fill="${A}"/><rect x="41.5" y="13" width="9.5" height="38" rx="4.75" fill="${B}"/>` +
    `<rect x="21" y="28.6" width="22" height="6.8" fill="${SUN}"/><rect x="21" y="28.6" width="22" height="2" fill="#fff" opacity=".3"/>`,
  beacon() {
    let o = "";
    [[13, 1], [20, .72], [27, .45]].forEach(([r, op]) => { o += `<path d="${arc(r, -42, 42)}" opacity="${op}"/><path d="${arc(r, 138, 222)}" opacity="${op}"/>`; });
    return `<g fill="none" stroke="url(#g)" stroke-width="4.2" stroke-linecap="round">${o}</g>` + sun(32, 32, 6.5);
  },
};

const svg = (key, rounded) => `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">${defs(rounded)}${marks[key](rounded)}</svg>\n`;
const square = {};
for (const key of Object.keys(marks)) {
  writeFileSync(join(out, `${key}.svg`), svg(key, true));
  square[key] = svg(key, false);
}
// Flash is Heliograph's built-in icon (DEFAULT_LOGO in web.py). logos/classic.* is the icon from before 0.7.0, kept as is.
writeFileSync(join(out, "..", "heliograph.svg"), svg("flash", true));
// A page that draws each square logo onto canvases and prints them as PNG data URLs, for save_logo_pngs.py
writeFileSync(join(here, "logos-render.html"), `<!doctype html><meta charset="utf-8"><body><pre id="out"></pre><script>
const L=${JSON.stringify(square)};(async()=>{const o=[];for(const [k,s] of Object.entries(L)){for(const n of [180,512]){
const img=new Image();img.src='data:image/svg+xml;charset=utf-8,'+encodeURIComponent(s);await img.decode();
const c=document.createElement('canvas');c.width=c.height=n;c.getContext('2d').drawImage(img,0,0,n,n);o.push(k+'-'+n+' '+c.toDataURL('image/png'))}}
document.getElementById('out').textContent=o.join('\\n')})()</script>`);
console.log("wrote", Object.keys(marks).join(", "));
