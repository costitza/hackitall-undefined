# Shared map renderer

This folder draws Retail Sim geographic maps. The generator chooses zone circles and store
locations; this renderer displays them. The player console supplies live ownership/ratings,
while the generator comparison uses neutral preview markers. The main game display in
`visualization/` is a future consumer and remains unchanged. Only top-down rendering ships.

## Use it in a page

The Node comparison server and Spring game server expose this folder at `/map-renderer/`.
These are native browser ES modules with no package installation or JavaScript build step.
Give a canvas a CSS width/height, then pass an already parsed `{ outline, zones, stores }`.

```js
import { createMapRenderer } from '/map-renderer/renderer.mjs';
const renderer = createMapRenderer(canvas, { data, mode: 'preview' });
renderer.render();
// When the host tears down the map: renderer.destroy();
```

The renderer does no fetching. The optional `loadMapData(paths, { fetchImpl? })` export in
`loadData.mjs` fetches the outline/zone/store assets with asset-specific errors. Zone/store
records retain the generator JSON fields and explicit `store.zones` memberships. The outline
contains a geographic bbox, road polylines, and an optional city silhouette.

An outline can also provide a `scenery` array for decorative geography. Each entry is a
`circle` (`center`, `radiusMeters`), `polygon` (`points`), or `text` (`position`, `text`).
Coordinates are `[longitude, latitude]`. Artwork, colors and labels live in the outline;
the renderer draws them beneath map features using the current projection. Shapes accept
`fill`, `stroke`, `strokeWidth` and `opacity`; text accepts `fill`, `fontSize` and `opacity`.
Scenery uses the `city` background layer and has no store/zone hit targets. It is ignored by
the generator, so editing it does not change generated placements or their seed/hash.
The Descent outline supplies its central planet this way; the existing City toggle controls
its visibility.

For theme-specific scenery, an outline can include `sceneryThemeOverrides`. Each theme ID
maps original stroke colors to an optional replacement `stroke`, `strokeWidthMultiplier`
and `opacityMultiplier`:

```json
{
  "sceneryThemeOverrides": {
    "imperial-atlas": {
      "#d5bc8a": {
        "stroke": "#74522b",
        "strokeWidthMultiplier": 1.35,
        "opacityMultiplier": 1.2
      }
    }
  }
}
```

The host selects the ID through `theme.id`; the player console selects `imperial-atlas`
when its desert-planet theme is active. Overrides take precedence over the console's
general scenery color mapping. Opacity is capped at 1. Other themes and outlines without
overrides retain their existing styles. Only drawing changes; the stored artwork and
placement geometry remain intact.

The host owns page lifecycle: if it destroys resources on `pagehide`, it must recreate them
on a persisted `pageshow`. Both current integrations handle cached-page restoration.

## Canvas themes from CSS

The renderer reads `--map-*` CSS variables from its canvas on every redraw. Put variables
on the canvas or an ancestor; a host can load a story stylesheet or select a CSS class.
For example, a stylesheet loaded after the page's normal styles could contain:

```css
.map-theme-custom {
  --map-background: #182025;
  --map-city-fill: #273b41;
  --map-city-stroke: #63838b;
  --map-city-stroke-width: 2px;
  --map-road: #93b5bb;
  --map-road-width: 1.5px;
  --map-zone-fill-opacity: 0.15;
  --map-zone-stroke-width: 2px;
  --map-neutral-store: #e5bd7c;
  --map-marker-stroke: #fff0d5;
  --map-label-background: #182025;
  --map-secondary-text: #c4d6d9;
  --map-name-font: 600 12px Georgia, serif;
  --map-population-font: 10px Georgia, serif;
}
/* The canvas frame is a normal CSS border. */
.map-theme-custom canvas { border: 1px solid #63838b; border-radius: 8px; }
```

Apply the class to the map container. No story names or theme selection rules live in
the renderer. After switching a class or stylesheet at runtime, call `renderer.render()`
to repaint immediately; navigation and resize also redraw with the latest CSS.

| CSS variables (each has the `--map-` prefix) | Canvas appearance |
| --- | --- |
| `background`, `city-fill`, `city-stroke`, `city-stroke-width` | Background and outline silhouette. |
| `road`, `road-width`, `road-opacity` | Boundary/road lines. |
| `zone-fill`, `zone-stroke`, `zone-fill-opacity`, `zone-stroke-opacity`, `zone-stroke-width` | Zone circles; omitted colours keep each zone's generated colour. |
| `neutral-store`, `marker-stroke`, `owned-stroke`, `marker-radius`, `marker-stroke-width` | Store markers. |
| `marker-label-color`, `marker-label-font` | Optional character inside a store marker. |
| `rating-radius`, `rating-stroke-width` | Live rating rings. |
| `label-background`, `name-color`, `secondary-text`, `name-font`, `population-font` | Zone labels; omitted name colour keeps the zone colour. |
| `foreground`, `furniture-font` | North arrow and scale text. |
| `dim-opacity`, `marker-label-overlap-opacity` | Selection dimming and marker overlap with labels. |

Lengths accept positive CSS pixel values or unitless pixel counts. Opacities are numbers
from 0 to 1. Colours and fonts use CSS syntax. Missing or invalid CSS values keep the
defaults. Explicit JavaScript `theme` options take precedence over CSS. Map geometry,
memberships and artwork colours stored in the outline remain supplied by the map data.
This themes canvas drawing; controls and legends use their normal CSS.

## Live state and optional controls

Create a live renderer with `mode: "live"`, then supply state:

```js
renderer.render({
  team: 'Team Alpha', // optional for a display showing every team
  storesByName: { 'Beta Store': { owner: 'Team Alpha', rating: 4 } },
  zonesByName: {},
});
```

Only supplied finite ratings get rings. Unknown owners are neutral. Preview suppresses
ownership/ratings even when state is supplied. An omitted team retains owner colors but
disables current-team emphasis. The host owns events, subscriptions, actions, and dialogs.

A store can supply an optional `markerLabel`, such as `"A"`, `"★"`, or `"⚙️"`, in its
map data. A live host can replace the character on each redraw:

```js
renderer.render({
  storesByName: { 'Beta Store': { owner: 'Team Alpha', rating: 4, markerLabel: 'A' } },
});
```

In live mode, omitting `markerLabel` uses the store's static character; explicitly setting
it to `null` or an empty string hides it. Nonstrings are ignored as an empty character.
Preview uses only static map data. Whitespace is trimmed and longer text uses its first
Unicode grapheme, keeping combined letters and emoji together in browsers with
`Intl.Segmenter`. Older browsers fall back to the first Unicode code point. Characters fit inside their
markers and follow marker focus/overlap opacity. They use the Stores layer; Labels controls
zone labels. Style them with `--map-marker-label-color` and `--map-marker-label-font`, or
JavaScript `theme.markerLabelColor` and `theme.markerLabelFont`. The host supplies characters;
the renderer does not infer them from a store name, owner, or story.

Import `attachMapInteractions` from `interactions.mjs` and `createMapControls` from
`controls.mjs` to add navigation and a legend. They are optional:

```js
import { attachMapInteractions } from '/map-renderer/interactions.mjs';
import { createMapControls } from '/map-renderer/controls.mjs';
const binding = attachMapInteractions(canvas, renderer, { onStoreActivate });
const controls = createMapControls(container, renderer, { mode: 'live', onExpand });
controls.refresh(state);
// On teardown: binding.destroy(); controls.destroy(); renderer.destroy();
```

Click a store or zone to select it; click it again, click blank space, or press Escape
to clear selection. Hover remains separate and resumes when the pointer moves to another
feature. `onStoreActivate(store)` opens host UI only when selecting a store, and optional
`onSelectionChange(selection)` receives `{ kind, name }` or `null` so a host can close details.
`onExpand()` returns the new expanded boolean;
optional `onReset()` can coordinate several maps. Load `map.css` and put the map container
under `.retail-map` for scoped styling. Drag/scroll navigate; arrows, +/−, and Home work
when the canvas is focused. Dragging never activates store details.

Layer labels are host-configurable while the underlying layer keys stay stable:

```js
createMapControls(container, renderer, {
  mode: 'preview',
  layerLabels: { city: 'Forest', roads: 'Trails' },
});
```

Omitted labels keep the current City/Roads/other defaults; any layer label can be replaced.
Zone labels stay centered and opaque, with no connector lines. Store markers draw above
labels; only the part of a marker covering a label uses 65% opacity. The rest retains its
normal opacity, including any focus dimming. The same rule applies to marker outlines and
live rating rings. Tune this with
`createMapRenderer(canvas, { data, theme: { markerLabelOverlapOpacity: 0.5 } })` (opacity from 0 to 1).
Labels that cannot fit inside the viewport are omitted; the legend retains all zone names.

## Renderer interface

| Method | Purpose |
| --- | --- |
| `render(state?)` | Retain and paint state; camera changes reuse it. |
| `pick(x,y)` | Return visible store metadata plus CSS x/y/r, or null. |
| `hitTest(x,y)` | Pick a store first, then a ground-radius zone. |
| `getData()`, `getViewport()` | Return defensive snapshots. |
| `setViewport(view,{notify:false})` | Apply a geographic camera silently. |
| `fitToOutline({notify:false})`, `zoom(factor,anchor?)`, `pan(dx,dy)` | Fit and navigate. |
| `getLayers()`, `setLayers(partial)` | Toggle city, roads, zones, labels, stores, ownership, ratings, furniture. |
| `getInteraction()`, `setInteraction(partial)` | Set hover, selectedStoreName, and selectedZoneName. Set both selections to null to clear them. |
| `destroy()` | Remove observers, DPR listeners, and pending frames; safe to call twice. |

All drawing, event, and picking coordinates use CSS pixels. DPR changes canvas backing
storage only. Zero-sized maps defer painting; resize and DPR changes repaint.
A viewport stores `{ center: [lng,lat], metersPerCssPixel }`. User navigation emits the
optional `onViewportChange`; synchronized setter calls stay silent.

## Projection and future integration

An optional `projectionStrategy` supplies `create/fit/zoom/pan`; the default
`TOP_DOWN_PROJECTION` is in `projection.mjs`. Created projections expose
`project/unproject/projectCircle`. Circle projection returns screen points/bounds; zone
picking inverse-projects into ground coordinates. Labels use bounds. North/scale use local
projection orientation and ground distance.

`createProjection` and `paintScene` are independent exports for hosts with their own
animation loop. The facade needs neither controls nor player-console page structure.

Future `visualization/` integration can import these sibling modules or move the complete
folder there. Internal imports stay relative; update consumer imports and server/Maven
paths when moving it. A future adapter maps event `storeName` and `ownerTeam` to
`storesByName[name].owner` and forwards real ratings. Game timing, animation, leaderboard,
and auction UI remain in that host.

The existing visualization grid has no longitude/latitude: adoption needs generated
geographic data or a separately designed isometric backend. Fixed isometric rendering,
interactive perspective tilt/rotation, and 3D buildings are distinct future features.

## Verification

From the repository root, with Node.js 22+ and the existing Java/Maven environment:

```bash
node --test map-renderer/test/*.test.mjs player-console/test/*.test.mjs map-generator/test/*.test.mjs
mvn -f game-server/pom.xml clean package
```

The Java build packages modules/styles under `static/map-renderer/`. Tests cover picking,
DPR, membership focus, labels, navigation, cleanup, relocated modules, static resources,
and API protection. Stop every preview/game server after browser checks.
