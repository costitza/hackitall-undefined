/** Client coordinates become CSS canvas coordinates; the backing store is irrelevant. */
export function eventToCanvasPoint(canvas, event) {
  const rect = canvas.getBoundingClientRect();
  return {
    x: rect.width > 0 ? (event.clientX - rect.left) * canvas.clientWidth / rect.width : 0,
    y: rect.height > 0 ? (event.clientY - rect.top) * canvas.clientHeight / rect.height : 0,
  };
}

export function attachMapInteractions(canvas, renderer, { onStoreActivate, onHoverChange, onSelectionChange } = {}) {
  let active = null, destroyed = false, ignoredHover = null;
  const sameHit = (a, b) => a?.kind === b?.kind && a?.name === b?.name;
  const listeners = new Map();
  const oldTabindex = canvas.getAttribute?.('tabindex') ?? null;
  const oldLabel = canvas.getAttribute?.('aria-label') ?? null;
  const oldTouchAction = canvas.style?.touchAction ?? '';
  if (oldTabindex === null) canvas.setAttribute?.('tabindex', '0');
  if (oldLabel === null) canvas.setAttribute?.('aria-label', 'Store map. Drag or use arrow keys to pan, plus and minus to zoom, Home to reset.');
  if (canvas.style) canvas.style.touchAction = 'none';

  const listen = (type, handler, options) => {
    canvas.addEventListener(type, handler, options);
    listeners.set(type, () => canvas.removeEventListener(type, handler, options));
  };
  const hover = hit => {
    if (ignoredHover && !sameHit(ignoredHover, hit)) ignoredHover = null;
    const next = hit && !sameHit(ignoredHover, hit) ? { kind: hit.kind, name: hit.name } : null;
    const previous = renderer.getInteraction().hover;
    if (previous?.kind === next?.kind && previous?.name === next?.name) return;
    renderer.setInteraction({ hover: next });
    onHoverChange?.(next ? hit : null);
  };
  const select = hit => {
    const current = renderer.getInteraction();
    const selected = current.selectedStoreName ? { kind: 'store', name: current.selectedStoreName }
      : current.selectedZoneName ? { kind: 'zone', name: current.selectedZoneName } : null;
    const next = hit && !sameHit(selected, hit) ? { kind: hit.kind, name: hit.name } : null;
    // A second click must visibly clear focus even while the pointer stays here.
    ignoredHover = next ? null : hit ?? current.hover;
    renderer.setInteraction({
      selectedStoreName: next?.kind === 'store' ? next.name : null,
      selectedZoneName: next?.kind === 'zone' ? next.name : null,
    });
    hover(hit ?? ignoredHover);
    onSelectionChange?.(next);
    if (next?.kind === 'store') onStoreActivate?.(hit.store);
  };
  const release = () => {
    if (!active) return;
    // Capture may already have been released by the browser on cancellation.
    try { canvas.releasePointerCapture?.(active.id); } catch { /* no active browser capture */ }
    active = null;
  };
  listen('pointerdown', event => {
    if (active || event.button !== 0 || event.isPrimary === false) return;
    const point = eventToCanvasPoint(canvas, event);
    active = { id: event.pointerId, start: point, last: point, dragging: false };
    canvas.focus?.({ preventScroll: true });
    canvas.setPointerCapture?.(event.pointerId);
    event.preventDefault();
  });
  listen('pointermove', event => {
    const point = eventToCanvasPoint(canvas, event);
    if (active) {
      if (active.id !== event.pointerId) return;
      if (Math.hypot(point.x - active.start.x, point.y - active.start.y) >= 4) active.dragging = true;
      if (active.dragging) {
        const dx = point.x - active.last.x, dy = point.y - active.last.y;
        if (dx || dy) renderer.pan(dx, dy);
        active.last = point;
        hover(null);
        event.preventDefault();
      }
      return;
    }
    hover(renderer.hitTest(point.x, point.y));
  });
  listen('pointerup', event => {
    if (!active || active.id !== event.pointerId) return;
    const point = eventToCanvasPoint(canvas, event);
    const shortClick = !active.dragging && Math.hypot(point.x - active.start.x, point.y - active.start.y) < 4;
    release();
    if (shortClick && event.button === 0) {
      const store = renderer.pick(point.x, point.y);
      select(store ? { kind: 'store', name: store.name, store } : renderer.hitTest(point.x, point.y));
    }
  });
  listen('pointercancel', event => {
    if (active && active.id !== event.pointerId) return;
    release(); hover(null);
  });
  listen('lostpointercapture', event => {
    if (active?.id === event.pointerId) { active = null; hover(null); }
  });
  listen('pointerleave', () => {
    hover(null);
    if (active && !active.dragging) release();
  });
  listen('wheel', event => {
    const delta = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? canvas.clientHeight : 1);
    if (!Number.isFinite(delta)) return;
    const factor = Math.exp(-Math.max(-Math.log(4), Math.min(Math.log(4), delta / 300)));
    renderer.zoom(factor, eventToCanvasPoint(canvas, event));
    event.preventDefault();
  }, { passive: false });
  listen('keydown', event => {
    const focusRoot = canvas.getRootNode?.() ?? canvas.ownerDocument;
    if (focusRoot && focusRoot.activeElement !== canvas) return;
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.key === 'Escape') {
      const current = renderer.getInteraction();
      if (current.selectedStoreName || current.selectedZoneName || current.hover) {
        select(null); event.preventDefault();
      }
      return;
    }
    const action = {
      ArrowLeft: () => renderer.pan(40, 0), ArrowRight: () => renderer.pan(-40, 0),
      ArrowUp: () => renderer.pan(0, 40), ArrowDown: () => renderer.pan(0, -40),
      '+': () => renderer.zoom(2), '=': () => renderer.zoom(2), '-': () => renderer.zoom(0.5),
      Home: () => renderer.fitToOutline({ notify: true }),
    }[event.key];
    if (!action) return;
    action(); event.preventDefault();
  });

  return { destroy() {
    if (destroyed) return;
    destroyed = true;
    for (const remove of listeners.values()) remove();
    listeners.clear(); release();
    if (oldTabindex === null) canvas.removeAttribute?.('tabindex');
    if (oldLabel === null) canvas.removeAttribute?.('aria-label');
    if (canvas.style) canvas.style.touchAction = oldTouchAction;
  } };
}
