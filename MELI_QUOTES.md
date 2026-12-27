# Cotizaciones de Mercado Libre

El backend añade `--quote` a las consultas individuales que pertenecen a la cola de clientes. La importación manual conserva su recorrido normal. El tope sigue siendo de 15 fichas. La selección inicial ordena tarjetas por ISBN y coincidencias con los datos de la consulta. A partir de la cuarta se descartan coincidencias débiles. Cada ficha se valida antes de avanzar. Un resultado incompleto puede quedar como candidato para revisión.

La tabla local `meli_hints` conserva el enlace, el identificador de catálogo y la hora de una comprobación exitosa durante una hora de vigencia. Al repetir la consulta en el scraper, se verifica la página del producto antes de aceptar su precio y existencias. La cola mantiene su política de compartir búsquedas idénticas recientes. Los registros de navegación y las pausas se conservan entre ejecuciones.

Con dos cupos y demanda simultánea se deja espacio para Mercado Libre y otra fuente. En Windows con menos de 1 GiB libre se alternan las familias de navegador al liberar el cupo. No se interrumpe un navegador que ya está trabajando. El planificador usa las pausas de Mercado Libre para adelantar otras fuentes.

## Medición

En el panel vendedor, abrir **Rendimiento por librería**. El porcentaje de uso calcula la unión de intervalos de ejecución durante los últimos 60 minutos, incluidas esperas dentro del trabajo. El tiempo medio por tienda considera hasta 20 trabajos completados o fallidos. El resumen optimizado cuenta solo ejecuciones de Mercado Libre con el nuevo modo y separa las que verificaron una ficha. No incluye espera antes de la asignación. Una reanudación se mide desde el inicio del último intento.

Consultar `GET /scrapers/search-queue` y comparar `metrics.sources` (waiting, busyPercent, seconds), `rankedQuotes`, `verifiedQuotes` y `rankedSeconds`. Comparar periodos con tráfico similar. La diferencia de pendientes incluye las nuevas entradas. Los límites por hora y los bloqueos del proveedor pueden superar el objetivo de 3 a 5 minutos.

Ejecutar `python -m unittest test_meli_quotes test_scraper_navigation test_search_queue test_mercadolibre_shipping` para comprobar la lógica sin navegar a la tienda.
