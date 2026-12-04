# Mercado Pago · ramas exclusivas

Las tres carpetas (`store`, `Scrapper`, `frontend-agenteVendedor`) tienen una rama `feature/mercadopago`. El frontend vendedor no tenía repositorio: se creó una base `main` con su estado anterior. El backend tenía cambios previos sin commit: se preservan y NO deben agregarse con `git add .` a esta rama. Los commits de Mercado Pago solo incorporan sus archivos y el punto de instalación en `main.py`.

## Configuración mínima

1. En Mercado Pago Developers → Tus integraciones crea una aplicación para **pagos online / Checkout Pro / API de Orders**, sitio México.
2. Copia `mercadopago.env.example` a `mercadopago.env` (ya se preparó localmente vacío).
3. Para pruebas usa una cuenta de vendedor de prueba y su Access Token. Completa `MP_ACCESS_TOKEN`, `MP_MODE=test`, `MP_API=orders`, `MP_ENABLED=true` y `MP_STORE_URL` con la URL HTTPS de la tienda de pruebas. No mezcles un vendedor de producción con compradores de prueba. No se usa Public Key porque el checkout redirige al sitio oficial.
4. Ejecuta `python configure_mercadopago.py --apply` en el backend. Publica las reglas privadas de `store/firestore.rules`; requiere la cuenta de servicio existente y permiso de despliegue.
5. Inicia el backend y el panel vendedor con los `.bat` existentes. Compila/publica la rama de la tienda en un despliegue de pruebas; no se ha fusionado Mercado Pago a `main`.
6. Tras probar con vendedor/comprador de prueba, cambia explícitamente a credenciales productivas y `MP_MODE=live`. No compartas tokens en el chat, Git, variables `VITE_` ni archivos públicos.

## Arquitectura local

El comprador crea `mp_checkout_requests/{uid}` mediante su sesión anónima de Firebase. Solo adjunta IDs de libros, el importe que aceptó y datos de entrega; nunca puede marcar un pago como aprobado. El backend lee hasta 20 fichas actuales, exige stock y `priceIncludesShipping=true`, verifica el importe con centavos y crea `mp_orders/{uuid}`. Si cambió el precio o falta cotizar envío, bloquea el pago para que el comprador actualice su selección o consulte a la librería.

Python crea una orden Checkout Pro en `/v1/orders`, con caducidad de 30 minutos, y guarda `checkout_url`. La creación usa una clave de idempotencia durable. Se mantiene compatibilidad con integraciones existentes mediante `MP_API=preferences`, aunque el panel de Mercado Pago advierte que esa API será descontinuada. El comprador revisa el total y hace clic en «Continuar en Mercado Pago». No hay cobros automáticos desde la tienda. Un reinicio recupera la orden repitiendo la misma solicitud idempotente; un nuevo intento rechazado no oculta un pago previamente aprobado.

La reserva de proveedores no está controlada por esta tienda: revisa existencia/edición con el proveedor antes de preparar el envío. Agregar al carrito no reserva el libro y la compra no dispara pedidos automáticos a proveedores. Las comisiones de Mercado Pago afectan la utilidad; no se añade un recargo oculto al comprador.

`mp_orders` contiene datos personales y solo permite lectura directa al dueño; el panel accede mediante el backend local Admin SDK. Las últimas 200 compras se muestran separadas entre en curso/pasadas; todas permanecen en Firebase. Cada visitante puede preparar hasta 10 pedidos por ventana de 24 horas con un minuto entre solicitudes. Estos límites no sustituyen protección contra abuso por identidades nuevas.

## Confirmación y avisos

No se confía en la URL de regreso ni en el contenido del Webhook. Se consultan los pagos oficiales, validando referencia externa, collector de la cuenta, moneda MXN, importe y modo test/live. Un pago aprobado crea un aviso duradero y habilita preparación manual → enviado (requiere paquetería y guía) → entregado. Pagos duplicados, reembolsos parciales/totales y contracargos ponen el envío en revisión. Los reembolsos se gestionan manualmente en Mercado Pago, no desde este panel.

Por defecto se concilia cada 30 segundos aproximadamente mientras Python está encendido; los aprobados se revisan cada diez minutos durante hasta 90 días, entre las últimas 200 compras. Si esperas mayor volumen o revisiones de compras anteriores, se debe ampliar con paginación/conciliación histórica. Si apagas la PC, Mercado Pago puede recibir el pago, pero el aviso y la tienda se actualizan al volver a encenderla. La página debe decir «confirmación pendiente» hasta verificarlo, nunca prometer inmediatez sin servidor.

El panel muestra un contador de pagos sin atender y permite activar notificaciones del navegador (requiere panel abierto). Para avisos adicionales completa `MP_SMTP_*` y `MP_NOTIFY_EMAIL`; usa contraseña de aplicación y SMTP con STARTTLS. Los correos se reintentan y podrían duplicarse si el proceso cae después de enviar y antes de registrar la entrega: el identificador del pedido permite reconocerlos. No se envía ningún correo mientras falte configuración.

Opcionalmente configura un receptor público HTTPS **solo para** `/payments/webhook` y su secreto `MP_WEBHOOK_SECRET` (tópico `orders_v2` en el panel de Mercado Pago para API de Orders); no publiques los endpoints administrativos ni todo el puerto 8000 mediante un túnel. El receptor comprueba firma HMAC y vuelve a consultar el pago. El modo local no depende del Webhook; para avisos continuos incluso con la PC apagada hace falta infraestructura siempre disponible o los avisos nativos de Mercado Pago.

## Dirección aproximada

El botón usa la geolocalización del navegador solo tras una acción del cliente y su permiso. Envía esas coordenadas desde el navegador a BigDataCloud para obtener ciudad/estado/código postal cuando existan. No guarda coordenadas ni hace geolocalización por IP, seguimiento o consultas de terceros. Si el cliente rechaza el permiso o falla el proveedor, completa el formulario manualmente. Siempre debe revisar calle, colonia y número. Documentación: https://www.bigdatacloud.com/docs/free-api/free-reverse-geocode-to-city-api

## Pruebas

`python -m unittest test_mercado_pago test_mercado_pago_orders`: integración FastAPI + repositorio simulado + transporte HTTP de Mercado Pago simulado: precios, stock, envío, firma, rechazo, aprobación repetida, importe/cuenta/moneda/entorno y entrega manual.

`node test_mercado_pago.mjs` y `npm run build` en la tienda; `npm run build` en el panel vendedor. Las pruebas con transporte simulado no sustituyen una compra Sandbox completa. Para Checkout Pro Orders se usan las credenciales de prueba y una tarjeta de prueba, sin sesión de Mercado Pago, desde incógnito; no requiere una cuenta de comprador de prueba. No realizar cargos reales durante QA.

Fuentes oficiales: https://www.mercadopago.com.mx/developers/es/docs/checkout-pro-preferences/overview y https://www.mercadopago.com.mx/developers/es/docs/checkout-pro-preferences/payment-notifications

## Configuración verificada el 3 de diciembre de 2026

Se creó la aplicación `Los libros de la buena memoria` (Checkout Pro / Orders) y se guardó su token de prueba solo en `mercadopago.env`, excluido de Git. `/users/me` confirmó una cuenta `test_user`. La API real creó y consultó una orden `ORDTST` de $10.00 MXN en estado `created`, sin presentar pago. La orden de diagnóstico caduca automáticamente. Esto valida autenticación y creación/consulta de órdenes, pero todavía no una transacción acreditada con tarjeta de prueba. Para probar el regreso completo desde localhost hay que configurar `MP_STORE_URL` con una URL HTTPS de este frontend (túnel o despliegue de la rama); la URL productiva actual todavía no sirve la rama Mercado Pago.

## Producción preparada

El ambiente productivo de la aplicación fue activado con autorización del titular. `mercadopago.env` contiene la credencial real validada mediante una consulta de autenticación, `MP_MODE=live`, `MP_API=orders` y `MP_ENABLED=false` hasta publicar el frontend. La configuración anterior se conservó en `mercadopago.test.env`; ambos archivos están excluidos de Git. No se creó una orden productiva ni se hizo un cargo real.

Ejecuta `check_mercadopago.py --production --frontend` para verificar sin cobrar. Cuando la rama de la tienda esté publicada en la URL configurada, `start_mercadopago_production.bat` repite la comprobación, habilita e inicia el backend. El manifiesto Render y los pasos de publicación están en `store/DEPLOY_MERCADOPAGO.md`. Los secretos se quedan en la PC.

No se han configurado un receptor Webhook público ni correo SMTP; se conserva la conciliación local y los avisos del panel. Para notificaciones con la computadora apagada es necesario un receptor siempre disponible o los avisos de la propia app de Mercado Pago.

## Compra Sandbox acreditada · 3 de diciembre de 2026

Se completó una compra real en el entorno Sandbox desde la tienda local, con datos ficticios de entrega y la Mastercard de prueba oficial terminada en 0366, titular APRO, en una ventana de incógnito. No hubo dinero real ni envío.

- Pedido local: `b2437a39-c20d-4744-b4db-8ed840e2b4b7`.
- Orden remota: `ORDTST01M8ZP7RSBN06HNR2VZ1AGR7PK`.
- Operación de prueba: `193236599158`; importe: **479.00 MXN**.
- La consulta autenticada a `/v1/orders/{id}` devolvió `processed / accredited`, `currency=MXN`, `total_amount=479.00` y `total_paid_amount=479.00`, con cuenta `test_user` verificada.
- El backend concilió automáticamente y guardó `paymentStatus=approved`, `paidAt`, `notificationPending=true`, `alertSeen=false`, `fulfillmentStatus=new` y `mode=test`.
- La tienda local mostró «Pago confirmado» y el panel vendedor «Compras y envíos 1 pagos por atender», con la compra identificada como PRUEBA. Se conservó el pedido para revisión; no se registró envío ni se enviaron correos.
- Se corrigió la consulta anticipada de un documento privado aún inexistente: ahora se espera a que la solicitud esté preparada antes de leer la orden, sin ocultar errores de permisos.

El regreso automático apunta todavía al sitio público, que no contiene esta versión. Falta publicar la rama para validar allí la recuperación del pedido con el mismo navegador. Los permisos de notificaciones de escritorio y el envío SMTP no se probaron.

Guía oficial utilizada: https://www.mercadopago.com.mx/developers/es/docs/checkout-pro-orders/integration-test/test-purchase-with-card
