# Buscador único y cola persistente

Trabajo en `feature/busqueda-profunda-cola` en los tres repositorios. La actualización se prepara y prueba en esta rama antes de publicarse en Cloudflare y Render.

## Recorrido

El único botón es «Buscar mi libro». Se consulta primero el catálogo de Firebase, conservando `?buscar=`. Una coincidencia no crea solicitudes. Un error tampoco: se muestra el fallo. Solo una respuesta válida sin coincidencias registra la consulta mundial automáticamente. Los reintentos del mismo título/sesión conservan el intento y su lugar en la cola. La selección inicial muestra hasta ocho libros; después aparecen Ofertas, Historia, Afiliados, seguimiento de pedidos, testimonios y contacto. Las ofertas navideñas y las promociones propias conservan sus reglas, precios y vencimientos.

`POST /search/requests` requiere la identidad anónima existente. Una transacción crea solicitud, reserva por propietario/título normalizado y cuota (cinco solicitudes por ventana de 24 horas). UUID y precondiciones hacen idempotentes los reintentos concurrentes. Las solicitudes no se sobrescriben cuando el cliente busca otro libro.

Cada búsqueda devuelve un enlace `/mi-busqueda/#id=…&token=…`. El fragmento no se transmite como URL al servidor ni al referente. Su token de 256 bits se contrasta con el hash almacenado. La consulta funciona desde otro dispositivo sin iniciar sesión; no permite listar solicitudes ni consultar otro token. La vista usa `noindex,nofollow`. No se registran tokens ni teléfonos en la analítica.

`POST /search/status`, `/search/results` y `/search/contact` requieren ese acceso privado. El teléfono es opcional, con consentimiento específico `search-result-only-v1`, fecha y solicitud. No se usa para promociones. Los resultados se cargan automáticamente mientras cambia el estado; no hay botón para «ver resultados actualizados».

## Lector local y revisión

`search_queue.py` comparte `CatalogJobs` con los scrapers actuales. Ordena por creación y avanza la solicitud más antigua que tenga alguna fuente disponible. Una tienda ocupada no se marca como fallida ni se cancela: la solicitud permanece pendiente y se revisa de nuevo cada cinco segundos. Cada fuente concluida conserva su ID y checkpoint; después se vuelve a evaluar FIFO. Los leases de dos minutos evitan que dos lectores reclamen el mismo trabajo. Tras una interrupción se recuperan los IDs guardados y los jobs vinculados al requestId.

Una fuente fallida, una consulta local fallida o un ejemplar con datos insuficientes produce `revision`, nunca un falso «no encontrado». Para confirmar automáticamente se exige formato físico, existencia, precio positivo, condición, comprobación reciente y envío explícito a México. Los registros antiguos sin esta evidencia quedan para revisión. El vendedor puede aprobar candidatos después de comprobar edición, condición, precio y envío, o confirmar sin coincidencias de forma expresa. Un resultado negativo automático exige que todas las fuentes terminen correctamente y que el catálogo local se pueda consultar.

Los avisos se crean en `search_queue_notices/{requestId}_results`, una sola vez y en la misma transacción del resultado. Registrar WhatsApp después del término también crea como máximo ese mismo aviso. Un listener mantiene el recordatorio visible aunque el teléfono se agregue después. La confirmación «Ya envié el aviso» es idempotente. **El envío continúa siendo manual por WhatsApp, como en el flujo existente; no se integró ni se simuló un envío automático mediante la API de WhatsApp.**

El panel vendedor integra «Buscador único · Cola y revisión», candidatos, fuentes fallidas, enlace privado y aviso final. Sus rutas están en `/scrapers/search-queue`. El indicador lateral suma avisos de ambas colas.

## Contadores

`storefront_metrics/public.historicalTitlesFound` + `sales_ledger_stats/all.count` forman el primer contador. El valor histórico se configura en Firebase, sin fallback fijo en la portada. El JSON de ejemplo contiene el mínimo histórico autorizado de 750; no se aplica a producción automáticamente.

El segundo usa `catalog_public_index/manifest.total × 103`, conservando la multiplicación solicitada. Es una proyección del catálogo, no un conteo individual de visitas o páginas rastreadas. Ambos se leen por la API, con caché de un minuto; la portada vuelve a consultar cada 65 segundos cuando está visible. Un dato ausente o inválido se oculta por separado. La ruleta ascendente solo anima el valor ya leído, con accesibilidad y movimiento reducido; no consulta Firebase durante la animación.

## Pruebas y activación posterior

`SEARCH_QUEUE_MODE=test` es el valor predeterminado de esta rama. Usa `test_search_queue`, claves, cuotas, avisos, `test_books`, `test_search_catalog_index` y un SQLite independiente. Las tareas nuevas conservan ese entorno al reanudarse. No modifican el catálogo ni los contadores de producción. El lector antiguo se conserva para solicitudes existentes.

En desarrollo, `/search-api` se redirige a la API local en `localhost:8787`. En producción se usa el Worker configurado en `payments-config.json`. Para un Worker local real, prepara las variables privadas de sandbox en `.dev.vars.sandbox` (archivo ignorado por Git) y ejecuta `wrangler dev --env sandbox --local --port 8787`. Nunca copies secretos al frontend.

`configure_search_queue.py --mode test` muestra el plan sin cambios. `--apply` prepara únicamente el agregado de ese modo. La cola usa el índice automático de `status`; el lector ordena las solicitudes activas por fecha, sin índices compuestos ni permisos administrativos adicionales. En sandbox, el segundo contador aparece cuando existe `test_search_catalog_index/manifest`; no se inventa un total si falta. Reinicia el backend de esta rama cuando terminen las tareas actuales para activar el lector nuevo. No ejecutes otro backend simultáneo contra los mismos jobs.

La vista `localhost:5176` usada para revisión visual se inició con `VITE_CATALOG_SOURCE=mock` y `payments-worker/test/search_queue_preview.mjs`: **datos en memoria exclusivamente para QA**, sin mensajes ni pagos. No es el servicio persistente de clientes. El puerto 5177 se usó con un proyecto inválido para verificar el manejo de errores. Antes de usar la cola real local, libera 8787 y arranca Wrangler con sandbox.

Verificaciones: tests de Python de cola/checkpoints, tests Node del Worker, `test_world_search.mjs`, suites actuales de pagos/carrito/ofertas y compilaciones de ambos fronts. Además se probaron transacciones reales en Firebase bajo un prefijo temporal `qa_busqueda_<UUID>_`: actualización de ambos contadores, creación concurrente, estado privado, todos los scrapers ocupados, reinicio simulado y un solo aviso. Se borraron únicamente los documentos temporales conocidos; no se escanearon ni modificaron colecciones publicadas. Los jobs de esa prueba fueron dobles de prueba: no se abrieron navegadores ni se hicieron compras.

Para publicar después: revisar configuración histórica, desplegar el Worker de esta rama, configurar `SEARCH_QUEUE_MODE=live` en el lector local y finalmente publicar el frontend. Mantener la aprobación manual de avisos y pagos. Ejecutar estos pasos al autorizar la publicación.

## Recuperación al agotar la cuota de Firestore

- La tienda reserva un intento en el almacenamiento local del navegador antes del registro. Solo lo hacen consultas explícitas del lector. El catálogo de respaldo no se toma como prueba de que falte el libro. La tienda vuelve a comprobar el catálogo en vivo y, si procede, reenvía la búsqueda mundial con el mismo identificador. Los reintentos automáticos se espacian desde un minuto hasta media hora. El límite personal de solicitudes se respeta.
- Si todavía no hay enlace privado, el registro pendiente depende de ese navegador y dispositivo. Debe abrirse otra vez la tienda para sincronizarlo si se cerró. Borrar los datos del sitio pierde los intentos no confirmados. Quitar un reintento no cancela una solicitud ya recibida.
- Las solicitudes recibidas por la PC se reflejan en `logs/scraper_jobs/quote_recovery.sqlite3`. Se conserva el orden de las solicitudes activas, su avance y los identificadores de candidatos y resultados. Al iniciar por primera vez se importa el archivo JSON anterior si existe. Se mantiene separado el entorno de pruebas con el prefijo `test_`. El archivo omite tokens, WhatsApp y enlaces privados. No publicar este directorio. Los puntos de control conservan los trabajos y libros ya guardados.
- El backend pausa la asignación de cotizaciones al detectar agotamiento de cuota. Tras 5, 10, 20, 40 y hasta 60 minutos verifica lectura y escritura en el documento interno search_queue_health/recovery. En pruebas usa el prefijo test_. La comprobación se realiza solo después de detectar un corte. Si el servicio vuelve, recarga la cola remota, valida cancelaciones y titularidad del trabajo y reanuda desde los puntos de control. Nunca crea solicitudes desde una copia antigua.
- Pruebas sin provocar un corte real con python -m unittest test_quota_recovery test_search_queue en el backend y npm run test:tracking en store.
