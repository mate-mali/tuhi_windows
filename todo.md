# TODO — SVG cropping and export improvements

Goal: ensure exported SVGs are trimmed to the visible drawing bounds.

- Add Inkscape wrapper for auto-crop
  - Call `inkscape input.svg --export-filename=out.svg --export-area-drawing`
  - Use when transforms, strokes, filters or text are present

- Implement Python bbox crop script (basic)
  - Parse common SVG elements (`path`, `rect`, `circle`, `ellipse`, `line`, `polygon`, `polyline`)
  - Compute tight bbox, set `viewBox` and `width`/`height`
  - Add configurable padding

- Handle transforms & strokes in crop script
  - Apply element `transform` matrices when computing extents
  - Account for `stroke-width` (add half stroke to padding or compute stroke extents)
  - Optionally support groups (`<g>`) and inherited transforms

- Rendering-based crop (fallback)
  - Render SVG to high-res raster, trim transparent borders, re-embed as SVG or update viewBox
  - Use when precise visual bounds required (filters, masks, effects)

- Integrate cropping into export pipeline
  - Option to auto-crop after `JsonSvg()` export in `tuhi-win.export` or daemon
  - Config flag in `tuhi.yaml` to choose method: `none|python|inkscape|render`

- Add tests
  - Unit tests for bbox calculations (with transforms and stroke widths)
  - End-to-end test using a sample drawing exported by the app

Notes:
- Inkscape CLI is simplest and most robust; Python approach is lightweight but has edge cases.
- Decide whether cropping runs by default or only when `--verbose`/config enabled.


(Added by Copilot assistant)
