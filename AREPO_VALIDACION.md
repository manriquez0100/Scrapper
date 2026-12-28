# AREPO · integración local 28122026

Esta rama sustituye las instrucciones de la primera prueba Cloud. No activar directamente los commits Cloud ni cambiar los directorios activos. La copia local de integración contiene fuentes seleccionadas, comparte la lectura de objetos Git con los repositorios originales y no es una instalación de producción. No ejecutar start-dev.ps1 aquí. No hay servicios iniciados, datos reales, credenciales ni bases copiadas. No publicar los cambios locales sin revisión del vendedor.

## Interfaz que debe conservar el Dot

- GET /arepo/requests/{id}/reply permite sondeo. No autoriza envíos.
- En privado, POST /delivery-claim devuelve token, stage y expires. POST /delivery-start con el mismo token autoriza un solo paso. Un intento iniciado queda bloqueado incluso si vence. Confirmar cada foto con /photo-sent y el texto con /response-sent. Conservar el ID real y el orden. Ante incertidumbre, conciliar. No repetir.
- En público, comprobar el hilo con /public-reconcile. /public-reply devuelve attempt. /delivery-failed solo admite una interrupción comprobada antes del clic con failed_before_submit=true y el token privado o attempt público correspondiente. Requiere lector y comprobación fresca. No utilizar ante timeout, falta de comprobante, clic o duda.
- /results conserva catalog_id y verified_photo_urls. Amazon requiere observation con variante y condición comprobadas. Contrastar ISBN y encuadernación con el proveedor. La verificación es del vendedor, no hay acceso automático a la variante en Amazon. El panel permite capturar, revalidar y descartar.
- POST /reject-offer conserva fotos y abre la alternativa en otro ID. POST /revalidate usa QuoteBook con observation (variant, checked en segundos Unix, url, condition, isbn, format, image_urls, stock, price, delivery_from, delivery_to y delivery_unit). La captura de evidence tiene vigencia de 15 minutos. Reserva e inicio verifican la ventana de una hora de la cotización. La outbox condiciona la escritura al documento anterior, conserva el ID y bloquea entrega hasta comprobar la ficha. Fichas externas con ID distinto se actualizan en su origen. Un cambio incompatible o falta de stock requiere descartar. La tienda debe exponer data-ready, data-stock, data-delivery y data-images. No habilitar la publicación si la tienda correspondiente aún no es compatible.
- Se conserva la lógica local de grupos, fotos de referencia, títulos pendientes, comprobantes antiguos, preguntas posteriores, despliegue de respuestas ocultas, métricas horarias y exclusiones. GET /arepo/requests/queues/ready separa entregas de verificaciones y reservas. GET /arepo/requests/metrics/weekly mide solicitudes con prueba, promedio por hora calendario, mediana y p95 por fase. No prueba una tasa operativa sostenida.

## Pruebas aisladas en Windows

Desde la carpeta de integración que contiene los tres repositorios, con el entorno Python local y dependencias JavaScript ya instalados:

```powershell
$python = Join-Path $HOME 'scrapper\Scrapper\.venv\Scripts\python.exe'
& $python -B .\verify_sources.py
if ($LASTEXITCODE) { throw 'Fuentes cambiadas' }
Push-Location .\Scrapper
try { & $python -B .\verify_arepo_offline.py } finally { Pop-Location }
if ($LASTEXITCODE) { throw 'Revisar pruebas Python' }
& $python -B .\verify_interfaces.py
if ($LASTEXITCODE) { throw 'Revisar interfaces' }
```

Resultado de referencia: 103 pruebas Python con TestClient, SQLite temporal y dobles de persistencia, correo y lector. El 429 de cuota está simulado. TypeScript sin emisión para panel y tienda, scripts test_sales_workspace.mjs, test_delivery.mjs y test_payment_instructions.mjs. El adaptador usa dependencias instaladas por ruta y un comentario sintético en memoria. No se probó Meta, tienda real, proveedor, Firebase, rendimiento sostenido ni arranque del servicio.

## Activación y reversión bajo supervisión del Dot

1. Comparar las huellas y los diffs de integración con los tres árboles activos. Si una fuente cambió, reintegrarla en otra copia de prueba y volver a validar. No aplicar un parche sobre las carpetas activas ni sustituir las ramas 28122026.
2. Preparar una versión ejecutable independiente desde el mecanismo local de versiones con las fuentes revisadas. Conservar las rutas de datos y configuración del supervisor original sin copiar secretos. Instalar la tienda compatible antes de habilitar la verificación remota. Probar con datos de prueba y salida de red desactivada. Esta copia selectiva es solo para revisión y pruebas.
3. Antes de cambiar la versión activa, pausar automatizaciones y comprobar que no hay entregas inciertas ni publicación en curso. Conservar el ejecutable anterior y su configuración. Confirmar el procedimiento de recuperación SQLite administrado por el responsable. La migración aditiva v11 a v12 crea replacements y conserva delivery_fence y public_claims. La base experimental con delivery_attempts es incompatible. No combinar bases.
4. Solo tras la autorización de activación, detener de forma normal la instancia identificada, apuntar su supervisor a la versión validada e iniciar una sola instancia. Verificar rutas, salud y reservas sin enviar. No arrancar dos lectores sobre el mismo perfil. Si falta la tienda compatible o la ruta efectiva del supervisor, detener la activación.
5. Para revertir, pausar y detener la nueva instancia. Volver a apuntar el supervisor a la versión previa intacta. Conservar la base actual con comprobantes nuevos. Revisar antes de reactivar el piloto si hay superseded, replacements, outbox en curso o reservas iniciadas. No restaurar un estado antiguo sobre actividad posterior, borrar bloqueos ni reenviar. La reversión de código no deshace escrituras remotas.
