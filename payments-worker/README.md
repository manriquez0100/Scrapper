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
