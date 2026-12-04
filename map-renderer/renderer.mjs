import { normalizeMapData } from './data.mjs';
import { TOP_DOWN_PROJECTION, isPointInProjectedZone } from './projection.mjs';
import { paintScene } from './paint.mjs';
import { readCanvasTheme } from './theme.mjs';

const snapshot = value => structuredClone(value);
const validViewport = view => {
  if (!Array.isArray(view?.center) || view.center.length !== 2 || !view.center.every(Number.isFinite) || !Number.isFinite(view.metersPerCssPixel) || view.metersPerCssPixel <= 0) throw new TypeError('Invalid viewport: finite center and positive metersPerCssPixel required');
  return snapshot(view);
};

export function createMapRenderer(canvas, { data: source, mode = 'live', layers: initialLayers = {}, theme, projectionStrategy = TOP_DOWN_PROJECTION, onViewportChange, painter = paintScene } = {}) {
  if (mode !== 'live' && mode !== 'preview') throw new TypeError('Map mode must be live or preview');
  if (!canvas?.getContext) throw new TypeError('A canvas must be supplied');
  const context = canvas.getContext('2d');
  if (!context) throw new TypeError('A 2D canvas context is required');
  for (const method of ['create', 'fit', 'zoom', 'pan']) if (typeof projectionStrategy?.[method] !== 'function') throw new TypeError(`Projection strategy requires ${method}`);
  const data = normalizeMapData(source), bbox = data.outline.bbox;
  let layers = { city: true, roads: true, zones: true, labels: true, stores: true, ownership: mode === 'live', ratings: mode === 'live', furniture: true };
  const updateLayers = partial => {
    for (const [key, value] of Object.entries(partial)) {
      if (!(key in layers) || typeof value !== 'boolean') throw new TypeError(`Invalid map layer: ${key}`);
      layers[key] = value;
    }
  };
  updateLayers(initialLayers);
  let interaction = { hover: null, selectedStoreName: null, selectedZoneName: null }, viewport = null, lastState = {};
  let index = { markers: [], zones: [] }, projection = null, destroyed = false, fitted = true;
  let pendingFrame = null, mediaQuery = null, removeDprListener = () => {};
  const dimensions = () => ({ width: canvas.clientWidth, height: canvas.clientHeight });
  const visible = ({ width, height }) => Number.isFinite(width) && Number.isFinite(height) && width > 0 && height > 0;
  const fit = (width, height) => validViewport(projectionStrategy.fit(bbox, width, height, 36));
  const notify = () => onViewportChange?.(snapshot(viewport));

  function render(state = lastState) {
    if (destroyed) return;
    lastState = snapshot(state ?? {});
    const { width, height } = dimensions();
    if (!visible({ width, height })) { index = { markers: [], zones: [] }; projection = null; return; }
    if (!viewport) viewport = fit(width, height);
    const dpr = Number.isFinite(globalThis.devicePixelRatio) ? Math.max(1, globalThis.devicePixelRatio) : 1;
    const backingWidth = Math.round(width * dpr), backingHeight = Math.round(height * dpr);
    if (canvas.width !== backingWidth) canvas.width = backingWidth;
    if (canvas.height !== backingHeight) canvas.height = backingHeight;
    context.setTransform(dpr, 0, 0, dpr, 0, 0);
    projection = projectionStrategy.create(bbox, width, height, snapshot(viewport));
    index = painter(context, data, lastState, projection, { mode, theme: { ...readCanvasTheme(canvas), ...theme },
      layers: snapshot(layers), interaction: snapshot(interaction), width, height });
  }

  function schedulePaint() {
    if (destroyed || pendingFrame != null) return;
    if (typeof globalThis.requestAnimationFrame !== 'function') { render(); return; }
    pendingFrame = globalThis.requestAnimationFrame(() => { pendingFrame = null; render(); });
  }

  function watchDpr() {
    removeDprListener();
    const matchMedia = globalThis.matchMedia ?? globalThis.window?.matchMedia?.bind(globalThis.window);
    if (!matchMedia || destroyed) return;
    mediaQuery = matchMedia(`(resolution: ${Number.isFinite(globalThis.devicePixelRatio) ? Math.max(1, globalThis.devicePixelRatio) : 1}dppx)`);
    const changed = () => { if (!destroyed) { watchDpr(); schedulePaint(); } };
    if (mediaQuery.addEventListener) {
      mediaQuery.addEventListener('change', changed);
      removeDprListener = () => mediaQuery.removeEventListener('change', changed);
    } else if (mediaQuery.addListener) {
      mediaQuery.addListener(changed); removeDprListener = () => mediaQuery.removeListener(changed);
    }
  }

  const observer = typeof globalThis.ResizeObserver === 'function' ? new globalThis.ResizeObserver(() => {
    if (destroyed) return;
    const { width, height } = dimensions();
    if (fitted && visible({ width, height })) viewport = fit(width, height);
    schedulePaint();
  }) : null;
  observer?.observe(canvas); watchDpr(); render();

  function pick(x, y) {
    if (destroyed || !layers.stores || !projection || !Number.isFinite(x) || !Number.isFinite(y)) return null;
    let nearest = null, distance = Infinity;
    for (const marker of index.markers ?? []) {
      const current = Math.hypot(x - marker.x, y - marker.y);
      if (current <= marker.r && current < distance) { nearest = marker; distance = current; }
    }
    return nearest ? snapshot(nearest) : null;
  }

  function setViewport(view, { notify: emit = false } = {}) {
    if (destroyed) return snapshot(viewport);
    viewport = validViewport(view); fitted = false; render();
    if (emit) notify();
    return snapshot(viewport);
  }

  function fitToOutline({ notify: emit = false } = {}) {
    if (destroyed) return snapshot(viewport);
    const { width, height } = dimensions(); fitted = true;
    if (visible({ width, height })) { viewport = fit(width, height); render(); if (emit) notify(); }
    return snapshot(viewport);
  }

  function navigate(view) {
    const next = validViewport(view);
    if (next.metersPerCssPixel === viewport.metersPerCssPixel && next.center[0] === viewport.center[0] && next.center[1] === viewport.center[1]) return snapshot(viewport);
    return setViewport(next, { notify: true });
  }

  return {
    render, pick,
    hitTest(x, y) {
      const store = pick(x, y);
      if (store) return { kind: 'store', name: store.name, store };
      if (destroyed || !layers.zones || !projection || !Number.isFinite(x) || !Number.isFinite(y)) return null;
      let smallest = null;
      for (const zone of index.zones ?? []) if ((!smallest || zone.radiusMeters < smallest.radiusMeters) && isPointInProjectedZone(projection, bbox, zone, x, y)) smallest = zone;
      return smallest ? { kind: 'zone', name: smallest.name } : null;
    },
    getData: () => snapshot(data),
    getViewport: () => snapshot(viewport), setViewport, fitToOutline,
    zoom(factor, anchor) {
      if (destroyed) return snapshot(viewport);
      if (!(Number.isFinite(factor) && factor > 0)) throw new RangeError('Zoom factor must be finite and positive');
      const { width, height } = dimensions(); if (!visible({ width, height })) return snapshot(viewport);
      if (!viewport) viewport = fit(width, height);
      const fittedView = fit(width, height);
      const targetScale = Math.min(fittedView.metersPerCssPixel * 4, Math.max(fittedView.metersPerCssPixel / 16, viewport.metersPerCssPixel / factor));
      const boundedFactor = viewport.metersPerCssPixel / targetScale;
      const view = projectionStrategy.zoom(bbox, width, height, snapshot(viewport), boundedFactor, anchor ?? { x: width / 2, y: height / 2 });
      return navigate(view);
    },
    pan(dx, dy) {
      if (destroyed) return snapshot(viewport);
      if (!Number.isFinite(dx) || !Number.isFinite(dy)) throw new TypeError('Pan displacement must be finite');
      const { width, height } = dimensions(); if (!visible({ width, height })) return snapshot(viewport);
      if (!viewport) viewport = fit(width, height);
      return navigate(projectionStrategy.pan(bbox, width, height, snapshot(viewport), dx, dy));
    },
    getLayers: () => snapshot(layers),
    setLayers(partial) { if (!destroyed) { updateLayers(partial); render(); } return snapshot(layers); },
    getInteraction: () => snapshot(interaction),
    setInteraction(partial) { if (!destroyed) { interaction = { ...interaction, ...snapshot(partial) }; render(); } return snapshot(interaction); },
    destroy() {
      if (destroyed) return; destroyed = true;
      observer?.disconnect(); removeDprListener();
      if (pendingFrame != null) globalThis.cancelAnimationFrame?.(pendingFrame);
      pendingFrame = null; index = { markers: [], zones: [] }; projection = null;
    },
  };
}
