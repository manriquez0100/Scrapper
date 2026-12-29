# AREPO: verificación de vigencia antes de cotizar

La reserva de entrega privada y pública exige que la ficha verificada coincida
con el ejemplar solicitado, precio, existencia, costos, fotos y plazo. Se
mantienen todas las guardas de contexto y autorización de entrega. La antigüedad
de una oferta publicada, por sí sola, no invalida su ficha.

**Comprobación de fuente:** antes de entregar, AREPO o el scraper autorizado
debe confirmar en la fuente real que el ejemplar, existencia, precio, envío y
plazo siguen vigentes. El backend no visita por su cuenta los proveedores,
ni una fecha de comprobación demuestra por sí sola existencia actual.

- Si todo es idéntico a la ficha verificada y disponible, sigue el protocolo de
  reserva existente. No es necesario volver a publicar.
- Si hay falta de stock, costo/plazo incierto, cambio de variante o error
  técnico, conserva borrador. No suministres stock inventado. Registra
  POST /arepo/requests/{id}/invalidate-offer con, por ejemplo,
  {"reason":"unavailable","checked":1798519426.14,"url":"https://proveedor.example/ejemplar","variant":"copy-123"}.
  Usa el instante real de la verificación (segundos Unix) y el enlace/variante
  ya registrados. Motivos aceptados: unavailable, price_changed,
  shipping_unconfirmed, delivery_unconfirmed, technical_error, variant_changed,
  description_inconsistent. No cambia ficha, fotos ni comprobantes.
- Si cambian solo términos del mismo ejemplar, POST /arepo/requests/{id}/revalidate
  con el resultado original actualizado y observation de la comprobación real
  (variant, checked, url, condition, isbn, format, image_urls, stock, price,
  delivery_from, delivery_to, delivery_unit; cost y shipping son obligatorios
  si cambiaron). Se preservan la identidad, contenido bibliográfico y fotografías.
  Los plazos, fechas de entrega, cláusulas explícitas de existencias disponibles y costos de importación/envío incluidos incrustados en la descripción se eliminan
  mediante reglas limitadas a cláusulas comerciales; el plazo estructurado
  es la referencia. Si el texto no se puede separar sin dudas, revisar.
- El resultado vuelve a publicación/verificación; espera BOOK_PUBLISHED.
  Si los datos no cambiaron, solo se vuelve a verificar la ficha y no se
  escribe de nuevo en Firebase. Si el mismo enlace ya fue entregado a otro
  cliente, no se cambian sus condiciones: revisa una alternativa.
- No se libera ninguna reserva ni se modifica un registro enviado para
  eliminar el bloqueo. Un comprobante real se concilia por el flujo habitual.

Los plazos externos siempre se expresan en días naturales o hábiles desde el
registro del pedido. Años editoriales, ISBN, páginas y fechas históricas no se
eliminan de una descripción bibliográfica normal.
