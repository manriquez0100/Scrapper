# Pagos de Buena memoria en Cloudflare

Servicio independiente de los navegadores y scrapers. La tienda conserva su sesión anónima de Firebase y los pedidos se guardan en Firestore. Las tarjetas se capturan exclusivamente en el checkout de Mercado Pago.

- Producción: `https://buena-memoria-pagos.manriquez010.workers.dev`
- Sandbox: `https://buena-memoria-pagos-sandbox.manriquez010.workers.dev`
- Webhook de cada entorno: `/payments/webhook`, tópico **Order (Mercado Pago)**.
- Aplicación de Mercado Pago: `6017660386028037`.

## Configuración privada

`configure.py` prepara `.secrets-live.json` y `.secrets-test.json` desde los archivos privados locales existentes. Esos archivos están ignorados por Git. Nunca subirlos al repositorio, Render ni al frontend. Los cuatro secretos de cada Worker son `MP_ACCESS_TOKEN`, `MP_WEBHOOK_SECRET`, `FIREBASE_SERVICE_ACCOUNT` y `ADMIN_TOKEN`.

El secreto administrativo es exclusivo del puente local del panel vendedor. El frontend público no lo conoce. Los compradores se autentican con su sesión anónima de Firebase y solo pueden preparar/consultar sus propios pedidos. Los webhooks exigen HMAC y vuelven a consultar el recurso auténtico de Mercado Pago; un parámetro `status=approved` de regreso no acredita un pago.

Conectar producción, desde esta carpeta:

```powershell
..\.venv\Scripts\python.exe configure.py --connect https://buena-memoria-pagos.manriquez010.workers.dev
```

Esto escribe `../mercadopago.cloud.env` (privado, ignorado) y `../../store/public/payments-config.json` (público, solo URL/proyecto/entorno). Reiniciar el backend vendedor cuando no haya scrapers trabajando para cargar el puente privado. La tienda debe publicar `mode=live` y la URL sin `-sandbox`.

## Desplegar y verificar

Wrangler debe estar autorizado en la cuenta indicada por `wrangler.toml`. Ninguno de estos comandos realiza cobros:

```powershell
node --test test/payments.test.mjs
wrangler deploy --env sandbox
wrangler secret bulk .secrets-test.json --env sandbox
wrangler deploy
wrangler secret bulk .secrets-live.json
```

El despliegue sin `--env` usa producción. `MP_ENABLED=false` en `[vars]` permite cerrar la creación de nuevos pedidos productivos; los webhooks y la conciliación de pedidos existentes siguen operando. `/health` informa el entorno y la activación sin exponer credenciales. `/admin/ready`, autenticado con el secreto administrativo, verifica Mercado Pago, Firestore y la presencia del secreto HMAC.

El cron revisa hasta 20 trabajos vencidos cada 15 minutos; los webhooks actualizan inmediatamente. Los trabajos pendientes se conservan en `mp_cloud_jobs_live` y `mp_cloud_jobs_test`. Los aprobados se revisan cada seis horas durante 90 días y siempre antes de registrar una transición de envío. Los pedidos no dependen de la RAM ni del disco de la PC. La nueva cola `mp_cloud_checkout_requests` evita que el proceso local antiguo cree otro checkout para la misma petición.

## Mensajes de Meta y aviso a Dot por Slack

El mismo Worker dispone de `GET/POST /facebook/webhook`. Solo se habilita al configurar los secretos privados `META_PAGE_ID`, `META_APP_SECRET` y `META_VERIFY_TOKEN` en Cloudflare. El GET valida el desafío de suscripción y el POST verifica `X-Hub-Signature-256` antes de guardar mensajes entrantes en `meta_webhook_events`; los eventos repetidos no crean otra ficha. La recepción funciona aunque la PC esté apagada.

Para activar el canal elegido por el dueño de la librería, crea un canal **privado** en Slack para estos avisos y una app de Slack con Incoming Webhooks autorizada a publicar allí. Guarda la URL resultante como secreto privado `SLACK_META_WEBHOOK_URL` del Worker; no la pongas en `wrangler.toml`, el repositorio ni el frontend. Al recibir un mensaje nuevo, el Worker publica el identificador del evento y un enlace a la conversación, sin incluir el texto del cliente. El aviso se intenta de inmediato y se reintenta en el cron de cinco minutos si Slack falla. La entrega queda registrada en el propio evento; un mismo webhook de Meta repetido no genera una segunda ficha.

El espacio existente es `store-buenammoria` (`T0CUDNB5PNV`). Ya se creó el canal privado `meta-ventas` (`C0CU5KP6WV9`) y la app de envío `Buena Memoria Meta` (`A0CUFHL4RQU`) con el único alcance `incoming-webhook`. El secreto de Slack se guardó en el Worker de producción y una publicación de prueba recibió HTTP 200. No divulgar ni imprimir su URL.

Configura los secretos con Wrangler desde `payments-worker`, usando la URL del webhook y los valores de la app de Meta al responder cada solicitud interactiva:

```powershell
wrangler secret put META_PAGE_ID
wrangler secret put META_APP_SECRET
wrangler secret put META_VERIFY_TOKEN
wrangler secret put SLACK_META_WEBHOOK_URL
```

El canal debe conectarse a **Dot** en el perfil de Dot, y se debe crear además una tarea de ChatGPT que vigile mensajes nuevos de ese canal. Conectar Slack o mencionar a Dot no crea por sí solo una tarea de vigilancia. El texto propuesto para esa tarea está en `DOT_META_SLACK_PROMPT.md`. La tarea debe recibir el identificador, abrir la conversación y la ficha del agente, comprobar que el último mensaje del cliente sigue sin respuesta, preparar la cotización con ejemplares y total de envío verificados y registrar una sola respuesta por identificador. Si falta disponibilidad, total, acceso a Meta o permisos de envío, la ficha se queda pendiente y se avisa al dueño. Probar primero con una conversación propia antes de habilitar envíos automáticos a clientes. No se ha comprobado todavía si los mensajes de una app Incoming Webhook activan una tarea de Slack en esta cuenta; es una condición de la prueba de punta a punta.

Cuando el backend local tenga `META_WEBHOOK_SYNC_ENABLED=true`, importa los eventos cada `META_WEBHOOK_POLL_SECONDS` (30 por defecto), los une al historial de Meta y prepara el borrador. El envío desde el panel sigue siendo manual. Configura en Meta Developers la URL de producción `https://buena-memoria-pagos.manriquez010.workers.dev/facebook/webhook`, el mismo token de verificación y la suscripción `messages` de la Página. Las pruebas de Meta con usuarios ajenos a los roles de la app requieren los permisos y el estado público que Meta indique en la configuración de Messenger.

No copies secretos de Meta al frontend ni coloques el token de la Página en Wrangler hasta que exista un flujo de envío aprobado. La publicación en Slack sirve de disparador y no llama directamente a Dot ni envía mensajes a Messenger. Dot requiere conexión propia a Slack, una tarea de eventos activa y acceso autorizado a Meta y al agente vendedor. La app de Meta también debe poder recibir eventos de clientes reales y enviar respuestas con los permisos correspondientes. Conservar el envío manual hasta probar esa conexión de punta a punta.

## Precio publicado

Por decisión de la librería, Mercado Pago toma el precio publicado en Firebase como total de venta. La ausencia del campo antiguo `priceIncludesShipping`, o su valor `false`, ya no exige una consulta previa para pagar. El servidor sigue comprobando existencia del documento, disponibilidad, stock e importe exacto contra Firebase. No se cambian costos ni campos históricos del catálogo para habilitar el checkout.

## Validación realizada

- Nueve pruebas del Worker: importes, disponibilidad, precio publicado, idempotencia, acreditación, reembolso y eventos repetidos, aislamiento de propietario/entorno, HMAC, CORS, acceso administrativo y transiciones de envío.
- Compra Sandbox `fb6af41d-affb-493b-a898-98bcfafb03d8` preparada desde el frontend a través del Worker: cotización de 479 MXN y enlace auténtico de Checkout Pro. No se pagó esa orden.
- Webhook firmado simulado contra el pago Sandbox genuino ya acreditado `b2437a39-c20d-4744-b4db-8ed840e2b4b7`: dos entregas HTTP 200, firma inválida HTTP 401, importe 479 MXN, estado aprobado y `paidAt` original conservado. Se trasladó ese pedido de prueba al procesador Cloudflare; no se creó una nueva transacción de tarjeta.
- No se ha realizado ni acreditado un pago real como parte de QA.

## Avisos y límites

Cloudflare confirma compras y deja `notificationPending=true`/`alertSeen=false` aunque la PC esté apagada. El panel vendedor muestra el contador y puede avisar en el escritorio cuando está abierto con su backend local. No se ha configurado correo SMTP ni un proveedor de correo/push en la nube: no prometer avisos de escritorio con el panel cerrado.

Se utiliza Workers Free; no se activó un plan de pago. El tráfico y el tiempo de CPU deben mantenerse dentro de sus límites. Firestore conserva sus cuotas Spark. No publicar los endpoints del agente o de los scrapers ni copiar credenciales privadas a una variable `VITE_*`.
