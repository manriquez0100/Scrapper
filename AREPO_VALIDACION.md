# AREPO · actualización local y pruebas

Rama común `fix/arepo-flujo-cotizaciones-20261228`. Bases de referencia de origin/main

| Proyecto | Base | Archivos principales |
|---|---|---|
| Scrapper | 156307b | arepo_offers.py, arepo_requests.py, arepo_publisher.py, arepo_evidence.py, firestore_catalog.py |
| store | da376a8 | src/App.tsx, src/services/purchaseReadiness.ts |
| frontend-agenteVendedor | cf8fd46 | src/components/ArepoBoard.tsx, src/components/ManualBookButton.tsx |

## Protocolo local

Usar solo desde el vendedor local. Rutas relativas a `/arepo/requests`. Los campos originales de ManualBook se conservan.

1. **Vigencia.** El vendedor contrasta la oferta con el proveedor. En la ficha publicada, «Revalidar oferta» envía `POST /{id}/revalidate` con el libro completo y `observation`. La observación incluye variant (identificador del proveedor), checked (segundos Unix, hasta 15 minutos), url, condition, isbn, format, image_urls, stock, price (total MXN), delivery_from, delivery_to y delivery_unit. Si se detecta discrepancia, no enviar. Si ya no hay existencias usar «Descartar oferta». Una captura válida mantiene la ventana local de una hora del publicador. No hay consulta automática del proveedor en cada reserva. El resultado pasa a pending_publication sin enlace utilizable. La outbox compara el documento previo dentro de la transacción de catálogo. Sin coincidencia, ante edición externa o si la tienda no refleja los nuevos datos, la entrega permanece bloqueada. Verificar la misma URL, precio, plazo, datos y fotos. No hay transacción distribuida ni reversión automática del catálogo. La tienda necesita los atributos de la nueva versión para verificar. La URL del verificador sigue apuntando a la tienda configurada en el código. No ejecutar ese worker contra producción para las pruebas.
2. **Variante.** En captura AREPO indicar la variante exacta y transcribir la condición del proveedor independientemente. Amazon requiere esa evidencia. ISBN se compara sin guiones, y las encuadernaciones en edición se validan contra formato. Una declaración humana errónea en ambos campos no se detecta automáticamente. La nueva estimación relativa se aplica a la ficha manual y cotización. No se recalculan pedidos ni comprobantes.
3. **Rechazo.** `POST /{id}/reject-offer` devuelve la alternativa, también al repetir la llamada. La anterior queda superseded con sus fotos. Cargar nueva oferta con /results en el nuevo ID. No se retira la ficha del catálogo global. Una reserva en curso impide el rechazo. No utilizar una alternativa para eludir un envío incierto.
4. **Historial.** `POST /{id}/reconcile` y el panel inspeccionan sin reservar. El texto histórico exige remitente, conversación, orden de fotos, contenido y un ID mid. comprobado. Un mensaje posterior no autoriza otro envío. Pago, cierre o estado incierto mantienen las protecciones. La respuesta a una pregunta posterior requiere revisión independiente.
5. **Reserva.** `GET /{id}/reply` reserva un paso privado. No usar para sondeo. Guardar attempt_id y registrar /photo-sent antes de pedir el siguiente paso. Registrar /response-sent con el ID real. En Facebook usar /public-reconcile antes de /public-reply y después del envío. `POST /{id}/delivery-failed` solo admite el token de la reserva vigente y un fallo inequívoco anterior al clic. Ejemplo de cuerpo

   `{"attempt_id":"<token>","reason":"composer_missing","clicked":false}`

   Otras causas admitidas son attachment_not_loaded y button_disabled. Nunca usar ante timeout, duda, clic o falta de comprobante. No se liberan por antigüedad. Reservas públicas anteriores sin token requieren conciliación manual. El operador debe garantizar que el fallo ocurrió antes del clic.
6. **Cola.** `GET /queues/ready` prioriza entregas verificadas por antigüedad y separa verification y reserved. Es orientativa. Cada reserva vuelve a comprobarse en SQLite. Las notas se generan con títulos pendientes de la misma conversación y evento. El texto reservado queda congelado. `GET /metrics/weekly` devuelve entregas con prueba de siete días, promedio por hora calendario, mediana y p95 en segundos por fase, solicitudes, errores abiertos y rechazos. El tiempo final se mide hasta la conciliación. Los grupos cuentan por solicitud. Comparar semanas completas y revisar duplicados por conversación y comprobante antes de concluir si se alcanzan 8–10 por hora de trabajo.

## Verificación reproducible sin servicios reales

En cada proyecto usar un entorno de pruebas sin secretos. En Cloud se ejecutó lo siguiente desde cada raíz. El runner sustituye FirebaseUploader, bloquea conexiones y usa SQLite temporal. La excepción simulada 429 es esperada en el test de cuota.

```bash
# Scrapper
python -m pip install -q --target /tmp/arepo-deps -r requirements.txt
PYTHONPATH=/tmp/arepo-deps python verify_arepo_offline.py
# store
npm ci --cache /tmp/npm-cache --ignore-scripts --no-audit --no-fund
node test_delivery.mjs
node test_payment_instructions.mjs
node_modules/.bin/tsc --noEmit && node_modules/.bin/vite build --outDir /tmp/store-dist
# frontend-agenteVendedor
npm ci --cache /tmp/npm-cache --ignore-scripts --no-audit --no-fund
npm run test:workspace
node_modules/.bin/tsc --noEmit && node_modules/.bin/vite build --outDir /tmp/agent-dist
```

Pasaron 88 pruebas Python (incluyen TestClient, concurrencia, migración, fallos de verificación, variante, reemplazo, historial, acuse, reservas, parciales y FakeDatabase con escritura condicional), 7 del panel, dos scripts de tienda y ambas compilaciones. No se probó un navegador conectado a Meta, Firebase real, proveedores, envío de mensajes, rendimiento sostenido, publicación web ni el equipo del vendedor.

## Actualización del Dot en Windows

1. Desde la carpeta que contiene los tres repositorios, registrar la versión y estado locales. Verificar los SHA remotos con los del informe. No sobrescribir trabajo local ni usar reset. Comprobar que el supervisor y los procesos escuchando pertenecen a esta instalación. Si son servicios administrados, usar su supervisor, sin iniciar una segunda copia.

```powershell
$branch = 'fix/arepo-flujo-cotizaciones-20261228'
$repos = 'Scrapper','store','frontend-agenteVendedor'
$prior = @{}
foreach ($repo in $repos) {
    if (git -C $repo status --porcelain) { throw "Cambios locales en $repo" }
    $prior[$repo] = git -C $repo rev-parse HEAD
    git -C $repo fetch origin $branch
    if ($LASTEXITCODE) { throw "Fallo de fetch en $repo" }
    git -C $repo rev-parse FETCH_HEAD
}
$prior
Get-NetTCPConnection -LocalPort 8000,5173 -State Listen | Select-Object LocalPort,OwningProcess
```

2. Anotar los SHA previos fuera del repositorio. Pausar automatizaciones y piloto, confirmar que no hay envíos ni publicaciones en curso. Detener de forma normal solo el backend y panel identificados (Ctrl+C en sus consolas si se iniciaron con start-dev.ps1). Confirmar que no hay escritor activo. Guardar copia SQLite consistente y protegida fuera de Git. No copiar credenciales ni mostrar datos de clientes.

```powershell
$backup = Join-Path $env:LOCALAPPDATA ("arepo-" + (Get-Date -Format yyyyMMdd-HHmmss) + ".db")
if (Test-Path .\Scrapper\logs\customer_requests.sqlite3) {
    & .\Scrapper\.venv\Scripts\python.exe -c "import sqlite3,sys; src=sqlite3.connect('file:Scrapper/logs/customer_requests.sqlite3?mode=ro',uri=True); dst=sqlite3.connect(sys.argv[1]); src.backup(dst); assert dst.execute('pragma integrity_check').fetchone()[0]=='ok'; dst.close(); src.close()" $backup
    if ($LASTEXITCODE) { throw 'No hay respaldo válido' }
}
foreach ($repo in $repos) {
    git -C $repo switch --detach FETCH_HEAD
    if ($LASTEXITCODE) { throw "No se pudo cambiar $repo" }
}
Push-Location Scrapper
& .\.venv\Scripts\python.exe verify_arepo_offline.py
Pop-Location
if ($LASTEXITCODE) { throw 'Fallaron las pruebas' }
```

3. La migración aditiva 8→9 crea delivery_attempts y replacements en la primera transacción. Para una prueba integrada aislar previamente la red externa y trabajar con una instalación de prueba, base temporal, piloto y monitor apagados, sin credenciales. No usar bases de clientes ni iniciar procesos productivos para probar. Si el arranque local confirmado es el del repositorio y las dependencias ya existen, iniciar con `& .\Scrapper\start-dev.ps1` (backend 127.0.0.1:8000 y panel 5173). El script no levanta store. Verificar con `Invoke-RestMethod http://127.0.0.1:8000/arepo/requests/metrics/weekly` y el panel AREPO. No activar publicación ni envíos mientras la tienda compatible y el flujo de comprobantes no estén validados.

## Reversión

Detener los mismos procesos y conservar el piloto apagado. Hacer un segundo respaldo del estado actual. Con los SHA registrados ejecutar `foreach ($repo in $repos) { git -C $repo switch --detach $prior[$repo] }`. Si no hubo actividad posterior al respaldo, con los procesos detenidos mover la base actual y sus archivos -wal y -shm a una carpeta protegida y copiar el respaldo validado al nombre original. Si hubo actividad, conservar la base v9 y sus tablas aditivas, sin reactivar la versión anterior hasta conciliar manualmente cada reserva y publicación. El código antiguo ignora los bloqueos nuevos. No restaurar datos antiguos sobre comprobantes recientes. Un cambio de rama no revierte una ficha remota. Reanudar solo tras validar estado y versión con el supervisor original.
