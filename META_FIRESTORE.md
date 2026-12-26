# Persistencia incremental de chats de Meta en Firestore (piloto privado)

## Flujo
```
MetaInboxReader / webhook -> ingest() -> conversations.json (fuente local)
                              |
                              +-> SQLite outbox -> batch/set -> meta_private_chats
```
La rama no despliega ni activa el piloto. Sigue funcionando la atención local aunque Firestore devuelva 429 o no haya conexión. El webhook existente y el scanner comparten el mismo punto de ingreso; no hay segundo lector de Firestore. No se reimporta el historial anterior: una observación en vivo aporta únicamente IDs de mensajes no vistos en la conversación local, y los imports históricos siguen siendo locales. Las ventanas que solo tienen adjuntos/salientes se conservan sin disparar el modelo ni un envío automático.

- `meta_private_chats/{hash(page_id,thread_id)}`: nombre mostrado, IDs, último mensaje observado, conteo, estado, necesidad de respuesta y resumen de búsquedas. No contiene URLs de perfiles, dirección, teléfono, comprobantes, borradores ni historial completo como una sola ficha.
- `.../messages/{hash(chat_id,message_id)}`: ID estable, rol, momento de registro y texto opcional (máximo 12.000 caracteres, con marca de truncado). No copia archivos, fotos, enlaces de adjuntos ni datos estructurados de pago. El texto conversacional puede contener información personal: mantener el acceso exclusivamente en servidor y aplicar una política de retención antes de habilitarlo.
- SQLite `data/meta_firestore_outbox.sqlite3` conserva IDs y estados, elimina el payload de los registros entregados, coalescea resúmenes que cambian y retiene los pendientes en fallos. El ledger de IDs debe preservarse durante reinicios; no borrarlo para reintentar. Si SQLite falla, se conservan IDs pendientes en el perfil local y se reintentan al reiniciar o en la siguiente observación. Mantener una sola instancia emisora por este outbox.
- No se requiere leer ningún documento de Firebase, ni usar un lease o heartbeat. Cada nuevo mensaje consume una escritura, además de una por resumen efectivamente cambiado (se agrupan cambios antes del flush). Batch reduce llamadas, no documentos facturados. Los reintentos ambiguos pueden facturar otra escritura aunque el ID evite duplicados; cuentan contra el presupuesto antes de enviar.

## Configuración (en .env local, fuera de Git)
```dotenv
FIREBASE_PROJECT_ID=<proyecto privado verificado>
META_FIRESTORE_SYNC_ENABLED=false
META_FIRESTORE_RULES_VERIFIED=false
META_FIRESTORE_INCLUDE_TEXT=true
META_FIRESTORE_BATCH_SIZE=100
META_FIRESTORE_FLUSH_SECONDS=30
META_FIRESTORE_WRITE_BUDGET_24H=2000
```
Usa el cliente Admin que ya inicializa el backend y rechaza otro proyecto. No requiere una segunda cuenta ni credencial. El presupuesto de 2.000 intentos en ventana móvil de 24h **es compartido solo por este mirror**, no por todos los scrapers. Se puede reducir para preservar margen en la cuota de Firebase; no sustituye Cloud Monitoring. Máximo de lote 250. Backoff persistente con jitter tras fallos y SDK sin retry automático para controlar intentos.

## Verificación privada antes de activar
El repositorio de la tienda tiene en `firestore.rules` un catch-all que deniega todas las demás colecciones (`allow read, write: if false`); no hay una regla que permita leer esta nueva colección. Comprobar que las reglas **desplegadas en el proyecto exacto** son las esperadas; verificar en emulador/análisis de reglas que lectores anónimos y usuarios autenticados sin permisos no pueden leer/listar/escribir ni la colección raíz ni su subcolección de mensajes. Esta regla explícita puede añadirse al archivo de reglas en la revisión si se desea, sin cambiar los demás matches:

```
match /meta_private_chats/{document=**} {
  allow read, write: if false;
}
```

Un match falso no anula un match más amplio verdadero: revisar todos los matches. No habilitar acceso mediante el storefront, ni exponer al cliente SDK Admin ni endpoints públicos de chat. Verificar las credenciales del backend, permisos mínimos del servicio, tratamiento/retención de texto y restricciones de acceso al equipo local. Puede arrancar con `META_FIRESTORE_INCLUDE_TEXT=false` para un piloto exclusivamente de IDs/estados. El flag `META_FIRESTORE_RULES_VERIFIED=true` es una confirmación operativa del administrador, no una comprobación dinámica. Solo después de revisar estas condiciones, habilitar `META_FIRESTORE_SYNC_ENABLED=true` en una puesta en marcha aprobada; conservar la cola al detener el servicio.

`GET /facebook/meta/status` añade `firestore_mirror` con métricas agregadas: pendientes, intentos de escritura en 24h, mensajes entregados, lecturas del mirror (0), retraso de reintento, tamaño del lote y presupuesto. No expone texto ni IDs del outbox. Comparar con métricas de Firestore para las demás cargas.

## Pruebas
```sh
python -B -m unittest test_meta_firestore test_meta_workflow -v
```
Usan SQLite temporal, snapshots sintéticos y un doble de Firestore; nunca un proyecto real. Casos: 250 mensajes en lotes 100/100/51 (250 documentos de mensaje + 1 resumen), reinicio/deduplicación, recibo ambiguo, 24h, cambio de resumen durante commit, privacidad, exclusión de historiales, adjuntos, recuperación local y regresiones del scanner. La prueba de reglas desplegadas y la prueba integrada con un emulador real quedan pendientes antes de activar en producción.
