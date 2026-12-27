# Meta y Dotmail de AREPO

El escáner local usa los valores de **Sincronización de Meta** del vendedor. El lote predeterminado es de 12 conversaciones recientes cada 5 minutos. Al detectar un mensaje entrante nuevo despierta el proceso de correo en el backend. No espera a la ronda periódica de AREPO ni al siguiente minuto. El envío necesita la PC encendida y la sesión de Meta disponible.

## Configuración local

Usa el archivo privado `.env` del backend. No subas las credenciales ni los historiales. Reinicia el backend si cambias las variables.

```dotenv
AREPO_EMAIL_ENABLED=true
AREPO_EMAIL_TO=destino-de-arepo@dotmail.com
AREPO_EMAIL_FROM=cuenta@ejemplo.com
AREPO_SMTP_HOST=smtp.ejemplo.com
AREPO_SMTP_PORT=587
AREPO_SMTP_SECURITY=starttls
AREPO_SMTP_USER=cuenta@ejemplo.com
AREPO_SMTP_PASSWORD=contraseña-de-aplicación
AREPO_REPLY_MODE=verified
```

También se admite `ssl` con puerto 465. Con `AREPO_REPLY_MODE=draft` se pide un borrador. Con `verified` se solicita responder si el agente tiene permiso, comprueba el último mensaje y verifica la información. Es una instrucción por correo. Los permisos del receptor se controlan en AREPO. El piloto de envío local y el asistente local son independientes. Evita tener dos agentes enviando respuestas al mismo chat.

## Recepción y verificación

En la cuenta de AREPO comprueba que la dirección esté asociada al agente correcto y que pueda procesar mensajes entrantes de la cuenta remitente. El agente necesita acceso a Meta y al entorno local si va a usar el backend y los scrapers. El enlace de la tienda sí es público. El backend en 127.0.0.1 solo es accesible desde la PC local.

Confirma en Dotmail que un aviso con asunto `AREPO | Meta pendiente` inicia una ejecución al llegar. Comprueba la respuesta en el chat correspondiente. Hasta verificarlo, conserva la tarea periódica de respaldo con la comprobación del último mensaje. Una aceptación SMTP solo indica que el proveedor de salida aceptó el correo.

## Operación

- Al reiniciar se vuelven a leer en Meta los pendientes antes de enviarlos. La importación histórica no dispara avisos. Se consolidan los mensajes seguidos pendientes de un mismo chat. Se excluyen respuestas registradas, cierres, pagos y entregas dudosas.
- La cola local está en `meta_monitor.json`. Las fallas confirmadas de SMTP tienen espera progresiva. Si se interrumpe una entrega incierta, revisa la carpeta de enviados antes de intervenir. El asunto contiene los primeros 16 caracteres del SHA-256 del ID de evento.
- El backend registra eventos en `meta_arepo_events` con identificador determinista, referencia de conversación mediante hash, hora y canal. No escribe nombres, textos ni credenciales en esa colección. Si Firestore falla se conserva el registro local para reintentar. No se consulta la colección durante el escaneo.
- En el panel se muestran pendientes, aceptados por SMTP, entregas inciertas y registros pendientes de sincronizar. Las métricas de envío corresponden al historial local de hasta 2,000 avisos aceptados. Para detener avisos desactiva AREPO_EMAIL_ENABLED y reinicia.
- Pruebas locales sin envío real con `python -m unittest test_arepo_outbox test_arepo_email_trigger test_meta_workflow test_meta_scanner_coverage test_meta_webhook_bridge`.
