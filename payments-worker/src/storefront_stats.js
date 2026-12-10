import { PublicError } from './domain.js';
const summaries = new Map();
const readsInProgress = new Map();
export async function storefrontStats(db, mode, project, clock = Date.now()) {
  const path = (mode === 'test' ? 'test_sales_ledger_stats' : 'sales_ledger_stats') + '/all';
  const key = project + ':' + path;
  const old = summaries.get(key);
  if (old && old.until > clock) return old.value;
  if (readsInProgress.has(key)) return readsInProgress.get(key);
  const reading = (async () => {
  // The ledger maintains this aggregate atomically. Never read individual sales.
  const summary = await db.get(path);
  const count = summary?.count ?? 0;
  if (!Number.isSafeInteger(count) || count < 0 || !Number.isSafeInteger(750 + count)) throw new PublicError('No se pudo consultar el contador de la librería.', 503);
  const value = { titlesFound: 750 + count };
  if (summaries.size >= 16 && !summaries.has(key)) summaries.delete(summaries.keys().next().value);
  summaries.set(key, { value, until: clock + 60000 });
  return value;
  })().finally(() => readsInProgress.delete(key));
  readsInProgress.set(key, reading);
  return reading;
}
