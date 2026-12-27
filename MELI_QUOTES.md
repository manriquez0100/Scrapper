# Cotizaciones de Mercado Libre

El backend añade `--quote` a las consultas individuales que pertenecen a la cola de clientes. La importación manual conserva su recorrido de hasta 15 fichas. Para cotizar se abre el listado público directamente, se agrupan tarjetas por ID y se ordenan por ISBN y coincidencias con los datos de la consulta. Se abren hasta tres fichas y una cuarta únicamente si coincide el ISBN o el título contiene todos los términos. Un resultado incompleto puede quedar como candidato para revisión.

Al reanudar un trabajo se abren directamente las fichas pendientes de su plan original, respetando el orden y las pausas. Un plan anterior puede incluir más de cuatro fichas. La verificación requiere evidencia de edición física, condición, existencias y entrega. La gratuidad del envío exclusiva para una primera compra conserva la provisión de envío del vendedor.

La tabla local `meli_hints` conserva el enlace, el identificador de catálogo y la hora de una comprobación exitosa durante una hora de vigencia. Al repetir la consulta en el scraper, se verifica la página del producto antes de aceptar su precio y existencias. La cola mantiene su política de compartir búsquedas idénticas recientes. Los registros de navegación y las pausas se conservan entre ejecuciones.

Con dos cupos y demanda simultánea se deja espacio para Mercado Libre y otra fuente. En Windows con menos de 1 GiB libre se alternan las familias de navegador al liberar el cupo. No se interrumpe un navegador que ya está trabajando. El planificador usa las pausas de Mercado Libre para adelantar otras fuentes.

## Medición

En el panel vendedor, abrir **Rendimiento por librería**. El porcentaje de uso calcula la unión de intervalos de ejecución durante los últimos 60 minutos, incluidas esperas dentro del trabajo. El tiempo medio por tienda considera hasta 20 trabajos completados o fallidos. El resumen optimizado cuenta solo ejecuciones de Mercado Libre con el nuevo modo y separa las que verificaron una ficha. No incluye espera antes de la asignación. Una reanudación se mide desde el inicio del último intento.

Consultar `GET /scrapers/search-queue` y comparar `metrics.sources` (waiting, busyPercent, seconds), `rankedQuotes`, `verifiedQuotes` y `rankedSeconds`. Comparar periodos con tráfico similar. La diferencia de pendientes incluye las nuevas entradas. Los límites por hora y los bloqueos del proveedor pueden superar el objetivo de 3 a 5 minutos.

Ejecutar `python -m unittest test_meli_quotes test_scraper_navigation test_search_queue test_mercadolibre_shipping` para comprobar la lógica sin navegar a la tienda.
