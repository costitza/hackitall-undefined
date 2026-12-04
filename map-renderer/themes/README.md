# Map themes

Load a theme after the shared map styles and the host page's CSS, then apply its class
to the map container. Selection belongs to the host; the renderer reads CSS variables.

| Stylesheet | Container class | Appearance |
| --- | --- | --- |
| `city.css` | `theme-city` | Paper survey, green ink markers, serif labels and matching controls. |
| `the-descent.css` | `theme-descent` | Dark orbital display, cyan framing, amber markers and a decorative screen grid. |
| `desert-planet.css` | `theme-desert-planet` | Desert survey frame, sand grain, copper controls, cream serif labels and blue accents. |

For example:

```html
<link rel="stylesheet" href="/map-renderer/map.css">
<!-- Load the host's styles here. -->
<link rel="stylesheet" href="/map-renderer/themes/the-descent.css">

<section class="retail-map theme-descent">
  <div class="theme-stage" style="height: 540px">
    <canvas style="width: 100%; height: 100%"></canvas>
  </div>
  <div data-map-controls></div>
</section>
```

The host creates the renderer and mounts optional controls into its container as usual.
The class works with an existing canvas; `theme-stage` provides the paper/sand texture or
instrument grid around it. These textures are fixed decorative CSS overlays. The wrapper
sets its position; the host supplies dimensions. Theme canvas variables and controls also
work without that wrapper.

The richer headers and footers use optional `theme-header`, `theme-kicker`, `theme-title`,
`theme-description` and `theme-footer` classes. Orbital and desert corner brackets can be added inside
`theme-stage` with four empty spans using `corner tl`, `corner tr`, `corner bl`, `corner br`;
give decorative spans `aria-hidden="true"`. CSS overlays do not intercept map input.

Stylesheets are scoped, so different themes can share a page. After changing a container
class, call `renderer.render()` to redraw the canvas immediately. See
[canvas settings](../README.md#canvas-themes-from-css) for supported variables.

The Eye's blue-grey ring fill and Earth artwork live in
[`eye-outline.json`](../../map-generator/inputs/the-descent/eye-outline.json).
The Spice Basin terrain artwork lives in
[`desert-planet-outline.json`](../../map-generator/inputs/desert-planet/desert-planet-outline.json).
The earlier standalone desert-planet stylesheet remains under `map-generator/inputs/desert-planet/`
for existing preview URLs; new hosts should use the scoped stylesheet here.

The comparison server exposes these files at `/map-renderer/themes/`. The game build also
packages them at that path. Loading a stylesheet does not select a story or change map data.
