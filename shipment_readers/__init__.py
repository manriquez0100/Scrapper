"""Readers of purchase progress, independent from catalog/product scrapers."""
from .mercadolibre import MercadoLibreShipments

# Add future stores here. Each adapter owns URL validation and DOM parsing;
# persistence, monitoring and sale synchronization are shared.
READERS = {'mercadolibre': MercadoLibreShipments()}


def get_reader(store):
    if not isinstance(store, str) or store not in READERS:
        raise ValueError('Esta tienda todavía no tiene lector de envíos.')
    return READERS[store]
