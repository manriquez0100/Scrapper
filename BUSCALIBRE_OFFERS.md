# Precios y ofertas de BuscaLibre

- El costo es el precio que se paga al proveedor (`.ped` de la edición seleccionada, o su precio regular cuando no hay rebaja). El margen se aplica una sola vez. `poblar.py` conserva su estrategia de margen y usa este mismo costo, no un precio que ya tenga ganancia.
- Solo un precio de referencia real y mayor al costo (`.pvp` o tachado de esa edición) identifica una oferta. Un porcentaje o una recomendación de otro libro no bastan.
- `priceOriginalValue` y `sourcePrice` conservan el costo. `supplierListPrice` conserva la referencia del proveedor. `supplierOfferPrice` vincula el aviso a nuestro precio de venta, ya con margen y terminación comercial.
- Al guardar la oferta se registran `supplierOfferStartedAt` y `supplierOfferExpiresAt`, cinco días después. Lecturas repetidas de la misma combinación de proveedor, costo, referencia y precio final conservan la fecha, incluso si venció. Un cambio comprobado de precio puede iniciar una nueva vigencia.
- Al desaparecer la oferta del proveedor, se limpian esos campos. Al vencer la vigencia, se retiran el aviso de descuento y el contador; no se inventa un incremento automático del precio. El precio del catálogo se actualiza en la siguiente lectura verificada o edición autorizada.
- El porcentaje público compara la referencia con nuestro precio final, no copia el porcentaje del proveedor. Si el margen elimina el ahorro, no se anuncia un descuento. Las promociones navideñas mantienen su validación y sus campos independientes.
- Resultados, detalle y PNG usan la misma comparación. El PNG incluye fecha y hora absolutas de vencimiento en Ciudad de México. Los contadores no consultan Firebase.

Los registros anteriores pueden actualizarse sin repetir búsquedas ni ejecutar los otros scrapers:

```powershell
# Previsualiza una ficha; no escribe cambios en Firebase.
.\.venv\Scripts\python.exe refresh_buscalibre_offers.py
# Actualiza únicamente enlaces ya registrados de BuscaLibre; reanuda el avance.
.\.venv\Scripts\python.exe refresh_buscalibre_offers.py --apply
# Consulta el avance local, sin lecturas de Firebase ni del proveedor.
.\.venv\Scripts\python.exe refresh_buscalibre_offers.py --status
```

El programa consulta solo `books` con `source=buscalibre`, en páginas de 100. Conserva los documentos originales y sus versiones en `data/buscalibre-offers-refresh/checkpoint.sqlite3`, carpeta ignorada por Git. Cada escritura exige que la versión de Firebase siga vigente; si hubo otra edición se vuelve a leer esa ficha antes de decidir. No cambia portadas, descripciones, entrega ni campos de campañas independientes.

Los precios automáticos se calculan con el costo comprobado y la ganancia de `pricing_config.json`. Se respetan indicadores de precio manual y cambios detectables posteriores a la regla de precios. También se protege el precio de $1,499 de la ficha de Michoacán editada explícitamente por el dueño en este chat, cuyo registro antiguo carece de ese indicador. Una campaña navideña cuyo precio regular ya no coincida o cuyo descuento deje de cubrir el costo conserva sus campos y pasa por las validaciones habituales; no se fuerza un descuento inválido.

Dos lecturas HTTP como máximo, con separación fija. CAPTCHA, HTTP 403/429 o cuota agotada detienen el proceso y conservan pendientes. No se utilizan proxies ni se eluden verificaciones. Las páginas sin una edición seleccionada o sin precio comprobable se dejan sin modificar y se anotan para revisión. `--retry-errors` permite revisarlas de nuevo expresamente. El índice público se publica cada 100 cambios y al terminar, sin releer toda la colección.

Validación sin cobros ni escrituras reales:

```powershell
.\.venv\Scripts\python.exe -m unittest test_buscalibre_prices test_firestore_catalog test_catalog_pricing test_promotions -q
```

En `store`: `npm run test:payments`, `npm run test:cards` y `npm run build`. La página local `/test-fixtures/buscalibre-offers.html` permite revisar oferta vigente, libro sin oferta y oferta vencida, con los componentes y estilos de la tienda.
