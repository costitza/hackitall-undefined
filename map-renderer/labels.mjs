import { DEFAULT_THEME } from './theme.mjs';

export function rectsOverlap(a, b) {
  return a.x < b.x + b.width && a.x + a.width > b.x
    && a.y < b.y + b.height && a.y + a.height > b.y;
}

const placementCache = new Map();
const copy = placements => placements.map(p => ({
  ...p, rect: { ...p.rect }, anchor: { ...p.anchor }, lines: [...p.lines],
  leader: p.leader ? { from: { ...p.leader.from }, to: { ...p.leader.to } } : null,
}));

/** Labels stay opaque at zone centers; marker overlap is handled while painting stores. */
export function placeZoneLabels(zones, {
  width, height, measureText,
  nameFont = DEFAULT_THEME.nameFont, populationFont = DEFAULT_THEME.populationFont,
  nameFontSize = 12, populationFontSize = 10,
}) {
  if (!(width > 0 && height > 0)) return [];
  const prepared = [...zones].sort((a, b) => a.name < b.name ? -1 : a.name > b.name ? 1 : 0).map(zone => {
    const lines = [zone.displayName ?? zone.name, 'pop ' + zone.population];
    const labelWidth = Math.ceil(Math.max(measureText(lines[0], nameFont), measureText(lines[1], populationFont))) + 12;
    return { name: zone.name, x: zone.x, y: zone.y, lines, labelWidth };
  });
  const key = JSON.stringify([prepared, width, height, nameFont, populationFont, nameFontSize, populationFontSize]);
  const cached = placementCache.get(key);
  if (cached) return copy(cached);
  const placements = [];
  for (const zone of prepared) {
    const w = zone.labelWidth, h = nameFontSize + populationFontSize + 12;
    const rect = { x: zone.x - w / 2, y: zone.y - h / 2, width: w, height: h };
    if (rect.x < 0 || rect.y < 0 || rect.x + w > width || rect.y + h > height) continue;
    const anchor = { x: zone.x, y: zone.y };
    const placement = { name: zone.name, rect, anchor, lines: zone.lines, populationOffset: nameFontSize + 8,
      leader: null, opacity: 1 };
    placements.push(placement);
  }
  if (placementCache.size >= 32) placementCache.delete(placementCache.keys().next().value);
  placementCache.set(key, copy(placements));
  return placements;
}
