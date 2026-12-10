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
export function deliveryEstimate(value, baseDay = mexicoDate()) {
    const raw = value?.trim();
    if (!raw || /^(no disponible|por confirmar)$/i.test(raw))
        return 'Por confirmar con la librería';
    const normalized = raw.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
    const match = normalized.match(/(\d{1,3})(?:\s*(?:to|a|al|y|hasta|[-–])\s*(\d{1,3}))?\s*(business\s+days?|working\s+days?|dias?\s+hab(?:iles|\.)?|dias?|weeks?|semanas?|months?|mes(?:es)?)/);
    if (!match)
        return raw;
    const low = Number(match[1]), high = Number(match[2] || match[1]), unit = match[3];
    if (low > high || high > 730)
        return 'Plazo de llegada por confirmar con la librería';
    const base = new Date(`${baseDay}T12:00:00Z`);
    if (!Number.isFinite(base.getTime()) || base.toISOString().slice(0, 10) !== baseDay)
        return 'Fecha base por confirmar con la librería';
    function add(amount) {
        const date = new Date(base);
        if (/business|working|hab/.test(unit)) {
            for (let n = 0; n < amount;) {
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
        return new Intl.DateTimeFormat('es-MX', { day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC' }).format(date);
    }
    return low === high ? `El ${add(low)}` : `Del ${add(low)} al ${add(high)}`;
}
