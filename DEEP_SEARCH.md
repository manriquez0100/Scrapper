# Búsquedas a profundidad

La tienda publicada se comunica solo con Firebase. No expone Python ni los puertos de Windows.

## Arranque

Ejecuta `iniciar_backend.bat` desde la raíz. El lifespan de FastAPI inicia `DeepSearchWorker`, que escucha hasta 100 solicitudes activas de Firestore y procesa una solicitud local por turno. Deben mantenerse la computadora encendida, la sesión de Windows disponible para los navegadores e internet. No se usa LM Studio ni ChatGPT para este flujo.

Cada solicitud recorre las siete tiendas en serie, hasta 15 publicaciones por tienda. Un trabajo manual ocupa solo su tienda: las demás se consultan primero. Si una tienda sigue ocupada después de dos minutos de espera al final del recorrido, se registra como resultado parcial sin cancelar el trabajo manual. Una fuente con error no bloquea las restantes. El porcentaje representa tiendas revisadas, no tiempo restante. Si falla todo, se muestra error; con fallos parciales se muestran sus limitaciones.

CatalogJobs detiene únicamente el proceso de una tarea que lleve veinte minutos sin actualizar su checkpoint, para que un navegador atascado no retenga la cola indefinidamente. Conserva el avance para reanudarlo desde el panel.

## Datos y recuperación

- `solicitudes_busqueda/{uid}`: última solicitud del visitante anónimo; título, UUID de ejecución, estado, fechas, fuentes revisadas, jobs locales, referencias de libros y WhatsApp opcional con consentimiento. Se mantiene una solicitud activa por navegador; como límite básico se permiten cinco solicitudes por ventana de 24 horas, separadas por al menos un minuto. Esto no sustituye protección avanzada contra abuso: alguien que borre sus datos puede obtener otra identidad.
- La tienda comprueba los intentos antes de enviar la solicitud. Al agotarlos, muestra cuándo se renueva la ventana; una lectura de avance correcta no borra ese aviso. Si otra pestaña registra una solicitud simultáneamente, vuelve a consultar el documento para explicar el rechazo.
- Estados: `pendiente`, `iniciando`, `en_proceso`, `cancelado`, `terminado`, `error`.
- `busquedas_profundas/{hash}`: resultados compartidos durante seis horas para títulos normalizados iguales. Solo se reutilizan búsquedas completadas sin fallos de fuentes. La expiración se verifica en código; no necesita TTL de pago.
- `solicitudes_historial/{requestId}`: copia privada de cada búsqueda finalizada, cancelada o con error. Conserva teléfonos autorizados y avisos pendientes aunque el visitante solicite otro título. El panel carga las últimas 50 al iniciar y agrega las nuevas en memoria.
- Los checkpoints de CatalogJobs y de cada scraper conservan el avance por publicación. Se recuperan los jobs existentes y se omiten las fuentes terminadas. Una reserva temporal de dos minutos evita que otra instancia tome una solicitud todavía activa; tras un apagado abrupto puede tardar ese tiempo en recuperarse.
- Cancelar registra primero la intención en Firebase. El backend detiene únicamente el job perteneciente a esa solicitud; si está apagado, la cancelación se procesa al volver. Pausar todos desde el panel también cancela una solicitud cuyo scraper estaba ejecutándose. No borra fichas encontradas.

El navegador guarda la identidad anónima y un marcador local. No necesita permanecer abierto. Al borrar los datos del navegador se pierde el acceso a su solicitud; el operador aún puede verla. Si el almacenamiento está bloqueado se muestra una advertencia.

## Seguridad y configuración

`configure_deep_search.py --apply` habilita Firebase Auth anónimo, publica `../store/firestore.rules` y genera `../store/public/firebase-config.json` (clave web pública; nunca una cuenta de servicio). Guarda la versión anterior de reglas en `logs/deep_search_rules_backup.json`. Las reglas dejan el catálogo y el índice públicos en lectura; solo cada dueño puede consultar su solicitud o pedir cancelación. Los demás datos quedan para el Admin SDK del backend. No publique archivos de credenciales ni el contenido de logs.

Después de compilar la tienda, publicar su build y mantener el backend actualizado, el flujo no necesita Cloud Functions ni alojamiento de Python. Las reglas pueden tardar unos minutos en propagarse.

## Costos y avisos

Una consulta inicial de hasta 50 solicitudes recientes alimenta el panel local. Un listener recoge cambios en solicitudes activas, en vez de repetir consultas completas a Firebase. El panel vendedor lee la memoria del backend. El visitante consulta solo su documento cada 30 segundos pendiente o 15 segundos en proceso; deja de consultar al terminar o cancelar y pausa con la pestaña oculta. Los libros conservan el mecanismo paginado actual. Las búsquedas sí agregan lecturas/escrituras y comparten la cuota gratuita del catálogo; no se garantiza capacidad ilimitada.

Los teléfonos solo se muestran al dueño y al panel local. El operador revisa los resultados, abre el borrador de WhatsApp, envía manualmente y marca «avisado». No se manda ningún mensaje automáticamente. El documento visible por visitante se reemplaza al pedir la siguiente búsqueda; el historial privado conserva las anteriores.

## Verificación

`python -m unittest test_deep_search test_scraper_checkpoint test_book_query_routing`

En la tienda: `node test_deep_search.mjs` y `npm run build`. En el panel vendedor: `npm run build`.
