// Decorative geometry supplied by an outline. It never participates in placement or picking.
const invalid = field => { throw new TypeError(`outline: invalid scenery ${field}`); };
const coordinate = (point, field) => {
  if (!Array.isArray(point) || point.length !== 2 || !point.every(Number.isFinite)) invalid(field);
  return [...point];
};

export function normalizeScenery(items) {
  if (!Array.isArray(items)) invalid('array');
  return items.map((item, i) => {
    if (!item || !['circle', 'polygon', 'text'].includes(item.kind)) invalid(`[${i}].kind`);
    const result = structuredClone(item);
    for (const key of ['fill', 'stroke']) if (item[key] !== undefined && (typeof item[key] !== 'string' || !item[key].trim())) invalid(`[${i}].${key}`);
    for (const key of ['strokeWidth', 'fontSize']) if (item[key] !== undefined && (!Number.isFinite(item[key]) || item[key] <= 0)) invalid(`[${i}].${key}`);
    if (item.opacity !== undefined && (!Number.isFinite(item.opacity) || item.opacity < 0 || item.opacity > 1)) invalid(`[${i}].opacity`);
    if (item.kind === 'circle') {
      result.center = coordinate(item.center, `[${i}].center`);
      if (!Number.isFinite(item.radiusMeters) || item.radiusMeters <= 0) invalid(`[${i}].radiusMeters`);
    } else if (item.kind === 'polygon') {
      if (!Array.isArray(item.points) || item.points.length < 3) invalid(`[${i}].points`);
      result.points = item.points.map(point => coordinate(point, `[${i}].points`));
    } else {
      result.position = coordinate(item.position, `[${i}].position`);
      if (typeof item.text !== 'string' || !item.text.trim()) invalid(`[${i}].text`);
    }
    if (item.kind !== 'text' && item.fill === undefined && item.stroke === undefined) invalid(`[${i}].style`);
    return result;
  });
}

export function normalizeSceneryThemeOverrides(themes) {
  const entries = (value, field) => {
    if (!value || typeof value !== 'object' || Array.isArray(value)) invalid(field);
    return Object.entries(value);
  };
  return Object.fromEntries(entries(themes, 'theme overrides').map(([id, strokes]) => {
    if (!id.trim()) invalid('theme id');
    return [id, Object.fromEntries(entries(strokes, `theme '${id}'`).map(([stroke, style]) => {
      if (!stroke.trim()) invalid(`theme '${id}' stroke`);
      for (const [key, value] of entries(style, `theme '${id}' style`)) {
        if (key === 'stroke') {
          if (typeof value !== 'string' || !value.trim()) invalid(`theme '${id}' stroke`);
        } else if (key === 'strokeWidthMultiplier' || key === 'opacityMultiplier') {
          if (!Number.isFinite(value) || value < 0 || (key === 'strokeWidthMultiplier' && value === 0))
            invalid(`theme '${id}' ${key}`);
        } else invalid(`theme '${id}' style field '${key}'`);
      }
      return [stroke, { ...style }];
    }))];
  }));
}

export function paintScenery(ctx, items, projection, theme, overrides) {
  for (const item of items) {
    const style = overrides && Object.hasOwn(overrides, item.stroke) ? overrides[item.stroke] : undefined;
    ctx.save(); ctx.globalAlpha = Math.min(1, (item.opacity ?? 1) * (style?.opacityMultiplier ?? 1));
    if (item.kind === 'text') {
      const point = projection.project(item.position);
      ctx.fillStyle = item.fill ?? theme.foreground;
      ctx.font = `${item.fontSize ?? 12}px system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`;
      ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
      ctx.fillText(item.text, point.x, point.y);
    } else {
      const points = item.kind === 'circle' ? projection.projectCircle(item.center, item.radiusMeters).points
        : item.points.map(point => projection.project(point));
      ctx.beginPath();
      points.forEach((point, i) => { if (i === 0) ctx.moveTo(point.x, point.y); else ctx.lineTo(point.x, point.y); });
      ctx.closePath();
      if (item.fill !== undefined) { ctx.fillStyle = item.fill; ctx.fill(); }
      if (item.stroke !== undefined) {
        ctx.strokeStyle = style?.stroke ?? item.stroke;
        ctx.lineWidth = (item.strokeWidth ?? 1) * (style?.strokeWidthMultiplier ?? 1);
        ctx.stroke();
      }
    }
    ctx.restore();
  }
}
