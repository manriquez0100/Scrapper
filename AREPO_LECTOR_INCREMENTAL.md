# Lector incremental y entregas de AREPO

La rama `feature/arepo-lector-incremental` incluye el backend y el panel vendedor. La tienda pública se mantiene sin cambios. Se reutilizan FastAPI, la sesión local de Edge, SQLite, Dotmail y los scrapers existentes.

## Puesta en marcha

1. Utiliza ambos repositorios en la misma rama. Comprueba que se conserva `Scrapper/logs/customer_requests.sqlite3`. Antes de sustituir una instalación en uso, guarda otra copia consistente con la API de respaldo de SQLite.
2. Cuando corresponda aplicar la versión, cierra el arranque alternativo de AREPO y su panel. El iniciador del backend reutiliza cualquier servicio sano en el puerto 8000. Si continúa ejecutándose la copia alternativa, no cargará estos módulos.
3. Desde la raíz ejecuta `iniciar_backend.bat` e `iniciar_frontend_agente_vendedor.bat`. La migración es aditiva y transaccional al iniciar FastAPI. Conserva IDs, trabajos, perfiles y comprobantes. Importa las publicaciones pendientes una vez. El lector se inicia apagado.
4. Verifica en **Herramientas → Scrapers y avisos** que el lector esté apagado. El panel consulta el estado local. La captura manual queda para revisión sin inventar un destinatario. El mismo cliente, título y preferencias guardados en menos de cinco minutos reutilizan la ficha manual aún en revisión.
5. **Esperar autorización expresa de Juan para la prueba controlada.** Con acceso permitido y el lector apagado, abrir **Probar la lectura de un solo chat**, pegar el enlace de una conversación de Messenger de la página y confirmar **Autorizar una lectura**. Meta puede marcar ese chat como leído. La prueba ocupa un turno y termina automáticamente. Solo muestra el número de mensajes visibles y entrantes. No guarda su contenido, no incorpora el chat a la cola y no activa búsquedas, correos ni entregas. Si falta el contacto, el identificador real o cambia el chat, la comprobación falla sin recorrer otros hilos.
6. El escaneo general requiere otra autorización. **Autorizar e iniciar** permite leer la bandeja completa por turnos y puede poner en cola búsquedas y avisos internos de Dotmail según la configuración del piloto. Verificar primero los registros y el ritmo con el envío apagado.
7. **Operaciones AREPO → Encender envío local** habilita contactos reales, incluidas solicitudes anteriores que sigan vigentes. Revisar primero el conjunto de pendientes y los permisos. Se requiere lector activo, `AREPO_PILOT=1`, etapa de cotización y envío automático permitidos en Meta. Los avisos de búsqueda también requieren la etapa de recepción. Una pausa, detención o nuevo inicio desactiva la autorización local de envío.

## Funcionamiento y recuperación

- Un solo lector controla la sesión. Lecturas, entregas, comprobaciones y avisos comparten el intervalo entre aperturas, de 3 a 5 minutos por defecto. Se puede ampliar. Cada lote admite 10 turnos y cada ciclo 100, incluidos los prioritarios. El descanso inicial entre lotes es de 5 minutos.
- Se compara la actividad de la bandeja y se persiste una huella de los metadatos. Solo se registra una petición al comprobar mensajes entrantes. El cursor usa el ID de conversación. La lista de candidatos pendientes sobrevive al cambio de orden y al reinicio. Las vistas previas no crean encargos.
- Si solo desaparece el indicador de no leído y se verificó el mismo MID, el lector evita reabrir el chat. También reconoce mensajes propios comprobados durante la entrega. Se conserva la revisión cuando falta un identificador, cambia el contenido entrante o hay una lectura manual pendiente.
- La publicación verificada crea una tarea por solicitud en `delivery_tasks`. Las entregas tienen prioridad y alternan con lecturas. Los títulos listos del mismo hilo se agrupan. En Messenger salen las fotos autorizadas antes del texto. En Facebook solo se publica texto en el comentario verificado. El límite es de $1,500 MXN por ejemplar. Una excepción requiere confirmar solicitud, ficha e importe en el panel.
- Se revisan las condiciones de la ficha y el historial antes de enviar. Si cambiaron el precio, las existencias o el plazo, revalidar la oferta. Si hay un pago, rechazo, cambio de encargo o identidad dudosa, revisar el hilo sin forzar el envío.
- Si una ficha requiere revalidación, se conserva su historial de fotos y se cotizan solo los otros títulos vigentes. Un error temporal del catálogo programa un reintento de esa ficha. La comprobación de contexto y destinatario sigue abarcando el hilo completo.
- La tarea pública sin enlace espera en SQLite en `waiting_route`. Al registrarse el enlace del comentario exacto vuelve a la cola de verificación. La aparición del enlace no acredita un envío ni elimina reservas anteriores. Un seguimiento que falla antes de confirmar el contexto se aplaza 30 minutos para atender a otros clientes.
- El intento se registra antes de pulsar Enviar. Solo se confirma con un MID o ID de respuesta pública real y compatible. Si hubo un corte, se comprueba el historial en un turno posterior. Con evidencia insuficiente queda pendiente de revisión. Conservar las reservas y los comprobantes incluso si ya venció el tiempo de espera. Nunca borrar esas filas para desbloquear un envío.
- Si la búsqueda tiene trabajo pendiente verificable, puede enviarse un único aviso entre 1 y 12 horas desde la solicitud. En Facebook requiere enlace directo, autor e hilo sin respuestas previas ni conflicto privado. Ante cualquier duda queda como borrador. Un aviso no cuenta como cotización.
- Ante CAPTCHA, 403, 429 o una restricción detectada se detiene la lectura y se conserva la cola. Reanudar únicamente cuando el acceso esté permitido y con nueva autorización. Las búsquedas locales no requieren que el lector esté activo.
- El respaldo previo de esta instalación es `logs/before-incremental-1798585642.sqlite3`. Contiene datos privados y queda excluido de Git. Si se revierte la versión, detener ambos procesos y conservar primero la base actual. Restaurar una copia antigua sin conciliar los comprobantes más recientes puede hacer que se repitan envíos.

## Medición y pruebas

`GET /facebook/meta/incremental` muestra actividad, turno siguiente, cola y motivo de pausa. `GET /arepo/pilot/operations` informa tiempos medios por etapa, entregas por hora, edad de las fichas pendientes, bloqueos y margen estimado por libro. El margen descuenta costo y envío del precio. Cada título confirmado cuenta por separado aunque varios compartan un solo mensaje. El tiempo de entrega corresponde al registro de la confirmación. Las ventas vinculadas se contabilizan en la hora de vinculación.

Para comparar rendimiento, anota durante periodos de igual duración los títulos con entrega confirmada, pendientes de más de una hora, minutos de publicación a entrega y turnos consumidos. El volumen real depende de Meta y de cuántos títulos se agrupen por turno.

Desde la raíz, las pruebas del backend usan SQLite temporal y sustituyen el navegador y los servicios externos.

```powershell
.\Scrapper\.venv\Scripts\python.exe .\Scrapper\verify_arepo_offline.py
```

En `frontend-agenteVendedor` se usó Node 22.

```powershell
node --experimental-strip-types --test --test-reporter=spec test_arepo_controls.mjs test_catalog_import.mjs test_conversion_metrics.mjs test_promotions.mjs test_sales_trend.mjs test_sales_workspace.mjs test_store_insights.mjs
npm run build
```

## Resultado de validación local

Pasaron las 282 pruebas del backend y las 27 del panel. TypeScript y Vite compilaron correctamente. Se simularon la interrupción del cliente 15 por el 3 y el regreso al 16, dos lectores simultáneos, reinicios, lotes, restricciones, envíos agrupados, pagos, cambios de existencias, autorizaciones de precio y pérdida de respuesta después de enviar. La prueba del panel usó componentes renderizados con datos simulados.

En un lote simulado con diez chats ya registrados, al desaparecer los diez indicadores de no leído quedaron cero reaperturas pendientes. La prueba de reinicio tras perder la confirmación de un envío verificó una publicación, una foto y un texto con sus respectivos comprobantes simulados. El segundo turno recuperó la entrega sin repetirla. Estos casos prueban el comportamiento de la cola y no miden el rendimiento real de Meta.

## Prueba controlada de Messenger

El 30 de diciembre de 2026 se comprobó una conversación real por enlace directo, con autorización para una lectura. Se ejecutó la ruta `/facebook/meta/incremental/check` en un proceso aislado con el perfil habitual de Edge y la base local. Se identificaron seis mensajes visibles, uno entrante. La prueba consumió un turno, conservó el cursor, liberó la reserva y terminó con el lector y el despacho apagados. No se incorporaron mensajes al registro incremental ni se enviaron respuestas. Abrir el chat puede marcarlo como leído en Meta.

El backend anterior siguió en servicio. Esta prueba no cubrió el recorrido general de la bandeja, los comentarios públicos, el envío de fotos y textos ni la conciliación en vivo. Esas operaciones requieren una autorización aparte.
