# Catálogo estático y cuota Spark

La tienda publicada consulta **directamente Firebase**. No necesita un backend
público ni llama a `127.0.0.1:8000`. Las rutas locales `/catalog/books` se conservan
como utilidad del agente, pero no son dependencia de la tienda.

## Lecturas de la tienda

- El índice público `catalog_public_index/manifest` señala bloques compactos con
  identificadores, títulos normalizados, términos de búsqueda y categorías.
- La primera visita lee el manifiesto y sus bloques: actualmente 17 documentos
  para 1,577 títulos. No descarga todas las fichas.
- La portada puede conservar el índice cinco minutos. La barra de búsqueda
  siempre vuelve a leer manifiesto y bloques desde Firebase con `no-store`.
  Los resultados de búsqueda, incluidos los vacíos, nunca se responden desde
  la caché. Esto implica lecturas de metadatos por cada búsqueda efectiva.
- Cada página obtiene como máximo 20 documentos de `books` con una consulta `IN`
  sobre sus identificadores. No usa offsets, ni lee páginas previas para saltar
  a una página lejana. En búsquedas, cambiar o repetir página consulta Firebase;
  la caché de páginas se reserva para navegar la portada sin un texto de búsqueda.
- Un enlace directo carga únicamente la ficha solicitada. No se realizan conteos
  periódicos ni consultas al backend Python desde Render.

Permite lectura pública de `books` y `catalog_public_index` en las reglas;
conserva las escrituras restringidas al escritor de confianza. Ninguna credencial
administrativa debe enviarse a la tienda.

## Inserciones y publicación del índice

Las fichas que no cambiaron no se reescriben. Una caché breve evita también la
segunda lectura al recibir el mismo resultado por callback y lote final. Después
se verifica mediante transacción: una lectura y cero escrituras si no cambió.
Los checkpoints cuentan fichas confirmadas, incluidas las que no necesitan cambios.
El registro `firebase_catalog.log` distingue processed/writes/unchanged/cache_hits.

El escritor Python publica el índice inmediatamente después de cada guardado. Solo
cambios bibliográficos, nuevos identificadores, precios o cambios en términos/categorías
modifican sus bloques. El precio público permite ordenar globalmente antes de
paginar sin leer todas las fichas. Los cambios únicamente de fotos no reescriben el
índice. Esta publicación añade escrituras de metadatos: los bloques cambiados
más un manifiesto. Se evita hacerlas por cada visitante o cada precio leído.
Un libro nuevo o un cambio de precio puede requerir tres escrituras: ficha,
bloque y manifiesto. Cambiar el orden en el navegador no escribe datos.
Si falla la publicación, el guardado se informa como pendiente de completar;
reintentarlo no vuelve a escribir una ficha idéntica.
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

Los cambios externos con `updatedAt` de tipo timestamp se sincronizan cada cinco
minutos en el escritor local. Una revisión completa diaria detecta también
inserciones sin timestamp y eliminaciones; esa revisión consume aproximadamente
una lectura por documento del catálogo. Si el escritor está apagado, el índice
publicado sigue funcionando y se actualizará al reanudarlo. Para adelantar una
revisión completa, ejecuta `sync_catalog.py --refresh` y publica después el índice.
Los fallos de cuota conservan checkpoints/copia y aplican una espera de una hora.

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

## Causas del consumo anterior

El front descargaba toda la colección en bloques de 300 antes de recortar la
página y repetía conteos por minuto/al enfocar. Esto gastaba lecturas. La escritura
repetida de fichas idénticas por los scrapers gastaba escrituras; mostrar páginas
no escribe libros. Para atribuir cantidades históricas exactas, consulta Usage
en Firebase. Agrupar operaciones en un lote no reduce por sí solo su cuota.

Firestore Standard ofrece 50,000 lecturas y 20,000 escrituras diarias sin costo.
Fuente: https://firebase.google.com/docs/firestore/pricing
