# README images

`generate.mjs` draws the images in `assets/readme/` that the top-level `README.md` shows. Each image has a light and a `-dark` variant; the README picks one with `<picture>`.

| Image | Content |
|---|---|
| `how-it-works` | Sketch: capture, then `review`, `share`, `cognitive-debt` |
| `review-comment` | Card: the review comment from the demo pull request, trimmed |
| `review-checks` | Sketch: what `review` looks for and what it can't tell you |

All three share one page layout: a short cobalt bar and a tracked mono eyebrow, a title and a muted subtitle, thin rules, and a mono footer. The sketches inside are hand-drawn with rough.js and lettered in Patrick Hand; the type is Geist and Geist Mono. All three fonts are under the SIL Open Font License.

| Token | Light | Dark | Meaning |
|---|---|---|---|
| Paper | `#f5f4ee` | `#171915` | Background |
| Ink | `#161713` | `#f5f4ee` | Text and outlines |
| Muted | `#66685f` | `#9b9d94` | Notes, eyebrow, footer |
| Line | `#d8d8cf` | `#3a3c35` | Rules |
| Cobalt | `#3155f5` | `#7390ff` | agent-trace, reviewed, present |
| Signal | `#f2633f` | `#f2633f` | Not reviewed, partial, missing |

No purple, no gradients, and ASCII hyphens only: the script refuses to draw a dash character other than `-`. Patrick Hand's 7 reads as a +, so numbers with a 7 are set in Geist.

```bash
cd scripts/readme-art
npm ci
npm run build   # write assets/readme/*.svg
npm run check   # fail if an SVG differs from what the script writes
```

Output is deterministic: shapes use fixed seeds and text is drawn as glyph outlines from pinned font packages, so a rerun with no code change writes the same bytes. Edit `generate.mjs`, never the SVGs.

Keep every label true to what `agent-strace` does today. If a review finding, `share`, or `cognitive-debt` changes, update the drawing and the `alt` text in `README.md` together.

The README links the images by absolute `raw.githubusercontent.com/.../main/` URLs so they also show on PyPI. A new or changed image shows there only after it is merged to `main`.
