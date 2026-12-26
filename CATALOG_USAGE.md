# Catálogo y cuota Spark

## Lecturas de la tienda

La tienda obtiene los identificadores de una sola página con
`POST /storefront/catalog` en el Worker. El orden, los filtros y la selección
personalizada se aplican antes de paginar. El Worker comprueba el manifiesto
cada minuto cuando recibe tráfico y comparte los bloques inmutables del índice.
Al arrancar con la caché vacía también se leen el manifiesto y sus bloques.
Si el Worker anterior aún no tiene la ruta, la tienda mantiene el mecanismo
de compatibilidad que descarga el índice compacto al navegador.

Cada página solicita a Firebase hasta 20 fichas de `books` mediante `IN`.
Se reutilizan las fichas vigentes de la misma revisión. Los contadores se
guardan 15 minutos. La compra debe comprobar los precios actuales.
En desarrollo Vite usa el espejo SQLite para elegir los identificadores.
Si Firestore agota la cuota, la vista local permite consultar una página
del espejo sin confirmar la compra.

Tras cambiar `store/src/services/catalogSelection.ts`, ejecuta
`npm run catalog:engine` en `store` para regenerar el módulo del Worker.
Publica primero el Worker y después la tienda. No se necesita exponer el
backend Python a Internet.

Permite lectura pública de `books` y `catalog_public_index` en las reglas;
conserva las escrituras restringidas al escritor de confianza. Ninguna credencial
administrativa debe enviarse a la tienda.

## Inserciones y publicación del índice

Las fichas que no cambiaron no se reescriben. Una caché breve evita también la
segunda lectura al recibir el mismo resultado por callback y lote final. Después
se verifica mediante transacción: una lectura y cero escrituras si no cambió.
Los checkpoints cuentan fichas confirmadas, incluidas las que no necesitan cambios.
El registro `firebase_catalog.log` distingue processed/writes/unchanged/cache_hits.

Los scrapers iniciados por el backend acumulan cambios en SQLite y publican
los bloques modificados y su manifiesto en conjunto, con un intervalo de
tres minutos entre publicaciones ordinarias. Una captura manual puede
adelantar la publicación. El indicador de cambios pendientes se conserva
al reiniciar. Cambiar de página no escribe fichas en Firebase.
Los bloques anteriores se conservan 24 horas para lectores cacheados y luego se
eliminan. El navegador consulta siempre los precios de las fichas seleccionadas.

El backend local mantiene un espejo SQLite en `data/catalog.sqlite3` y publica
el índice; no necesita estar accesible desde Internet. Los scrapers actualizan
este espejo al confirmar la transacción en Firebase. El ciclo de mantenimiento
se ejecuta mientras el backend local está abierto. Para publicar manualmente:

```powershell
.\.venv\Scripts\python.exe -m public_catalog_index
```

La preparación inicial del espejo lee el catálogo existente una sola vez en
lotes de 20 con cursor persistido. No borra ni vuelve a insertar los libros.
Una copia ya preparada evita esas lecturas al reiniciar el servicio. Conserva
el SQLite; `CATALOG_CACHE_PATH` permite ubicarlo en almacenamiento persistente.

Los cambios externos con `updatedAt` de tipo timestamp se sincronizan cada
15 minutos. La revisión completa periódica está desactivada por defecto
(`CATALOG_FULL_SYNC_SECONDS=0`). Para detectar eliminaciones externas o cambios
manuales sin timestamp, ejecuta `sync_catalog.py --refresh` y publica después
el índice. Este proceso puede leer una vez cada documento del catálogo.
Si el escritor está apagado el índice publicado permanece disponible.

## Gandhi y Librero en Andanzas

Disponibles en los botones del panel vendedor, `POST /scrapers/gandhi`,
`POST /scrapers/libreroenandanzas` y la ejecución colectiva `POST /scrapers/all`.

Ambos admiten `?query=...`, cancelación y reanudación con los checkpoints comunes.
Consultan hasta 15 fichas por búsqueda, sin navegador ni modelo de lenguaje.

Porrúa está disponible con `POST /scrapers/porrua?query=Don%20Quijote` y también
participa en `POST /scrapers/all`. Consulta el catálogo público de Porrúa,
verifica que cada ficha sea un libro físico en existencia y suma $100 MXN de
envío al costo de origen antes de aplicar el margen. El panel vendedor permite
iniciarlo individualmente y ver su avance.

Gandhi usa el catálogo público VTEX y revalida cada candidato en su ficha individual.
Exige SKU físico `FI`, ISBN de libro y oferta de Gandhi disponible con cantidad
positiva y precio válido. Excluye digitales, audiolibros, artículos de papelería,
preventa e impresión bajo demanda. El inventario público VTEX es una estimación,
por lo que se ofrece un ejemplar confirmado y no se publica la cifra como stock
exacto. Precio: costo en MXN más margen; envío y llegada quedan por confirmar.

Librero en Andanzas lee la búsqueda pública y contrasta la ficha HTML con los datos
Shopify del producto: libro impreso, variante física que requiere envío, disponible,
oferta InStock, moneda MXN y precio coincidente. Conserva las fotos del ejemplar y
los datos bibliográficos disponibles. El precio se calcula como costo del libro
+ $200 MXN de envío + margen. El envío se registra en `shippingCostMXN`, forma
parte de `totalCostMXN` y no de `markupMXN`. La fecha de llegada no se inventa.

El margen CLI predeterminado es $200 MXN y puede cambiarse con `--ganancia-envio`.
No se hacen escrituras en Firebase con `--dry-run`:

```powershell
.\.venv\Scripts\python.exe scrappers/scrapperGandhi.py "El principito" --limit 1 --max-results 2 --dry-run
.\.venv\Scripts\python.exe scrappers/scrapperLibreroEnAndanzas.py "historia" --limit 1 --max-results 1 --dry-run
```

Al revalidar un ejemplar agotado se registra como revisado/omitido, sin contarlo
como guardado. Un error de red o cuota mantiene el trabajo pendiente de reanudación.

## Tobeira de Oza

El proveedor `tobeiradeoza` está incluido en `POST /scrapers/all` y dispone de
`POST /scrapers/tobeiradeoza?query=Milton`. El panel vendedor permite ejecutarlo,
reanudarlo y cancelarlo como las demás fuentes, con sus checkpoints de avance.
Consulta hasta 15 fichas por búsqueda y conserva la galería de imágenes.

Los importes en EUR se convierten a MXN con el tipo de cambio de Frankfurter;
`TOBEIRA_EUR_MXN` permite fijarlo manualmente. Se registra el precio original,
la conversión y el margen. El envío a México y la llegada quedan por confirmar:
el precio es provisional y el ticket no presenta instrucciones de depósito hasta
tener un total con envío. No se inventan valoraciones del vendedor.

Para una prueba sin guardar libros:

```powershell
.\.venv\Scripts\python.exe scrappers/scrapperTobeiraDeOza.py "Milton" --limit 1 --max-results 1 --dry-run
```

## Diagnóstico

El registro del escritor y los bloques reemplazados ayudan a detectar
actividad, pero no son un desglose de facturación. Agrupar escrituras en
una solicitud solo reduce el consumo si se evitan escrituras de documentos.

[Precios de Firestore](https://firebase.google.com/docs/firestore/pricing)
