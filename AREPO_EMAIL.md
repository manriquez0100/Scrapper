# Avisos de Meta a AREPO por correo

El escáner local detecta un mensaje nuevo en Messenger y guarda un aviso en
`meta_monitor.json`. El aviso contiene el ID y nombre del cliente, enlace del
chat y los últimos diez mensajes. El correo se envía una vez por ID de mensaje.
La importación del historial antiguo no envía correos. Si SMTP falla, el aviso
queda pendiente y se reintenta cada minuto mientras el backend esté encendido.

En `Scrapper/.env`, configura los siguientes valores. No compartas este archivo
ni subas la contraseña a Git.

```dotenv
AREPO_EMAIL_ENABLED=true
AREPO_EMAIL_TO=correo-que-AREPO-revisa@ejemplo.com
AREPO_EMAIL_FROM=tu-correo@ejemplo.com
AREPO_SMTP_HOST=smtp.tu-proveedor.com
AREPO_SMTP_PORT=587
AREPO_SMTP_SECURITY=starttls
AREPO_SMTP_USER=tu-correo@ejemplo.com
AREPO_SMTP_PASSWORD=contraseña-de-aplicación-o-token-smtp
```

Si tu proveedor usa SMTP con SSL directo, configura `AREPO_SMTP_SECURITY=ssl`
y su puerto correspondiente. Usa una contraseña de aplicación cuando tu
proveedor la exija. El correo se manda desde tu cuenta a la dirección que
AREPO pueda vigilar. Este paso prepara el disparador por correo. AREPO también
debe tener acceso a esa bandeja y una automatización que lea el aviso, abra el
enlace y procese el chat. El correo por sí mismo no envía una respuesta al cliente.

En el panel **Escáner de Meta** puedes guardar los clientes por lote y el
intervalo en minutos. Los valores iniciales son 12 clientes y 5 minutos.
Se guardan en `meta_monitor.json` y se aplican al lector activo. El escáner
revisa novedades mientras el backend y la sesión de Meta estén funcionando.
