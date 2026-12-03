# Brand assets — canonical logo and how it is derived

**Canonical mark:** the orange/red abstract "S" signal artwork (the Sightline
emblem). It is the only approved logo.

- Source artwork: 1254×1254 RGBA PNG, present in git history (commit `dc35edf`,
  file `static/logo-signal-horizon.png`).
- Derived files in the repo (all generated from that source, never redesigned):
  | File | Size | Use |
  |---|---|---|
  | `static/logo-signal-horizon.png` | 512² | site, app sidebar/header, consent |
  | `static/logo-signal-horizon.webp` | 512² | landing hero (webp) |
  | `static/logo-signal-horizon-small.webp` | 256² | compact surfaces |
  | `static/icon-512.png` | 512² | MCP Registry / marketplace listings |
  | `static/icon-128.png` | 128² | small icon slots |
  | `static/favicon-32.png` | 32² | browser tab |

## Rules

1. **Never design or generate a replacement logo.** If a derivative is needed,
   resize/convert the canonical source only.
2. Ask the owner before changing any brand asset; the crimson concentric-arc icon
   that appeared during marketplace prep was an **unapproved temporary** and has
   been removed.
3. A previous "security cleanup" commit (`3947407`) replaced the artwork with
   placeholder text, which made the public site serve a broken image for a while.
   Keep the canonical source in the repository (it is already in history) and
   regenerate derived files from it.
4. Regeneration command (after replacing the source PNG):

```bash
python - <<'PY'
from PIL import Image
src = Image.open("static/logo-signal-horizon-source.png").convert("RGBA")
src.resize((512,512), Image.LANCZOS).save("static/logo-signal-horizon.png")
src.resize((512,512), Image.LANCZOS).save("static/logo-signal-horizon.webp","WEBP",quality=92)
src.resize((256,256), Image.LANCZOS).save("static/logo-signal-horizon-small.webp","WEBP",quality=92)
src.resize((512,512), Image.LANCZOS).save("static/icon-512.png")
src.resize((128,128), Image.LANCZOS).save("static/icon-128.png")
src.resize((32,32), Image.LANCZOS).save("static/favicon-32.png")
PY
```
