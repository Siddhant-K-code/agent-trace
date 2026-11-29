# README images

`generate.mjs` draws the images in `assets/readme/` that the top-level `README.md` shows. Each image has a light and a `-dark` variant; the README picks one with `<picture>`.

| Image | Style |
|---|---|
| `how-it-works` | Hand-drawn sketch: capture, then `review`, `share`, `cognitive-debt` |
| `review-comment` | Clean card: the review comment from the demo pull request, trimmed |
| `review-checks` | Hand-drawn sketch: what `review` looks for and what it can't tell you |

```bash
cd scripts/readme-art
npm ci
npm run build   # write assets/readme/*.svg
npm run check   # fail if an SVG differs from what the script writes
```

Output is deterministic: shapes use fixed seeds and text is drawn as glyph outlines from pinned font packages, so a rerun with no code change writes the same bytes. Edit `generate.mjs`, never the SVGs.

Keep every label true to what `agent-strace` does today. If a review finding, `share`, or `cognitive-debt` changes, update the drawing and the `alt` text in `README.md` together.

The README links the images by absolute `raw.githubusercontent.com/.../main/` URLs so they also show on PyPI. A new or changed image shows there only after it is merged to `main`.
