# Librería Valhalla

El scraper consulta el buscador público de Valhalla con `fuente=web` para evitar reimportar sus publicaciones de Amazon o Mercado Libre. Después abre la ficha pública de cada resultado y verifica disponibilidad y precio. No requiere sesión, navegador ni un modelo de lenguaje.

- Individual: `POST /scrapers/valhalla?query=Giordano%20Bruno`.
- Colectivo: se incluye en `POST /all`, `/scrapers/all` y en las búsquedas mundiales pendientes de Firebase.
- CLI: `.venv\Scripts\python.exe scrappers\scrapperValhalla.py --max-results 15 -- "Giordano Bruno"`.
- Prueba sin guardar: añade `--dry-run`. Comparte los checkpoints por consulta/libro con los otros scrapers; reanudar conserva el orden y los ejemplares ya procesados.

Solo se admiten libros físicos disponibles. Se excluyen agotados, reservas, variantes virtuales/descargables y formatos digitales. En libros con variantes se selecciona la encuadernación física disponible más económica y se conserva el enlace con esa variante, su precio e imágenes de la publicación.

No se exige una etiqueta visible de existencias: WooCommerce puede omitirla en libros sin control de cantidad. Se verifican `InStock`, botón de compra habilitado y coincidencia de precio; cualquier señal de agotado o reserva los invalida. Si falta la encuadernación, `shipping-taxable` en un producto simple verifica que requiere envío físico. Las clases `virtual` y `downloadable` siempre se excluyen. Las fichas omitidas dejan una línea `[OMITIDO]` en el registro y un checkpoint con su motivo.

El costo incluye $80 MXN de Correos de México, tarifa nacional publicada en https://libreriavalhalla.com/envios-y-entregas/ (verificada el 12 de diciembre de 2026). Se agrega antes del margen. La tienda no publica una fecha nacional de entrega: se guarda «Fecha de llegada por confirmar». Otra paquetería requiere una nueva cotización. La tarifa está centralizada en `SHIPPING_MXN`.

Los nuevos registros reciben la promoción propia de 7 días, configurable desde «Ofertas automáticas y estadísticas»: precio regular = costo del proveedor + envío conocido + aumento fijo de $300–$340; precio de oferta = precio de venta con el margen ya calculado y su redondeo habitual. Al vencer se cobra el precio regular. Se reutilizan `marketplaceExtraMin`, `marketplaceExtraMax` y `days`. No se anuncia un descuento si el costo falta o el precio regular no supera al de oferta.

Valhalla tiene un acento gris azulado en el panel vendedor y las tarjetas. El nombre del proveedor no se agrega sobre la portada que ve el cliente. Sus imágenes están permitidas únicamente bajo `/wp-content/uploads/` en el proxy público de portadas, para copiar/descargar las tarjetas. También puede seleccionarse como tienda al registrar una venta.
