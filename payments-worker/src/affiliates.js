import { PublicError } from './domain.js';

export const AFFILIATE_TERMS = 'referrals-v2';
export const AFFILIATE_COMMISSION_CENTS = 2000;
export const MAX_AFFILIATE_PHOTO_LENGTH = 48000;
export function affiliatePhoto(value) {
  if (value === undefined || value === '') return '';
  if (typeof value !== 'string' || value.length > MAX_AFFILIATE_PHOTO_LENGTH || !/^data:image\/jpeg;base64,[A-Za-z0-9+/]+={0,2}$/.test(value))
    throw new PublicError('La foto debe ser una imagen JPEG comprimida. Vuelve a seleccionarla.');
  let bytes;
  try { bytes = Uint8Array.from(atob(value.slice(23)), c => c.charCodeAt(0)); }
  catch { throw new PublicError('La foto no es válida. Vuelve a seleccionarla.'); }
  if (bytes[0] === 255 && bytes[1] === 216 && bytes.at(-2) === 255 && bytes.at(-1) === 217) {
    for (let i = 2; i + 3 < bytes.length;) {
      if (bytes[i++] !== 255) break;
      while (bytes[i] === 255) i++;
      const marker = bytes[i++];
      if (marker === 217 || marker === 218) break;
      if (marker === 1 || (marker >= 208 && marker <= 215)) continue;
      const length = bytes[i] * 256 + bytes[i + 1];
      if (length < 2 || i + length > bytes.length) break;
      if ([192,193,194,195,197,198,199,201,202,203,205,206,207].includes(marker) && length >= 8) {
        const height = bytes[i + 3] * 256 + bytes[i + 4], width = bytes[i + 5] * 256 + bytes[i + 6];
        if (width > 0 && height > 0 && width <= 1024 && height <= 1024) return value;
        break;
      }
      i += length;
    }
  }
  throw new PublicError('La foto no es válida o es demasiado grande. Vuelve a seleccionarla.');
}
const nameKey = value => value.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLocaleLowerCase('es').trim().replace(/\s+/g, ' ');
export function affiliateCode(value, optional = false) {
  if (optional && (value === undefined || value === '')) return '';
  if (typeof value !== 'string' || !/^[A-Z0-9]{1,5}$/.test(value))
    throw new PublicError('Usa un código de 1 a 5 letras mayúsculas o números.');
  return value;
}
export function affiliateProfile(data) {
  const code = affiliateCode(data?.code);
  const name = typeof data.name === 'string' ? data.name.trim().replace(/\s+/g, ' ') : '';
  const email = typeof data.email === 'string' ? data.email.trim().toLowerCase() : '';
  let phone = typeof data.phone === 'string' ? data.phone.replace(/[^0-9]/g, '') : '';
  if (phone.length === 10) phone = '52' + phone;
  if (name.length < 3 || name.length > 120 || email.length > 200 || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)
      || !/^[0-9]{10,15}$/.test(phone) || data.consent !== true || data.termsVersion !== AFFILIATE_TERMS)
    throw new PublicError('Revisa nombre, teléfono y correo, y acepta las condiciones del programa.');
  const photoDataUrl = affiliatePhoto(data.photoDataUrl);
  return { code, name, nameKey: nameKey(name), email, phone: '+' + phone, consent: true, termsVersion: AFFILIATE_TERMS, ...(photoDataUrl ? {photoDataUrl} : {}) };
}
export function publicAffiliate(profile, includePhoto = false) {
  const result = { code: profile.code, name: profile.name };
  if (includePhoto && profile.photoDataUrl) {
    try { result.photoDataUrl = affiliatePhoto(profile.photoDataUrl); } catch { /* A damaged old photo must not hide the code. */ }
  }
  return result;
}
export async function updateAffiliatePhoto(db, owner, data) {
  const profile = await db.get('affiliates/' + owner);
  if (!profile || !profile.active) throw new PublicError('No hay un perfil activo en esta sesión. Consulta tu código para preparar una imagen con foto, o usa el navegador donde te registraste para guardarla.', 403);
  if (!Object.hasOwn(data || {}, 'photoDataUrl')) throw new PublicError('Selecciona una foto o indica que quieres quitarla.');
  const photoDataUrl = affiliatePhoto(data.photoDataUrl);
  if ((profile.photoDataUrl || '') !== photoDataUrl) await db.set('affiliates/' + owner, {photoDataUrl, updatedAt: new Date()});
  return publicAffiliate({...profile, photoDataUrl}, true);
}
export async function recoverAffiliate(db, data) {
  const kind = data?.kind;
  const value = typeof data?.value === 'string' ? data.value.trim().replace(/\s+/g, ' ') : '';
  const equal = (fieldPath, text) => ({ fieldFilter: { field: { fieldPath }, op: 'EQUAL', value: { stringValue: text } } });
  let rows;
  if (kind === 'code') {
    const code = affiliateCode(value.toUpperCase());
    const registry = await db.get('affiliate_codes/' + code);
    const row = registry?.ownerId ? await db.get('affiliates/' + registry.ownerId) : null;
    rows = row?.code === code ? [row] : [];
  } else {
    let filter;
    if (kind === 'email' && value.length <= 200 && /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value)) filter = equal('email', value.toLowerCase());
    else if (kind === 'phone') {
      let digits = value.replace(/\D/g, '');
      if (digits.length === 10) digits = '52' + digits;
      if (!/^\d{10,15}$/.test(digits)) throw new PublicError('Escribe el teléfono que registraste, con código de país si no es de México.');
      filter = equal('phone', '+' + digits);
    } else if (kind === 'name' && value.length >= 3 && value.length <= 120) {
      // Legacy registrations do not have nameKey. Exact stored names still work.
      filter = { compositeFilter: { op: 'OR', filters: [equal('nameKey', nameKey(value)), equal('name', value)] } };
    } else throw new PublicError('Selecciona cómo consultar y escribe el dato completo que registraste.');
    // Indexed exact matches only; never scan the affiliate collection.
    rows = await db.query('affiliates', filter, null, 6);
  }
  const active = rows.filter(row => row.active === true);
  if (!active.length) throw new PublicError('No encontramos un código activo con ese dato. Prueba con tu correo o teléfono registrado. Si usas tu nombre, escríbelo completo como lo registraste.', 404);
  if (active.length !== 1) throw new PublicError('Hay más de un registro con ese dato. Prueba con otro dato o contacta a la librería para identificar tu código.', 409);
  // This is public-code retrieval, not account recovery or an ownership transfer.
  return publicAffiliate(active[0], true);
}
export async function registerAffiliate(db, owner, data) {
  const profile = affiliateProfile(data);
  const existing = await db.get('affiliates/' + owner);
  if (existing) return publicAffiliate(existing, true);
  const registered = { ...profile, ownerId: owner, active: true, createdAt: new Date() };
  try { await db.createAffiliate(owner, registered); }
  catch (e) {
    if (e.status !== 409) throw e;
    // Both documents were committed together, or neither was. Retrying is safe.
    const recovered = await db.get('affiliates/' + owner);
    if (recovered) return publicAffiliate(recovered, true);
    throw new PublicError('Este código ya está en uso. Elige otro.', 409);
  }
  return publicAffiliate(registered, true);
}
export async function resolveAffiliate(db, value, owner, customer) {
  const code = affiliateCode(value, true);
  if (!code) return null;
  const registry = await db.get('affiliate_codes/' + code);
  const profile = registry?.ownerId ? await db.get('affiliates/' + registry.ownerId) : null;
  if (!profile || profile.code !== code || !profile.active) throw new PublicError('El código no existe o no está activo. Revisa el código o continúa sin él.');
  const phone = customer?.phone?.replace(/[^0-9]/g, '');
  if (profile.ownerId === owner || (customer?.email && profile.email === customer.email.trim().toLowerCase())
      || (phone && profile.phone.replace(/[^0-9]/g, '') === phone))
    throw new PublicError('El código de afiliado no se puede usar en una compra propia.');
  // Contact details stay private. Store only this server-validated snapshot.
  return publicAffiliate(profile);
}
