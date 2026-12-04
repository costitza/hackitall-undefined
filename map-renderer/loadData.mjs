import { normalizeMapData } from './data.mjs';

export async function loadMapData(paths, { fetchImpl = globalThis.fetch } = {}) {
  const names = ['outline', 'zones', 'stores'];
  const values = await Promise.all(names.map(async name => {
    const path = paths?.[name];
    try {
      if (typeof path !== 'string' || !path) throw new Error('asset path is required');
      const response = await fetchImpl(path);
      if (!response.ok) throw new Error(`HTTP ${response.status} ${response.statusText ?? ''}`.trim());
      try { return await response.json(); }
      catch (cause) { throw new Error(`invalid JSON: ${cause.message}`, { cause }); }
    } catch (cause) {
      throw new Error(`${name} asset (${path ?? 'missing path'}): ${cause.message}`, { cause });
    }
  }));
  try { return normalizeMapData(Object.fromEntries(names.map((name, i) => [name, values[i]]))); }
  catch (cause) {
    const name = names.find(name => cause.message.toLowerCase().startsWith(name + ':'));
    const source = name ? `${name} asset (${paths[name]})`
      : names.map(name => `${name} (${paths[name]})`).join(', ');
    throw new Error(`${source}: ${cause.message}`, { cause });
  }
}
