import { getFocusSets } from './data.mjs';
import { getMapFurniture } from './projection.mjs';
import { placeZoneLabels } from './labels.mjs';
import { DEFAULT_THEME, getMarkerStyle, ratingColor } from './theme.mjs';
import { paintScenery } from './scenery.mjs';

const markerSegments = typeof Intl.Segmenter === 'function' ? new Intl.Segmenter(undefined, { granularity: 'grapheme' }) : null;
function getMarkerCharacter(store, state, mode) {
  const live = mode === 'live' ? state.storesByName?.[store.name] ?? {} : {};
  const value = Object.hasOwn(live, 'markerLabel') ? live.markerLabel : store.markerLabel;
  if (typeof value !== 'string' || !value.trim()) return '';
  const text = value.trim();
  return markerSegments ? markerSegments.segment(text)[Symbol.iterator]().next().value.segment : Array.from(text)[0];
}

function paintMarkerCharacter(ctx, character, x, y, radius, theme) {
  if (!character) return;
  ctx.save();
  ctx.beginPath(); ctx.arc(x, y, radius, 0, Math.PI * 2); ctx.clip();
  ctx.font = theme.markerLabelFont;
  const font = ctx.font, size = Number(font.match(/([\d.]+)px/)?.[1] ?? 9), metrics = ctx.measureText(character);
  const extent = Math.max(size, metrics.width, (metrics.actualBoundingBoxAscent ?? 0) + (metrics.actualBoundingBoxDescent ?? 0),
    (metrics.actualBoundingBoxLeft ?? 0) + (metrics.actualBoundingBoxRight ?? 0), 1);
  const scale = Math.min(1, radius * 1.5 / extent);
  ctx.font = font.replace(/([\d.]+)px/, () => size * scale + 'px');
  ctx.fillStyle = theme.markerLabelColor; ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
  ctx.fillText(character, x, y); ctx.restore();
}

function tracePoints(ctx, points, close = false) {
  ctx.beginPath();
  for (let i = 0; i < points.length; i++) {
    const { x, y } = points[i];
    if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
  }
  if (close) ctx.closePath();
}

function paintFurniture(ctx, furniture, theme) {
  ctx.save(); ctx.globalAlpha = 0.92;
  ctx.fillStyle = theme.background;
  for (const rect of furniture.rects) ctx.fillRect(rect.x, rect.y, rect.width, rect.height);
  ctx.globalAlpha = 1; ctx.strokeStyle = theme.foreground; ctx.fillStyle = theme.foreground;
  ctx.lineWidth = 1; ctx.font = theme.furnitureFont; ctx.textBaseline = 'top';
  if (furniture.north) {
    const { x, y, dx, dy } = furniture.north;
    const tip = { x: x + dx * 14, y: y + dy * 14 };
    tracePoints(ctx, [{ x: x - dx * 6, y: y - dy * 6 }, tip]); ctx.stroke();
    tracePoints(ctx, [
      { x: tip.x - dx * 5 - dy * 3, y: tip.y - dy * 5 + dx * 3 }, tip,
      { x: tip.x - dx * 5 + dy * 3, y: tip.y - dy * 5 - dx * 3 },
    ]); ctx.stroke();
    ctx.textAlign = 'center'; ctx.fillText('N', x, y + 18);
  }
  if (furniture.scale) {
    const { x, y, pixels, label } = furniture.scale;
    tracePoints(ctx, [{ x, y: y - 3 }, { x, y: y + 3 }, { x, y }, { x: x + pixels, y }, { x: x + pixels, y: y - 3 }, { x: x + pixels, y: y + 3 }]);
    ctx.stroke(); ctx.textAlign = 'left'; ctx.fillText(label, x, y + 8);
  }
  ctx.restore();
}

function paintMarkerOverLabels(ctx, draw, marker, radius, labels, alpha, overlapOpacity, width, height) {
  const overlaps = labels.map(label => label.rect).filter(rect => {
    const dx = marker.x - Math.max(rect.x, Math.min(marker.x, rect.x + rect.width));
    const dy = marker.y - Math.max(rect.y, Math.min(marker.y, rect.y + rect.height));
    return Math.hypot(dx, dy) < radius;
  });
  if (!overlaps.length) { draw(alpha); return; }
  if (overlaps.some(rect => marker.x - radius >= rect.x && marker.x + radius <= rect.x + rect.width
    && marker.y - radius >= rect.y && marker.y + radius <= rect.y + rect.height)) {
    draw(alpha * overlapOpacity); return;
  }
  // Intersect each rectangle's complement: this excludes their union even where labels overlap.
  ctx.save();
  for (const rect of overlaps) {
    ctx.beginPath(); ctx.rect(0, 0, width, height); ctx.rect(rect.x, rect.y, rect.width, rect.height);
    ctx.clip('evenodd');
  }
  draw(alpha); ctx.restore();
  // Nonzero winding combines the label rectangles into one mask without double fading.
  ctx.save(); ctx.beginPath();
  for (const rect of overlaps) ctx.rect(rect.x, rect.y, rect.width, rect.height);
  ctx.clip(); draw(alpha * overlapOpacity); ctx.restore();
}

/** Draw one frame in CSS pixels and return its hit and label index. */
export function paintScene(ctx, data, liveState = {}, projection, presentation = {}) {
  const { mode = 'preview', width, height, interaction = {} } = presentation;
  const theme = { ...DEFAULT_THEME, ...presentation.theme };
  const layers = { city: true, roads: true, zones: true, labels: true, stores: true,
    ownership: mode === 'live', ratings: mode === 'live', furniture: true, ...presentation.layers };
  const index = { markers: [], zones: [], labels: [] };
  if (!(width > 0 && height > 0)) return index;
  const state = liveState ?? {};
  const focus = getFocusSets(data, interaction, state);
  const opacity = (kind, name) => !focus.active || focus[kind].has(name) ? 1 : theme.dimOpacity;
  ctx.save(); ctx.globalAlpha = 1; ctx.globalCompositeOperation = 'source-over'; ctx.setLineDash([]);
  ctx.fillStyle = theme.background; ctx.fillRect(0, 0, width, height);

  // Preserve the supplied city and every boundary polyline in their original order.
  if (layers.city && data.outline.silhouette?.length) {
    tracePoints(ctx, data.outline.silhouette.map(point => projection.project(point)), true);
    ctx.fillStyle = theme.cityFill; ctx.fill();
    ctx.strokeStyle = theme.cityStroke; ctx.lineWidth = theme.cityStrokeWidth; ctx.stroke();
  }
  if (layers.city && data.outline.scenery?.length) {
    const overrides = data.outline.sceneryThemeOverrides;
    paintScenery(ctx, data.outline.scenery, projection, theme,
      overrides && Object.hasOwn(overrides, theme.id) ? overrides[theme.id] : undefined);
  }
  if (layers.roads) {
    ctx.globalAlpha = theme.roadOpacity; ctx.strokeStyle = theme.road; ctx.lineWidth = theme.roadWidth;
    for (const road of data.outline.boundary) {
      if (!road.length) continue;
      tracePoints(ctx, road.map(point => projection.project(point))); ctx.stroke();
    }
    ctx.globalAlpha = 1;
  }

  const projectedZones = data.zones.map(zone => {
    const point = projection.project(zone.center), shape = projection.projectCircle(zone.center, zone.radiusMeters);
    const actual = mode === 'live' ? state.zonesByName?.[zone.name]?.population : undefined;
    const population = typeof actual === 'number' && Number.isFinite(actual) ? actual : zone.population;
    return { ...zone, center: [...zone.center], ...point, points: shape.points, bounds: shape.bounds, population };
  });
  if (layers.zones) {
    index.zones = projectedZones;
    for (const zone of projectedZones) {
      const alpha = opacity('zones', zone.name);
      tracePoints(ctx, zone.points, true);
      ctx.globalAlpha = theme.zoneFillOpacity * alpha; ctx.fillStyle = theme.zoneFill ?? zone.c; ctx.fill();
      ctx.globalAlpha = theme.zoneStrokeOpacity * alpha; ctx.strokeStyle = theme.zoneStroke ?? zone.c;
      ctx.lineWidth = theme.zoneStrokeWidth; ctx.stroke();
    }
  }

  ctx.globalAlpha = 1;

  const furniture = layers.furniture ? getMapFurniture(projection, data.outline.bbox, width, height, presentation.furniture)
    : { north: null, scale: null, rects: [] };
  if (layers.furniture) paintFurniture(ctx, furniture, theme);
  if (layers.labels) {
    // Canvas normalizes relative/point font sizes to pixels; keep the default 12/10 layout.
    const fontSize = (font, fallback) => {
      ctx.font = font;
      return Number(ctx.font.match(/([\d.]+)px/)?.[1] ?? fallback);
    };
    index.labels = placeZoneLabels(projectedZones, { width, height,
      nameFont: theme.nameFont, populationFont: theme.populationFont,
      nameFontSize: fontSize(theme.nameFont, 12), populationFontSize: fontSize(theme.populationFont, 10),
      measureText(text, font) { ctx.font = font; return ctx.measureText(text).width; } });
    const zonesByName = new Map(projectedZones.map(zone => [zone.name, zone]));
    for (const label of index.labels) {
      const alpha = opacity('zones', label.name) * label.opacity, zone = zonesByName.get(label.name), rect = label.rect;
      ctx.globalAlpha = alpha * 0.94; ctx.fillStyle = theme.labelBackground;
      ctx.fillRect(rect.x, rect.y, rect.width, rect.height);
      ctx.globalAlpha = alpha; ctx.textAlign = 'center'; ctx.textBaseline = 'top';
      ctx.font = theme.nameFont; ctx.fillStyle = theme.nameColor ?? zone.c; ctx.fillText(label.lines[0], rect.x + rect.width / 2, rect.y + 4);
      ctx.font = theme.populationFont; ctx.fillStyle = theme.secondaryText; ctx.fillText(label.lines[1], rect.x + rect.width / 2, rect.y + label.populationOffset);
    }
  }
  if (layers.stores) {
    for (const store of data.stores) {
      const { x, y } = projection.project([store.lng, store.lat]);
      const style = getMarkerStyle(store, state, mode, theme), r = style.radius;
      const character = getMarkerCharacter(store, state, mode);
      const marker = { ...store, zones: [...store.zones], x, y, r };
      index.markers.push(marker);
      const ring = mode === 'live' && layers.ratings && style.rating !== null;
      const radius = Math.max(r + theme.markerStrokeWidth / 2, ring ? theme.ratingRadius + theme.ratingStrokeWidth / 2 : 0);
      const draw = alpha => {
        ctx.globalAlpha = alpha;
        if (ring) {
          ctx.beginPath(); ctx.arc(x, y, theme.ratingRadius, -Math.PI / 2, -Math.PI / 2 + style.rating / 5 * Math.PI * 2);
          ctx.strokeStyle = ratingColor(style.rating); ctx.lineWidth = theme.ratingStrokeWidth; ctx.stroke();
        }
        ctx.beginPath(); ctx.arc(x, y, r, 0, Math.PI * 2);
        ctx.fillStyle = mode === 'live' && layers.ownership ? style.fill : theme.neutralStore; ctx.fill();
        ctx.strokeStyle = mode === 'live' && layers.ownership ? style.stroke : theme.markerStroke;
        ctx.lineWidth = theme.markerStrokeWidth; ctx.stroke();
        paintMarkerCharacter(ctx, character, x, y, r, theme);
      };
      paintMarkerOverLabels(ctx, draw, marker, radius, index.labels, opacity('stores', store.name), theme.markerLabelOverlapOpacity, width, height);
    }
  }
  ctx.restore();
  return index;
}
