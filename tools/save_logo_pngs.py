"""Saves the PNGs that tools/logos-render.html printed (see tools/make_logos.mjs) into heliograph/logos/."""
import base64
import re
import sys
from pathlib import Path

out = Path(__file__).resolve().parent.parent / "heliograph" / "logos"
text = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
saved = 0
for name, data in re.findall(r"([a-z-]+-(?:180|512)) data:image/png;base64,([A-Za-z0-9+/=]+)", text):
    (out / f"{name}.png").write_bytes(base64.b64decode(data))
    saved += 1
# Flash is the built-in icon: its PNGs are also the default home-screen icons
pkg = out.parent
for n, name in ((180, "apple-touch-icon.png"), (512, "icon-512.png")):
    if (out / f"flash-{n}.png").is_file():
        (pkg / name).write_bytes((out / f"flash-{n}.png").read_bytes())
print("saved", saved, "PNGs")
sys.exit(0 if saved else 1)
