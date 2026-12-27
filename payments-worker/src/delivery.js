// Arrival contract shared with store/src/services/delivery.ts.
// Estimates count Monday to Friday; holidays, customs and carrier delays may vary.
export function mexicoDate(clock = new Date()) {
    const parts = new Intl.DateTimeFormat('en-CA', { timeZone: 'America/Mexico_City', year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(clock);
    const part = (key) => parts.find(p => p.type === key).value;
    return `${part('year')}-${part('month')}-${part('day')}`;
}
export function withDeliveryBase(book, clock = new Date()) {
    return { ...book, deliveryBaseDate: book.deliveryBaseDate || mexicoDate(clock) };
}
// Add the handling time once, at quote time. Keep supplier values unchanged.
const earliestExtra = 2, latestExtra = 3;
export function deliveryEstimate(value, baseDay = mexicoDate()) {
    const raw = value?.trim();
    if (!raw || /^(no disponible|por confirmar)$/i.test(raw))
        return 'Por confirmar con la librería';
    if (/\bde \d{4}\b/i.test(raw))
        return raw;
    const normalized = raw.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
    const months = { ene: 1, enero: 1, feb: 2, febrero: 2, mar: 3, marzo: 3, abr: 4, abril: 4, may: 5, mayo: 5, jun: 6, junio: 6, jul: 7, julio: 7, ago: 8, agosto: 8, sep: 9, sept: 9, septiembre: 9, oct: 10, octubre: 10, nov: 11, noviembre: 11, dic: 12, diciembre: 12 };
    const monthNames = 'enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|sept|octubre|noviembre|diciembre|ene|feb|mar|abr|may|jun|jul|ago|sep|oct|nov|dic';
    const absolute = normalized.match(new RegExp(`(?:entre|del?)\\s+(?:el\\s+)?(\\d{1,2})\\s*(?:de\\s+(${monthNames})\\s*)?(?:y|al|a|hasta|[-–])\\s*(?:el\\s+)?(\\d{1,2})\\s*(?:/|de\\s+)?\\s*(${monthNames})\\b`));
    if (absolute) {
        const today = new Date(`${baseDay}T12:00:00Z`), endMonth = months[absolute[4]], firstMonth = absolute[2] ? months[absolute[2]] : endMonth;
        for (const year of [today.getUTCFullYear(), today.getUTCFullYear() + 1]) {
            const end = new Date(Date.UTC(year, endMonth - 1, Number(absolute[3]), 12));
            if (end.getUTCMonth() !== endMonth - 1 || end < today || end.getTime() - today.getTime() > 180 * 86400000)
                continue;
            const startYear = year - (firstMonth > endMonth ? 1 : 0), start = new Date(Date.UTC(startYear, firstMonth - 1, Number(absolute[1]), 12));
            if (start.getUTCMonth() !== firstMonth - 1 || start > end)
                break;
            const low = Math.max(0, Math.round((start.getTime() - today.getTime()) / 86400000)), high = Math.round((end.getTime() - today.getTime()) / 86400000);
            return deliveryEstimate(`${low} a ${high} días`, baseDay);
        }
        return 'Fecha de llegada por confirmar con la librería';
    }
    const single = normalized.match(new RegExp(`(?:llega(?:\\s+gratis)?(?:\\s+el)?|para el|el)\\s+(\\d{1,2})\\s*(?:/|de\\s+)?\\s*(${monthNames})\\b`));
    if (single) {
        const today = new Date(`${baseDay}T12:00:00Z`), month = months[single[2]];
        for (const year of [today.getUTCFullYear(), today.getUTCFullYear() + 1]) {
            const date = new Date(Date.UTC(year, month - 1, Number(single[1]), 12));
            if (date.getUTCMonth() !== month - 1 || date < today || date.getTime() - today.getTime() > 180 * 86400000)
                continue;
            const days = Math.round((date.getTime() - today.getTime()) / 86400000);
            return deliveryEstimate(`${days} días`, baseDay);
        }
        return 'Fecha de llegada por confirmar con la librería';
    }
    const match = normalized.match(/(\d{1,3})(?:\s*(?:to|a|al|y|hasta|[-–])\s*(\d{1,3}))?\s*(business\s+days?|working\s+days?|dias?\s+hab(?:iles|\.)?|dias?|weeks?|semanas?|months?|mes(?:es)?)/);
    if (!match)
        return raw;
    const low = Number(match[1]), high = Number(match[2] || match[1]), unit = match[3];
    if (low > high || high > 730)
        return 'Plazo de llegada por confirmar con la librería';
    const base = new Date(`${baseDay}T12:00:00Z`);
    if (!Number.isFinite(base.getTime()) || base.toISOString().slice(0, 10) !== baseDay)
        return 'Fecha base por confirmar con la librería';
    function add(amount, extra) {
        const date = new Date(base);
        if (/business|working|hab/.test(unit)) {
            for (let n = 0; n < amount + extra;) {
                date.setUTCDate(date.getUTCDate() + 1);
                if (![0, 6].includes(date.getUTCDay()))
                    n++;
            }
        }
        else if (/month|mes/.test(unit)) {
            const day = date.getUTCDate();
            date.setUTCDate(1);
            date.setUTCMonth(date.getUTCMonth() + amount);
            const last = new Date(Date.UTC(date.getUTCFullYear(), date.getUTCMonth() + 1, 0)).getUTCDate();
            date.setUTCDate(Math.min(day, last));
        }
        else
            date.setUTCDate(date.getUTCDate() + amount * (/week|semana/.test(unit) ? 7 : 1));
        if (!/business|working|hab/.test(unit))
            date.setUTCDate(date.getUTCDate() + extra);
        return new Intl.DateTimeFormat('es-MX', { day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC' }).format(date);
    }
    return `Del ${add(low, earliestExtra)} al ${add(high, latestExtra)}`;
}
