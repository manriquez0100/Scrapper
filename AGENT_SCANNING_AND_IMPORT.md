# Escaneo de Meta e importación por enlace

## Messenger

En la terminal del agente, abre **Escáner de Meta**. **Escanear todo** revisa Principal, Listo y Spam, conserva las conversaciones existentes y vuelve a comprobar sus historiales. **Reanudar** conserva el trabajo completado y recupera el recorrido parcial. **Pausar** guarda la lectura parcial. Requiere la sesión de Meta del perfil local de Edge.

El descubrimiento identifica los contactos por el ID de su conversación, incluyendo clientes con el mismo nombre. Si la fila expone un enlace verificable lo utiliza directamente; en las demás filas espera la selección antes de registrar su ID. La carpeta, el número de tramos, la posición, los contactos visibles y un enlace de referencia quedan en `meta_monitor.json`. Reanudar prioriza la carpeta incompleta y abre su referencia guardada. Como Meta carga la lista por partes, intenta recuperar el tramo con saltos rápidos sin abrir chats anteriores; no supone que un único cambio de scroll haya cargado todo. Si Meta no permite validar el tramo, conserva el checkpoint y avisa; nunca vuelve al inicio automáticamente. Solo **Escanear todo** elimina ese checkpoint. Los nombres ayudan a localizar la ventana, pero el ID de cada cliente siempre se verifica al leer la fila. Tras alcanzar todas las carpetas, el seguimiento normal vuelve a revisar novedades desde la parte reciente.

Los mensajes se guardan por su identificador, sin duplicarlos al unir ventanas antiguas. Los historiales incompletos conservan su límite de lectura y sus mensajes; el navegador puede tener que releer ventanas para alcanzar nuevamente ese límite. Se espera un inicio estable durante al menos 15 segundos, sin indicador de carga, antes de marcar un historial como completo. Una carga detenida se conserva como parcial. No se invoca a la IA para importar el archivo histórico.

El lector versión 3 invalida una sola vez las antiguas marcas de recorrido completo, sin borrar mensajes, y vuelve a verificar las carpetas. Al terminar cada ciclo de lectura espera cinco minutos, salvo una solicitud manual que lo despierte. El envío al cliente sigue sujeto a la acción explícita del operador.

## Mercado Libre

Abre **Scrapers → Importar un libro por enlace** y pega una publicación HTTPS de Mercado Libre México. La lectura comienza automáticamente: se encola la solicitud, Chrome abre la publicación y la ficha se completa sin capturar sus campos a mano. La consulta no escribe en Firebase.

El lector conserva su sesión en `.browser-profiles/catalog-import-chrome`. Si hay un Chrome con depuración local configurado mediante `CATALOG_IMPORT_CHROME_DEBUGGER_ADDRESS` o `MELI_CHROME_DEBUGGER_ADDRESS`, utiliza una pestaña propia de esa sesión; no cierra el navegador del usuario ni exporta sus cookies. No es necesario configurar esas variables para utilizar el perfil propio del lector.

Si Mercado Libre exige iniciar sesión o completar un CAPTCHA, el estado cambia a `waiting_verification` y conserva la solicitud. El operador completa ese paso en la ventana visible de Chrome y la extracción continúa automáticamente. No se resuelven CAPTCHAs mediante código ni se cambia a captura manual. Una espera de más de 15 minutos queda con la opción **Reintentar lectura en Chrome**. Las solicitudes se procesan en una sola cola para no interferir entre publicaciones.

Revisa título, autor, editorial, formato, costo, envío, ganancia, precio final, llegada e imágenes. **Calcular precio sugerido** usa la regla comercial del catálogo. El guardado exige confirmar libro físico, disponibilidad y costos; rechaza formatos digitales y un precio que no supere el costo más envío. Guarda la procedencia y sus costos en el esquema compartido y actualiza el índice público. La ficha confirmada lleva marca de precio manual.

Las revisiones duran 24 horas y se conservan en `data/catalog-imports`, carpeta ignorada por Git. La pestaña recuerda la solicitud y puede recuperarla al recargar. Cambiar el enlace cancela su lectura anterior. Reintentar la misma confirmación recupera su resultado; no crea otro libro. Los endpoints locales incluyen `POST /catalog/import/mercadolibre/preview`, `GET /catalog/import/mercadolibre/preview/{id}`, `POST /catalog/import/mercadolibre/preview/{id}/retry`, `POST /catalog/import/mercadolibre/preview/{id}/cancel` y `POST /catalog/import/mercadolibre/confirm`.

## Comprobaciones

```powershell
.\.venv\Scripts\python.exe -m unittest test_meta_scanner_coverage test_meta_workflow test_customer_import test_catalog_import test_catalog_import_browser test_firestore_catalog -q
```

En `frontend-agenteVendedor`: `node test_catalog_import.mjs`, `npm run test:promotions` y `npm run build`. Las pruebas usan conversaciones y fichas sintéticas; el guardado se valida con un repositorio simulado. Se comprueba que una verificación detenga la extracción y que esta continúe automáticamente al resolverla, conservando la sesión entre publicaciones.
