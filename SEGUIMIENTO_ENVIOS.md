# Seguimiento local de compras a proveedores

En **Ventas, utilidad y seguimiento → Seguimiento de compras a proveedores**:

1. Selecciona **Chrome · sesión existente**. En **Conectar Chrome · configuración inicial**, muestra la carpeta y el código. En el mismo perfil de Chrome donde ya está abierta la sesión de Mercado Libre, abre `chrome://extensions`, activa Modo de desarrollador y carga descomprimida la carpeta `chrome-shipment-reader`. Abre la extensión y pega el código del panel. Mantén abierta su pestaña de conexión. La extensión abre su propia pestaña de compras, comparte la sesión existente y no navega ni cierra las otras pestañas. No copia cookies ni contraseñas. Su acceso se limita a `myaccount.mercadolibre.com.mx` y al backend local. No guarda ni transmite importes o datos bancarios.
2. Pulsa **Escanear compras**. Si la sesión expiró, completa el acceso o la verificación manualmente en la pestaña del lector. También puedes elegir **Edge · sesión independiente** para usar el perfil separado anterior.
3. Revisa título, rango de llegada y domicilio privado. Registra primero la venta y selecciona su tienda.
4. Selecciona la venta y confirma que cliente, libro y domicilio corresponden. Pulsa **Vincular venta**.
5. Pulsa **Iniciar seguimiento automático**. Se revisan las entregas pendientes y las compras vinculadas cada 30 minutos. **Detener seguimiento** conserva las vinculaciones y el checkpoint; **Reanudar lectura** continúa el lote interrumpido.

Las compras se envían directamente al cliente. Para un rango del proveedor se publica el último día como fecha tentativa, sin prometer una entrega más temprana. Solo se actualizan ventas vinculadas con una lectura nueva y un estado reconocido. Un cambio de cliente, título o domicilio exige revisar y volver a vincular la compra. Un estado no retrocede; cancelaciones, reembolsos, problemas y estructura desconocida requieren revisión y conservan el último avance publicado.

El backend local y Chrome deben permanecer encendidos, con la pestaña de conexión de la extensión abierta. Si estaba habilitado el monitor, el siguiente arranque lo reanuda y espera la conexión de Chrome. La clave de emparejamiento y el registro `data/shipment_tracking.sqlite3` son locales y están excluidos de Git. La clave no da acceso al registro de ventas, a Firebase ni a Mercado Pago. Los comandos solo permiten abrir listados/detalles de compras, leer campos de seguimiento o cerrar la pestaña creada por el lector; no permiten ejecutar comandos arbitrarios. Una sesión requerida o un error deja el monitor a la espera de intervención; no se evaden verificaciones.

La pantalla consulta progreso en SQLite: su sondeo no lee Firebase. Cada ciclo consulta las ventas vinculadas por ID con la nueva ruta privada `GET /admin/sales/{id}`. Hasta que se publique esa mejora del Worker, es compatible con la consulta acotada del registro existente. Escribe únicamente cuando cambia el estado o la llegada, mediante la API privada existente. Esa API conserva los importes y actualiza la proyección pública de forma atómica; nunca se llama a pagos. Actualmente su guardado usa tres escrituras (venta, acumulado y proyección) por venta modificada. La dirección queda local en el panel vendedor y nunca se envía a la consulta pública.

## Incorporar otras tiendas

`shipment_readers/base.py` define `ShipmentReader` y `Shipment`. Cada adaptador implementa `validate_url`, `discover` y `parse`; registra su instancia en `shipment_readers/__init__.py`. Los perfiles de navegador, checkpoints, asociación con ventas, sincronización y controles se comparten. No mezclar estos lectores autenticados con los scrappers del catálogo ni añadir costos/datos de pago al modelo `Shipment`.

## Pruebas sin compras reales

```powershell
.\.venv\Scripts\python.exe -m unittest test_shipment_tracking test_sales_ledger
.\.venv\Scripts\python.exe -m unittest test_chrome_shipment_session
node --test chrome-shipment-reader/test_protocol.mjs
```

Las pruebas usan HTML sintético y un registro en memoria; no realizan compras, pagos ni escrituras en Firebase. Los cambios de esta entrega se mantienen locales: no se suben ni despliegan.
