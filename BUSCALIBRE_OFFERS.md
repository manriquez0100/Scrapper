# Precios y ofertas de BuscaLibre

- El costo es el precio que se paga al proveedor (`.ped` de la edición seleccionada, o su precio regular cuando no hay rebaja). El margen se aplica una sola vez. `poblar.py` conserva su estrategia de margen y usa este mismo costo, no un precio que ya tenga ganancia.
- Solo un precio de referencia real y mayor al costo (`.pvp` o tachado de esa edición) identifica una oferta. Un porcentaje o una recomendación de otro libro no bastan.
- `priceOriginalValue` y `sourcePrice` conservan el costo. `supplierListPrice` conserva la referencia del proveedor. `supplierOfferPrice` vincula el aviso a nuestro precio de venta, ya con margen y terminación comercial.
- Al guardar la oferta se registran `supplierOfferStartedAt` y `supplierOfferExpiresAt`, cinco días después. Lecturas repetidas de la misma combinación de proveedor, costo, referencia y precio final conservan la fecha, incluso si venció. Un cambio comprobado de precio puede iniciar una nueva vigencia.
- Al desaparecer la oferta del proveedor, se limpian esos campos. Al vencer la vigencia, se retiran el aviso de descuento y el contador; no se inventa un incremento automático del precio. El precio del catálogo se actualiza en la siguiente lectura verificada o edición autorizada.
- El porcentaje público compara la referencia con nuestro precio final, no copia el porcentaje del proveedor. Si el margen elimina el ahorro, no se anuncia un descuento. Las promociones navideñas mantienen su validación y sus campos independientes.
- Resultados, detalle y PNG usan la misma comparación. El PNG incluye fecha y hora absolutas de vencimiento en Ciudad de México. Los contadores no consultan Firebase.

Los registros anteriores no tienen una referencia verificada: la incorporarán cuando el scraper vuelva a leerlos. No se hizo una migración masiva ni se fabricaron ofertas para esos registros.

Validación sin cobros ni escrituras reales:

```powershell
.\.venv\Scripts\python.exe -m unittest test_buscalibre_prices test_firestore_catalog test_catalog_pricing test_promotions -q
```

En `store`: `npm run test:payments`, `npm run test:cards` y `npm run build`. La página local `/test-fixtures/buscalibre-offers.html` permite revisar oferta vigente, libro sin oferta y oferta vencida, con los componentes y estilos de la tienda.
