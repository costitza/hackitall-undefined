import { normalizeTeamName } from './data.mjs';

export const TEAM_COLORS = Object.freeze({
  Alpha: '#4a9eff', Beta: '#ff6b6b', Gamma: '#b78bff', Delta: '#2fd4a7', Epsilon: '#ff9f43',
  Zeta: '#22cbe6', Eta: '#ed64b4', Theta: '#e3cf45',
});

// Separated in hue, saturation and lightness; the first eight retain the demo palette.
const CONTESTANT_COLORS = Object.freeze([...Object.values(TEAM_COLORS),
  '#7c6f3c', '#3c737c', '#309720', '#79f924', '#debfba', '#b15425',
  '#9624f9', '#a55061', '#d0deba', '#0663ef', '#bac4de', '#469178',
]);
const rosterPalettes = new WeakMap();

function rosterPalette(roster) {
  if (!roster || typeof roster !== 'object') return {};
  if (rosterPalettes.has(roster)) return rosterPalettes.get(roster);
  const names = [...new Set(Array.isArray(roster) ? roster : Object.keys(roster))]
    .filter(name => typeof name === 'string' && name.trim() && name !== 'Spectator').sort();
  const palette = Object.create(null), used = new Set();
  for (const name of names) {
    const key = normalizeTeamName(name);
    if (Object.hasOwn(TEAM_COLORS, key) && !used.has(TEAM_COLORS[key])) {
      palette[name] = TEAM_COLORS[key]; used.add(palette[name]);
    }
  }
  const available = CONTESTANT_COLORS.filter(color => !used.has(color));
  for (const name of names) if (!Object.hasOwn(palette, name) && available.length) palette[name] = available.shift();
  rosterPalettes.set(roster, palette);
  return palette;
}

function chartColor(color, cssLightness) {
  if (!cssLightness) return color;
  const channels = [1, 3, 5].map(offset => parseInt(color.slice(offset, offset + 2), 16) / 255);
  const [red, green, blue] = channels, min = Math.min(...channels), max = Math.max(...channels);
  const delta = max - min, lightness = (min + max) / 2;
  const saturation = delta ? delta / (1 - Math.abs(2 * lightness - 1)) : 0;
  const hue = !delta ? 0 : 60 * (max === red ? ((green - blue) / delta + 6) % 6
    : max === green ? (blue - red) / delta + 2 : (red - green) / delta + 4);
  // Retain each palette color's lightness differences as the chart theme changes.
  return 'hsl(' + hue.toFixed(3) + ' ' + (saturation * 100).toFixed(3) + '% calc('
    + cssLightness + ' * ' + (lightness / 0.65).toFixed(4) + '))';
}

export const DEFAULT_THEME = Object.freeze({
  background: '#080d16', cityFill: '#15243a', cityStroke: '#29415e', cityStrokeWidth: 1,
  road: '#ac9156', roadOpacity: 0.65, roadWidth: 1,
  zoneFillOpacity: 0.1, zoneStrokeOpacity: 0.65, zoneStrokeWidth: 1,
  neutralStore: '#7b8698', markerStroke: '#bac5d4', ownedStroke: '#ffffff',
  markerRadius: 6, ratingRadius: 9, markerStrokeWidth: 1, ratingStrokeWidth: 1.5,
  markerLabelColor: '#080d16',
  markerLabelFont: '700 9px system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif',
  foreground: '#e3ebf7', secondaryText: '#a7b7cb', labelBackground: '#101d2c',
  markerLabelOverlapOpacity: 0.45,
  nameFont: '600 12px system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif',
  populationFont: '10px system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif',
  furnitureFont: '11px system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif',
  dimOpacity: 0.18, teamColors: TEAM_COLORS,
});

// The complete server roster assigns unique slots to twenty contestants on every client.
export function getTeamColor(team, { palette = TEAM_COLORS, neutral = DEFAULT_THEME.neutralStore, cssLightness, state } = {}) {
  const key = normalizeTeamName(team);
  if (!key.trim()) return neutral;
  if (palette !== TEAM_COLORS) {
    if (Object.hasOwn(palette, team)) return palette[team];
    if (Object.hasOwn(palette, key)) return palette[key];
  }
  const assigned = rosterPalette(state?.teamRoster ?? state?.teamDisplayNames);
  if (Object.hasOwn(assigned, team)) {
    const color = assigned[team];
    return Object.hasOwn(TEAM_COLORS, key) && color === TEAM_COLORS[key] ? color : chartColor(color, cssLightness);
  }
  if (Object.hasOwn(palette, key)) return palette[key];
  // Legacy/partial snapshots without the complete roster keep a stable fallback.
  let hue = 0;
  for (const character of key) hue = (hue * 31 + character.codePointAt(0)) % 360;
  if (cssLightness) return 'hsl(' + hue + ' 48% ' + cssLightness + ')';
  // Convert HSL (48% saturation, 65% lightness) to hex for both CSS and canvas zone shading.
  const lightness = 0.65, amplitude = 0.48 * Math.min(lightness, 1 - lightness);
  return '#' + [0, 8, 4].map(offset => {
    const channel = (offset + hue / 30) % 12;
    const value = lightness - amplitude * Math.max(-1, Math.min(channel - 3, 9 - channel, 1));
    return Math.round(value * 255).toString(16).padStart(2, '0');
  }).join('');
}

// CSS supplies presentation only. Optional colours otherwise keep the map data's colours.
const cssFields = Object.entries({ ...DEFAULT_THEME, zoneFill: '', zoneStroke: '', nameColor: '', ratingFill: '', ratingEmpty: '',
  sceneryPrimaryStroke: '', scenerySecondaryStroke: '', sceneryAccentStroke: '', scenerySurveyStroke: '' })
  .filter(([, value]) => typeof value === 'number' || typeof value === 'string')
  .map(([key, value]) => ({ key, property: '--map-' + key.replace(/[A-Z]/g, c => '-' + c.toLowerCase()),
    kind: typeof value === 'number' ? (/Opacity$/.test(key) ? 'opacity' : 'length') : (/Font$/.test(key) ? 'font' : 'color') }));

/** Read inherited canvas CSS variables. Call again after a stylesheet/class change. */
export function readCanvasTheme(canvas) {
  const view = canvas.ownerDocument?.defaultView ?? globalThis;
  if (typeof view.getComputedStyle !== 'function') return {};
  const style = view.getComputedStyle(canvas), theme = {};
  for (const { key, property, kind } of cssFields) {
    const value = style.getPropertyValue(property).trim();
    if (!value) continue;
    if (kind === 'length' || kind === 'opacity') {
      const match = value.match(/^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)(px)?$/i);
      if (!match || (kind === 'opacity' && match[2])) continue;
      const number = Number(match[1]);
      if (!Number.isFinite(number) || (kind === 'opacity' ? number < 0 || number > 1 : number <= 0)) continue;
      theme[key] = number;
    } else if (!/^(initial|inherit|unset|revert|revert-layer)$/i.test(value)
      && (!view.CSS?.supports || view.CSS.supports(kind, value))) theme[key] = value;
  }
  return theme;
}

/** Only host-supplied, finite live ratings and real owners decorate markers. */
export function getMarkerStyle(store, liveState = {}, mode = 'preview', theme = DEFAULT_THEME) {
  const style = { ...DEFAULT_THEME, ...theme };
  const live = mode === 'live' ? liveState?.storesByName?.[store.name] ?? {} : {};
  const rating = typeof live.rating === 'number' && Number.isFinite(live.rating)
    ? Math.max(0, Math.min(5, live.rating)) : null;
  const owned = mode === 'live' && !!live.owner && live.owner === liveState?.team;
  return {
    fill: getTeamColor(live.owner, { palette: style.teamColors, neutral: style.neutralStore, state: liveState }),
    stroke: owned ? style.ownedStroke : style.markerStroke,
    radius: style.markerRadius, rating, owned,
  };
}

export function ratingColor(rating) {
  return rating >= 4 ? '#54ce98' : rating >= 2.5 ? '#e1b955' : '#eb7979';
}
