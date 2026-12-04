// The fixed reference latitude keeps the geographic camera stable while navigating.
const LAT_METERS = 111000;
const longitudeMeters = bbox => LAT_METERS * Math.cos((bbox.minLat + bbox.maxLat) / 2 * Math.PI / 180);
const cloneView = view => ({ center: [...view.center], metersPerCssPixel: view.metersPerCssPixel });

export function fitViewport(bbox, width, height, pad = 36) {
  if (!(width > 0 && height > 0 && Number.isFinite(width) && Number.isFinite(height))) throw new RangeError('Canvas dimensions must be finite and positive');
  const padding = Math.max(0, Math.min(pad, width / 4, height / 4));
  const metersPerCssPixel = Math.max(
    (bbox.maxLng - bbox.minLng) * longitudeMeters(bbox) / (width - 2 * padding),
    (bbox.maxLat - bbox.minLat) * LAT_METERS / (height - 2 * padding),
    Number.EPSILON,
  );
  return { center: [(bbox.minLng + bbox.maxLng) / 2, (bbox.minLat + bbox.maxLat) / 2], metersPerCssPixel };
}

export function createProjection(bbox, width, height, viewport) {
  const kLng = longitudeMeters(bbox), scale = viewport.metersPerCssPixel;
  const center = [...viewport.center];
  const projection = {
    metersPerCssPixel: scale,
    project: ([lng, lat]) => ({ x: width / 2 + (lng - center[0]) * kLng / scale, y: height / 2 - (lat - center[1]) * LAT_METERS / scale }),
    unproject: (x, y) => [center[0] + (x - width / 2) * scale / kLng, center[1] - (y - height / 2) * scale / LAT_METERS],
    projectCircle(center, radiusMeters) {
      const points = Array.from({ length: 128 }, (_, i) => {
        const angle = 2 * Math.PI * i / 128;
        return projection.project([center[0] + radiusMeters * Math.cos(angle) / kLng, center[1] + radiusMeters * Math.sin(angle) / LAT_METERS]);
      });
      const xs = points.map(p => p.x), ys = points.map(p => p.y), x = Math.min(...xs), y = Math.min(...ys);
      return { points, bounds: { x, y, width: Math.max(...xs) - x, height: Math.max(...ys) - y } };
    },
  };
  return projection;
}

export function makeProjection(bbox, width, height, pad = 0) {
  const projection = createProjection(bbox, width, height, fitViewport(bbox, width, height, pad));
  return (lat, lng) => projection.project([lng, lat]);
}

export function panViewport(bbox, viewport, dx, dy) {
  const view = cloneView(viewport);
  view.center[0] -= dx * view.metersPerCssPixel / longitudeMeters(bbox);
  view.center[1] += dy * view.metersPerCssPixel / LAT_METERS;
  return view;
}

export function zoomViewport(bbox, width, height, viewport, factor, anchor = { x: width / 2, y: height / 2 }) {
  if (!(Number.isFinite(factor) && factor > 0)) throw new RangeError('Zoom factor must be finite and positive');
  const before = createProjection(bbox, width, height, viewport).unproject(anchor.x, anchor.y);
  const view = cloneView(viewport); view.metersPerCssPixel /= factor;
  const after = createProjection(bbox, width, height, view).unproject(anchor.x, anchor.y);
  view.center[0] += before[0] - after[0]; view.center[1] += before[1] - after[1];
  return view;
}

export const TOP_DOWN_PROJECTION = Object.freeze({
  create: createProjection, fit: fitViewport, zoom: zoomViewport,
  pan: (bbox, width, height, view, dx, dy) => panViewport(bbox, view, dx, dy),
});

export function isPointInProjectedZone(projection, bbox, zone, x, y) {
  const [lng, lat] = projection.unproject(x, y);
  if (!Number.isFinite(lng) || !Number.isFinite(lat)) return false;
  return Math.hypot((lng - zone.center[0]) * longitudeMeters(bbox), (lat - zone.center[1]) * LAT_METERS) <= zone.radiusMeters;
}

export function getScaleBar(metersPerCssPixel, maxWidth = 120) {
  if (!(Number.isFinite(metersPerCssPixel) && metersPerCssPixel > 0 && Number.isFinite(maxWidth) && maxWidth > 0)) throw new RangeError('Scale and bar width must be finite and positive');
  const limit = metersPerCssPixel * maxWidth, power = 10 ** Math.floor(Math.log10(limit));
  const unit = [5, 2, 1].find(value => value * power <= limit) ?? 1;
  const meters = unit * power;
  return { meters, pixels: meters / metersPerCssPixel, label: `${meters >= 1000 ? meters / 1000 : meters} ${meters >= 1000 ? 'km' : 'm'}` };
}

export function getMapFurniture(projection, bbox, width, height, { northAnchor = { x: 24, y: 24 } } = {}) {
  const result = { north: null, scale: null, rects: [] };
  if (width < 80 || height < 100) return result;
  if (northAnchor) {
    const ground = projection.unproject(northAnchor.x, northAnchor.y);
    const northPoint = projection.project([ground[0], ground[1] + 100 / LAT_METERS]);
    const dx = northPoint.x - northAnchor.x, dy = northPoint.y - northAnchor.y, length = Math.hypot(dx, dy);
    if (Number.isFinite(length) && length > 0) {
      result.north = { ...northAnchor, dx: dx / length, dy: dy / length };
      result.rects.push({ x: northAnchor.x - 20, y: northAnchor.y - 20, width: 40, height: 52 });
    }
  }
  const scaleAnchor = { x: 24, y: height - 32 };
  const start = projection.unproject(scaleAnchor.x, scaleAnchor.y), end = projection.unproject(scaleAnchor.x + 1, scaleAnchor.y);
  const localScale = Math.hypot((end[0] - start[0]) * longitudeMeters(bbox), (end[1] - start[1]) * LAT_METERS);
  if (Number.isFinite(localScale) && localScale > 0) {
    result.scale = { ...scaleAnchor, ...getScaleBar(localScale, Math.min(120, width - 48)) };
    result.rects.push({ x: 16, y: height - 48, width: result.scale.pixels + 16, height: 40 });
  }
  return result;
}
