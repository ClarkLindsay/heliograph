"""Saves the PNGs that tools/logos-render.html printed (see tools/make_logos.mjs) into heliograph/logos/."""
import base64, re, sys
from pathlib import Path

out = Path(__file__).resolve().parent.parent / "heliograph" / "logos"
text = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
saved = 0
for name, data in re.findall(r"([a-z-]+-(?:180|512)) data:image/png;base64,([A-Za-z0-9+/=]+)", text):
    (out / f"{name}.png").write_bytes(base64.b64decode(data))
    saved += 1
print("saved", saved, "PNGs")
sys.exit(0 if saved else 1)
