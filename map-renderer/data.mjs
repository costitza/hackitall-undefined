// Geographic contracts are shared; consumer transport and live state stay outside.
import { normalizeScenery, normalizeSceneryThemeOverrides } from './scenery.mjs';
const fail = (asset, field) => { throw new TypeError(`${asset}: invalid ${field}`); };
const finite = (value, asset, field) => { if (!Number.isFinite(value)) fail(asset, field); return value; };
const name = (value, asset, field) => { if (typeof value !== 'string' || !value.trim()) fail(asset, field); return value; };
const coordinate = (value, asset, field) => {
  if (!Array.isArray(value) || value.length !== 2) fail(asset, field);
  return value.map(v => finite(v, asset, field));
};
const regionBoundary = geometry => {
  if (!geometry || !['Polygon', 'MultiPolygon'].includes(geometry.type) || !Array.isArray(geometry.coordinates)) fail('outline', 'region');
  const polygons = geometry.type === 'Polygon' ? [geometry.coordinates] : geometry.coordinates;
  if (!polygons.length) fail('outline', 'region polygons');
  return polygons.flatMap((rings, i) => {
    if (!Array.isArray(rings) || !rings.length) fail('outline', `region polygon ${i}`);
    return rings.map((ring, j) => {
      if (!Array.isArray(ring) || ring.length < 3) fail('outline', `region ring ${i}/${j}`);
      const points = ring.map(p => {
        if (!Array.isArray(p) || p.length < 2) fail('outline', `region ring ${i}/${j}`);
        return coordinate(p.slice(0, 2), 'outline', `region ring ${i}/${j}`);
      });
      const first = points[0], last = points.at(-1);
      if (first[0] !== last[0] || first[1] !== last[1]) points.push([...first]);
      return points;
    });
  });
};

export function normalizeMapData(raw) {
  if (!raw?.outline || typeof raw.outline !== 'object') fail('outline', 'asset');
  const source = raw.outline.bbox;
  if (!source) fail('outline', 'bbox');
  const bbox = {
    minLng: finite(source.minLng ?? source.minX, 'outline', 'bbox.minLng'),
    minLat: finite(source.minLat ?? source.minY, 'outline', 'bbox.minLat'),
    maxLng: finite(source.maxLng ?? source.maxX, 'outline', 'bbox.maxLng'),
    maxLat: finite(source.maxLat ?? source.maxY, 'outline', 'bbox.maxLat'),
  };
  if (bbox.maxLng <= bbox.minLng || bbox.maxLat <= bbox.minLat) fail('outline', 'bbox spans');
  let boundary = raw.outline.boundary ?? raw.outline.centura ?? [];
  if (!Array.isArray(boundary)) fail('outline', 'boundary');
  if (!boundary.length && raw.outline.region !== undefined) boundary = regionBoundary(raw.outline.region);
  if (boundary.length && typeof boundary[0]?.[0] === 'number') boundary = [boundary];
  boundary = boundary.map((line, i) => {
    if (!Array.isArray(line)) fail('outline', `boundary[${i}]`);
    return line.map((point, j) => coordinate(point, 'outline', `boundary[${i}][${j}]`));
  });
  let silhouette = raw.outline.silhouette ?? raw.outline.city ?? null;
  if (silhouette != null && !Array.isArray(silhouette)) fail('outline', 'silhouette');
  silhouette = silhouette?.length ? silhouette.map((point, i) => coordinate(point, 'outline', `silhouette[${i}]`)) : null;
  if (!Array.isArray(raw.zones)) fail('zones', 'array');
  const zones = raw.zones.map((zone, i) => {
    const field = `zones[${i}]`;
    if (!zone || typeof zone !== 'object') fail('zones', field);
    const result = structuredClone(zone);
    name(zone.name, 'zones', `${field}.name`);
    result.center = coordinate(zone.center, 'zones', `${field}.center`);
    finite(zone.population, 'zones', `${field}.population`);
    if (finite(zone.radiusMeters, 'zones', `${field}.radiusMeters`) < 0) fail('zones', `${field}.radiusMeters`);
    return result;
  });
  if (!Array.isArray(raw.stores)) fail('stores', 'array');
  const stores = raw.stores.map((store, i) => {
    const field = `stores[${i}]`;
    if (!store || typeof store !== 'object') fail('stores', field);
    name(store.name, 'stores', `${field}.name`);
    finite(store.lng, 'stores', `${field}.lng`); finite(store.lat, 'stores', `${field}.lat`);
    finite(store.shelfCapacity, 'stores', `${field}.shelfCapacity`);
    if (!Array.isArray(store.zones)) fail('stores', `${field}.zones`);
    store.zones.forEach((zone, j) => name(zone, 'stores', `${field}.zones[${j}]`));
    return structuredClone(store);
  });
  const outline = { bbox, boundary, silhouette };
  if (raw.outline.scenery !== undefined) outline.scenery = normalizeScenery(raw.outline.scenery);
  if (raw.outline.sceneryThemeOverrides !== undefined)
    outline.sceneryThemeOverrides = normalizeSceneryThemeOverrides(raw.outline.sceneryThemeOverrides);
  return { outline, zones, stores };
}

export function normalizeTeamName(team) {
  return typeof team === 'string' ? team.replace(/^Team /, '') : '';
}

export function getFocusSets(data, interaction = {}, state = {}) {
  const stores = new Set(), zones = new Set();
  const addStore = storeName => {
    const store = data.stores.find(item => item.name === storeName);
    if (store) { stores.add(store.name); store.zones.forEach(zone => zones.add(zone)); }
  };
  const focus = interaction.selectedTeamName ? { kind: 'team', name: interaction.selectedTeamName } : interaction.hover ?? (interaction.selectedStoreName
    ? { kind: 'store', name: interaction.selectedStoreName }
    : interaction.selectedZoneName ? { kind: 'zone', name: interaction.selectedZoneName } : null);
  if (focus?.kind === 'store') addStore(focus.name);
  if (focus?.kind === 'team' && focus.name) {
    for (const store of data.stores) if (state.storesByName?.[store.name]?.owner === focus.name) addStore(store.name);
  }
  if (focus?.kind === 'zone' && data.zones.some(zone => zone.name === focus.name)) {
    zones.add(focus.name);
    for (const store of data.stores) if (store.zones.includes(focus.name)) stores.add(store.name);
  }
  return { active: stores.size > 0 || zones.size > 0, stores, zones };
}
