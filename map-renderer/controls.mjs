import { DEFAULT_THEME, getTeamColor } from './theme.mjs';
import { formatTeamName } from './teamNames.mjs';

const LAYER_LABELS = {
  city: 'City', roads: 'Roads', zones: 'Zones', labels: 'Labels', stores: 'Stores',
  furniture: 'North and scale', ownership: 'Ownership', ratings: 'Ratings',
};

/** Optional DOM UI; the supplied container, renderer and callbacks own its context. */
export function createMapControls(container, renderer, { mode = 'preview', onExpand, onReset, layerLabels = {} } = {}) {
  const document = container.ownerDocument;
  const removers = [], layerButtons = new Map();
  let destroyed = false, lastState = {};
  const addedScope = !container.classList.contains('retail-map');
  if (addedScope) container.classList.add('retail-map');
  const node = (tag, className, text) => {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  };
  const root = node('div', 'retail-map-controls');
  const toolbar = node('div', 'retail-map-toolbar');
  toolbar.setAttribute('role', 'group'); toolbar.setAttribute('aria-label', 'Map navigation');
  const layers = node('div', 'retail-map-layers');
  layers.setAttribute('role', 'group'); layers.setAttribute('aria-label', 'Visible map layers');
  const legend = node('div', 'retail-map-legend');
  legend.setAttribute('aria-label', 'Map legend');
  root.append(toolbar, layers, legend); container.append(root);
  const bind = (button, callback) => {
    const handler = () => { if (!destroyed) callback(); };
    button.addEventListener('click', handler);
    removers.push(() => button.removeEventListener('click', handler));
  };
  const button = (text, label) => {
    const element = node('button', 'retail-map-button', text);
    element.setAttribute('type', 'button'); element.setAttribute('aria-label', label);
    return element;
  };
  const action = (name, text, label, callback) => {
    const element = button(text, label); element.setAttribute('data-map-action', name);
    bind(element, () => callback(element)); toolbar.append(element); return element;
  };
  action('zoom-in', '+', 'Zoom in', () => renderer.zoom(2));
  action('zoom-out', '−', 'Zoom out', () => renderer.zoom(0.5));
  action('reset', 'Reset', 'Fit the complete map', () => {
    if (onReset) onReset(); else renderer.fitToOutline({ notify: true });
  });
  if (onExpand) {
    const expand = action('expand', 'Expand', 'Expand map', element => {
      const expanded = !!onExpand(); element.setAttribute('aria-expanded', String(expanded));
      element.setAttribute('aria-label', expanded ? 'Restore map size' : 'Expand map');
      element.textContent = expanded ? 'Restore' : 'Expand';
    });
    expand.setAttribute('aria-expanded', 'false');
  }
  for (const [key, defaultLabel] of Object.entries(LAYER_LABELS)) {
    if (mode !== 'live' && (key === 'ownership' || key === 'ratings')) continue;
    const label = layerLabels[key] ?? defaultLabel;
    const element = button(label, 'Show ' + label.toLowerCase());
    element.setAttribute('data-map-layer', key);
    bind(element, () => { renderer.setLayers({ [key]: !renderer.getLayers()[key] }); refresh(lastState); });
    layers.append(element); layerButtons.set(key, element);
  }

  const legendRow = (name, detail, color) => {
    const row = node('div', 'retail-map-legend-row'), swatch = node('span', 'retail-map-swatch');
    swatch.setAttribute('aria-hidden', 'true'); swatch.style.backgroundColor = color;
    row.append(swatch, node('span', 'retail-map-legend-name', name));
    if (detail) row.append(node('span', 'retail-map-legend-detail', detail));
    return row;
  };
  function refresh(liveState = lastState) {
    if (destroyed) return;
    lastState = liveState ?? {};
    const visible = renderer.getLayers();
    for (const [key, element] of layerButtons) element.setAttribute('aria-pressed', String(!!visible[key]));
    legend.replaceChildren();
    legend.append(node('span', 'retail-map-legend-heading', 'Legend'));
    for (const zone of renderer.getData().zones) {
      const actual = mode === 'live' ? lastState.zonesByName?.[zone.name]?.population : undefined;
      const population = typeof actual === 'number' && Number.isFinite(actual) ? actual : zone.population;
      const row = legendRow(zone.name, 'pop ' + population, zone.c);
      row.setAttribute('data-map-zone', zone.name); legend.append(row);
    }
    legend.append(legendRow('Store', '', DEFAULT_THEME.neutralStore));
    if (mode === 'live') {
      const states = Object.values(lastState.storesByName ?? {});
      const owners = [...new Set(states.map(s => s.owner).filter(owner => typeof owner === 'string' && owner))].sort();
      for (const owner of owners) {
        const color = getTeamColor(owner, { state: lastState });
        const label = formatTeamName(owner, lastState.teamDisplayNames ?? {});
        const row = legendRow(label, '', color); row.setAttribute('data-map-owner', owner); legend.append(row);
      }
      if (states.some(s => typeof s.rating === 'number' && Number.isFinite(s.rating))) {
        const row = legendRow('Rating ring', 'Actual rating, 0–5', '#54ce98');
        row.setAttribute('data-map-rating', ''); legend.append(row);
      }
    }
  }
  refresh();
  return { refresh, destroy() {
    if (destroyed) return;
    destroyed = true; for (const remove of removers) remove();
    root.remove(); if (addedScope) container.classList.remove('retail-map');
  } };
}
