# Programa de afiliados por recomendación

El programa atribuye compras con Mercado Pago. El código **no aplica descuentos** y no modifica el importe cobrado. Los depósitos manuales en OXXO y las transferencias fuera de Mercado Pago no participan.

## Flujo

1. La tienda muestra la invitación en cada nueva entrada o recarga, aunque el visitante ya la haya cerrado o sea afiliado, también al entrar directamente a una ficha o al carrito. El botón **Dejar de mostrar este popup** guarda una exclusión persistente en ese navegador. La sección encima de **Nuestra historia**, **Afíliate** y el enlace del pie de página permiten abrirlo manualmente incluso si se desactivó la invitación automática. No consulta Firebase al mostrar la invitación. El regreso de Mercado Pago con `?pedido=...` conserva el foco en la confirmación de la compra.
2. El creador registra nombre, teléfono, correo, una foto opcional y un código único de 1 a 5 letras mayúsculas o números. Debe autorizar el almacenamiento, contacto y uso público de su nombre y foto promocional. Teléfono y correo son privados.
3. El comprador introduce el código en el formulario de Mercado Pago y pulsa **Validar código**. Se muestra el nombre del creador.
4. El servidor vuelve a validar el código, actividad y compras propias; toma el nombre de su registro privado y guarda `affiliate: {code, name}` en `mp_orders`. Ignora nombres o estados de pago enviados por el cliente.
5. Una compra real con `paymentStatus=approved`, `paidAt`, `fulfillmentStatus=delivered` y sin revisión genera **$20 MXN por pedido**, aunque incluya varios libros. Pendientes, pruebas, reembolsos y contracargos no lo son. La atribución histórica se conserva en esos casos, sin presentarla como comisión ganada.

El panel vendedor tiene **Afiliados y recomendaciones**, con contactos privados y compras paginadas de cada código. **Compras y envíos** también muestra la atribución. Se cargan 20 afiliados o hasta 50 compras por página, únicamente al abrir o actualizar la sección.

## Comisiones y liquidación

La comisión es fija: **$20 MXN por pedido entregado con pago real aprobado**, independientemente de cuántos libros incluya el pedido. Un pago aprobado todavía en preparación o envío no genera comisión. El servidor guarda la cantidad de 2000 centavos y las condiciones vigentes en la atribución del pedido. El panel calcula las comisiones generadas en las páginas de compras que se han cargado. No hay transferencias automáticas ni registro de liquidación bancaria: el pago al creador y su fecha se gestionan manualmente. No se garantiza ingreso por registrarse.

## Almacenamiento y privacidad

- `affiliates/{uid}`: perfil privado, consentimiento versionado `referrals-v2`, actividad y fecha.
- `affiliate_codes/{CODE}`: reserva privada del código con referencia al propietario. Se crea junto al perfil en una sola operación atómica; un código no puede pertenecer a dos creadores.
- `mp_orders/{orderId}.affiliate`: copia del código y nombre validados, la comisión fija de 2000 centavos y la versión de condiciones. No copia teléfono ni correo del creador al pedido del comprador.
- Las reglas mantienen ambas colecciones de afiliados cerradas al acceso directo del navegador. Los endpoints públicos requieren la sesión anónima de Firebase ya utilizada por la tienda. No se incorpora login visible ni nuevas credenciales.

«Ya tengo un código» permite consultar el código público por correo, teléfono, nombre completo o código desde otro navegador. Usa coincidencias exactas indexadas y no recorre la colección. Los nombres de registros antiguos deben escribirse tal como fueron registrados; también puede usarse correo o teléfono. Ante varias coincidencias se pide otro dato. Consultar no transfiere la propiedad ni permite editar el perfil.

La foto se recorta y comprime en el navegador a un JPEG de hasta 48.000 caracteres base64 y se guarda en el documento del perfil, sin bucket adicional. El Worker comprueba tamaño, formato y dimensiones. Solo la sesión propietaria puede cambiar o quitar la foto persistida. Otra sesión puede personalizar una descarga sin escribir en el perfil. El PNG de 1200 × 1500 incluye foto circular, nombre de la librería, slogan, nombre público y código; no muestra contactos. La foto no se copia a las atribuciones de los pedidos.

## Publicación

Se reutilizan configuración y secretos actuales de Cloudflare, Firebase y Mercado Pago. No hay claves nuevas que rellenar.

1. Desde `payments-worker`, desplegar primero el Worker actualizado (sandbox para QA y después producción). Endpoints: `POST /affiliates/register`, `/affiliates/me`, `/affiliates/lookup`, `/affiliates/recover` y `/affiliates/photo`. Solo registro y foto admiten cuerpos de hasta 64 KiB; las demás rutas conservan su límite anterior.
2. Compilar y publicar las reglas de la tienda con `python configure_mercadopago.py --apply`. El único permiso adicional es que el comprador pueda incluir su `affiliateCode` válido en su propia solicitud de pago. Los perfiles y reservas siguen siendo privados.
3. Publicar el frontend de la tienda y reiniciar el backend local del vendedor con el nuevo código. La inscripción y atribución pública continúan funcionando con la PC apagada mediante Cloudflare.

Publicar primero Worker y reglas evita que un frontend nuevo encuentre rutas ausentes o que Firebase rechace solicitudes con código. No cambiar las colecciones ni su seguridad a lectura pública.

## Pruebas

- Worker: `node --test test/payments.test.mjs test/promotions.test.mjs`.
- Backend: `python -m unittest test_affiliates test_mercado_pago test_mercado_pago_orders`.
- Tienda: `npm run test:payments` y `npm run build`.
- Panel vendedor: `npm run build`.

Las pruebas simulan datos, registro y aprobación en memoria. No se ejecutan cobros ni liquidaciones reales.
