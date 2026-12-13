"""Lógica de autenticación: credenciales y ciclo de vida del refresh token.

Modelo de refresh tokens (rotación con detección de reutilización):

- Cada login abre una *familia*. Cada refresh emite un token nuevo y retira el
  anterior, dejándolo marcado como «ya usado».
- Si llega un token que consta como ya usado, se asume robo: se revoca la familia
  entera, no solo ese token.
- Todo el estado vive en Redis con TTL. Si Redis no responde, se responde 503; nunca
  se acepta un token sin poder comprobar su revocación.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import cast

import httpx
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import maintenance_session, set_organization_context
from app.core.locale import Locale, normalizar_locale
from app.core.redis_client import require_redis
from app.core.security import (
    create_access_token,
    generate_refresh_token,
    hash_password,
    hash_refresh_token,
    verify_password,
)
from app.core.tasks import (
    send_email_change_confirmation,
    send_email_change_warning,
    send_password_reset_email,
    send_verification_email,
)
from app.modules.auth.verification import (
    PROPOSITO_CAMBIO_CORREO,
    PROPOSITO_RECUPERAR_CONTRASENA,
    PROPOSITO_VERIFICACION_CORREO,
    consume_token,
    generate_single_token,
    generate_token,
)
from app.modules.mcp import service as mcp_service
from app.shared.errors import (
    AuthenticationError,
    ConflictError,
    PermissionDeniedError,
    ValidationDomainError,
)
from app.shared.identifiers import new_uuid7

CLAVE_ACTIVO = "refresh:activo:{}"
CLAVE_USADO = "refresh:usado:{}"
CLAVE_FAMILIA = "refresh:familia:{}"
# Índice inverso familia→usuario: sin él, revocar «todas las sesiones de un usuario»
# (cambio de correo, de contraseña, recuperación) obligaría a recorrer Redis entero.
CLAVE_FAMILIAS_USUARIO = "refresh:familias_usuario:{}"

PWNED_PASSWORDS_URL = "https://api.pwnedpasswords.com/range/{prefijo}"

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AuthenticatedUser:
    """Usuario validado durante el login."""

    id: uuid.UUID
    email: str
    first_name: str | None
    last_name: str | None
    is_superadmin: bool
    # Solo lo consume el login (UserSummary): el refresh y el cambio de
    # organización no devuelven usuario al cliente.
    platform_role: str | None = None


@dataclass(frozen=True, slots=True)
class IssuedTokens:
    """Par de tokens emitidos."""

    access_token: str
    refresh_token: str
    expires_in: int


def _ttl_refresh() -> timedelta:
    return timedelta(days=get_settings().refresh_token_ttl_days)


async def authenticate(
    session: AsyncSession,
    *,
    email: str,
    password: str,
) -> tuple[AuthenticatedUser, uuid.UUID | None]:
    """Valida credenciales en toda la instalación y elige la organización activa.

    Sin dominio por organización, el login ya no exige pertenecer a la
    organización de ningún host: valida identidad por correo y contraseña
    globalmente (`app_find_user_for_login`, `SECURITY DEFINER` — sin
    organización todavía, `tenant_users` no dejaría leer la fila por la vía
    normal) y después elige qué organización queda activa: la única si solo
    pertenece a una, la de acceso más reciente si pertenece a varias, o
    ninguna si no pertenece a ninguna (solo le queda el autoservicio de
    creación de organizaciones). El mensaje de error es el mismo tanto si el
    correo no existe como si la contraseña es incorrecta, para no revelar qué
    correos hay.
    """
    fila = (
        await session.execute(
            text(
                "SELECT id, email, first_name, last_name, password_hash, is_active, "
                "is_superadmin, platform_role FROM app_find_user_for_login(:email)"
            ),
            {"email": email},
        )
    ).first()

    credenciales_invalidas = AuthenticationError("Credenciales no válidas.")
    if fila is None:
        # Se verifica igualmente un hash ficticio para no filtrar por tiempo de respuesta.
        verify_password(password, None)
        raise credenciales_invalidas
    if not fila[5] or not verify_password(password, fila[4]):
        raise credenciales_invalidas

    usuario = AuthenticatedUser(
        id=fila[0],
        email=fila[1],
        first_name=fila[2],
        last_name=fila[3],
        is_superadmin=fila[6],
        platform_role=fila[7],
    )

    # `app_user_organizations` exige `app.user_id` ya fijado a quien pregunta
    # (lo comprueba dentro de la propia función): todavía sin organización.
    await set_organization_context(session, None, usuario.id)
    organizaciones = (
        await session.execute(
            text(
                "SELECT organization_id FROM app_user_organizations(:id) "
                # Desempate estable por `organization_id`: si nunca se accedió
                # a ninguna (todo `NULL`), el propio `ORDER BY o.name` interno
                # de la función no está garantizado a través de este `ORDER
                # BY` externo — sin desempate, la organización elegida podría
                # variar entre logins.
                "ORDER BY last_seen_at DESC NULLS LAST, organization_id"
            ),
            {"id": usuario.id},
        )
    ).all()
    organization_id = organizaciones[0][0] if organizaciones else None

    if organization_id is not None:
        # Marca de último acceso **a esta organización**: se escribe aquí y no en
        # el refresh porque mide acceso explícito, no actividad pasiva; y la
        # impersonación no pasa por aquí, así que no la contamina.
        await set_organization_context(session, organization_id, usuario.id)
        await session.execute(
            text(
                "UPDATE organization_members SET last_seen_at = now() "
                "WHERE user_id = :user_id AND organization_id = :org_id"
            ),
            {"user_id": usuario.id, "org_id": organization_id},
        )

    return usuario, organization_id


async def switch_organization(
    session: AsyncSession, *, refresh_token: str, target_organization_id: uuid.UUID
) -> tuple[IssuedTokens, uuid.UUID]:
    """Cambia la organización activa, rotando el refresh token como un refresco normal.

    Comprobado a partir del refresh token, no de los claims del access token:
    éstos pueden estar desactualizados (cuenta desactivada, familia ya
    revocada por un cambio de contraseña) y confiar en ellos convertiría este
    endpoint en una vía para renovar la sesión sin pasar por ninguna
    revocación — exactamente el boquete que `rotate_refresh_token` existe
    para cerrar en cada refresco normal.

    Comprueba pertenencia real a la organización de destino con la misma
    consulta que `app_user_organizations` (`SECURITY DEFINER`, de alcance
    mínimo), **sin ninguna rama especial para superadmin**: si un superadmin
    quiere ver una organización de la que no es miembro, el único camino
    auditado es la impersonación (`admin/impersonation_router.py`), nunca
    este endpoint (red-team S-1 del plan de organización sin dominio). Un
    único mensaje de error tanto si la organización no existe como si existe
    pero no se pertenece a ella, para no permitir enumerarlas (red-team S-2).
    """
    redis = await require_redis()
    huella = hash_refresh_token(refresh_token)
    bruto = await redis.get(CLAVE_ACTIVO.format(huella))
    if bruto is None:
        raise AuthenticationError("La sesión ha caducado. Vuelve a iniciar sesión.")

    datos = json.loads(bruto)
    user_id = uuid.UUID(datos["user_id"])
    familia = str(datos["family"])

    # `app_user_organizations` exige `app.user_id` ya fijado a quien pregunta;
    # `session` llega sin contexto (`SessionDep`), así que se fija aquí.
    await set_organization_context(session, None, user_id)
    pertenece = (
        await session.execute(
            text(
                "SELECT 1 FROM app_user_organizations(:user_id) "
                "WHERE organization_id = :organization_id"
            ),
            {"user_id": user_id, "organization_id": target_organization_id},
        )
    ).first()
    if pertenece is None:
        raise PermissionDeniedError("No perteneces a esta organización.")

    fila = (
        await session.execute(
            text(
                "SELECT id, email, first_name, last_name, is_superadmin "
                "FROM users WHERE id = :id AND is_active"
            ),
            {"id": user_id},
        )
    ).first()
    if fila is None:
        await _revoke_family(familia)
        raise AuthenticationError("El usuario ya no existe o está desactivado.")

    # Mismo criterio que el login: cambiar de organización activa cuenta como
    # acceso explícito a ella.
    await session.execute(
        text(
            "UPDATE organization_members SET last_seen_at = now() "
            "WHERE user_id = :user_id AND organization_id = :org_id"
        ),
        {"user_id": user_id, "org_id": target_organization_id},
    )

    ttl = _ttl_refresh()
    async with redis.pipeline(transaction=True) as tuberia:
        tuberia.delete(CLAVE_ACTIVO.format(huella))
        tuberia.set(CLAVE_USADO.format(huella), familia, ex=ttl)
        await tuberia.execute()

    usuario = AuthenticatedUser(
        id=fila[0], email=fila[1], first_name=fila[2], last_name=fila[3], is_superadmin=fila[4]
    )
    tokens = await issue_tokens(usuario, target_organization_id, family_id=familia)
    return tokens, target_organization_id


async def issue_tokens(
    usuario: AuthenticatedUser,
    organization_id: uuid.UUID | None,
    *,
    family_id: str | None = None,
) -> IssuedTokens:
    """Emite access + refresh y registra el refresh en su familia."""
    settings = get_settings()
    redis = await require_redis()

    familia = family_id or uuid.uuid4().hex
    refresh = generate_refresh_token()
    huella = hash_refresh_token(refresh)
    ttl = _ttl_refresh()

    datos = json.dumps(
        {
            "user_id": str(usuario.id),
            "org_id": str(organization_id) if organization_id else None,
            "family": familia,
        }
    )
    async with redis.pipeline(transaction=True) as tuberia:
        tuberia.set(CLAVE_ACTIVO.format(huella), datos, ex=ttl)
        tuberia.sadd(CLAVE_FAMILIA.format(familia), huella)
        tuberia.expire(CLAVE_FAMILIA.format(familia), ttl)
        tuberia.sadd(CLAVE_FAMILIAS_USUARIO.format(usuario.id), familia)
        tuberia.expire(CLAVE_FAMILIAS_USUARIO.format(usuario.id), ttl)
        await tuberia.execute()

    return IssuedTokens(
        access_token=create_access_token(
            usuario.id, organization_id, is_superadmin=usuario.is_superadmin, family=familia
        ),
        refresh_token=refresh,
        expires_in=settings.access_token_ttl_minutes * 60,
    )


async def _revoke_family(familia: str) -> None:
    """Invalida todos los refresh tokens de una familia."""
    redis = await require_redis()
    clave = CLAVE_FAMILIA.format(familia)
    # El cliente se crea con `decode_responses=True`, así que los valores
    # llegan como `str`; los stubs de redis-py 8 aún no estrechan ese caso
    # con el flag y tipúan `bytes | str`.
    huellas = cast("set[str]", await redis.smembers(clave))
    async with redis.pipeline(transaction=True) as tuberia:
        for huella in huellas:
            tuberia.delete(CLAVE_ACTIVO.format(huella))
            tuberia.delete(CLAVE_USADO.format(huella))
        tuberia.delete(clave)
        await tuberia.execute()


async def revoke_all_families(user_id: uuid.UUID, *, except_family: str | None = None) -> None:
    """Revoca todas las sesiones del usuario, salvo la familia indicada si se pasa.

    Se usa al cambiar la contraseña, confirmar un cambio de correo o completar una
    recuperación: una sesión robada no debe sobrevivir a ninguno de esos tres cambios.
    """
    redis = await require_redis()
    clave = CLAVE_FAMILIAS_USUARIO.format(user_id)
    familias = cast("set[str]", await redis.smembers(clave))
    for familia in familias:
        if familia == except_family:
            continue
        await _revoke_family(familia)

    if except_family and except_family in familias:
        await redis.delete(clave)
        await redis.sadd(clave, except_family)
    else:
        await redis.delete(clave)


async def rotate_refresh_token(
    session: AsyncSession, refresh_token: str
) -> tuple[IssuedTokens, uuid.UUID | None]:
    """Consume un refresh token y emite uno nuevo de la misma familia.

    Devuelve los tokens y la organización activa (`None` si no tiene
    ninguna). Sin dominio por organización, `session` llega sin ningún
    contexto de RLS todavía (`SessionDep`, no `DbDep`): la organización de
    esta sesión concreta la dice el propio payload de Redis del refresh
    token, así que el contexto se fija aquí explícitamente, no por host.
    Esta re-comprobación de pertenencia en cada refresco —no el `Host`— es lo
    que de verdad protege contra un token que sigue vivo tras salir de la
    organización.
    """
    redis = await require_redis()
    huella = hash_refresh_token(refresh_token)

    bruto = await redis.get(CLAVE_ACTIVO.format(huella))
    if bruto is None:
        # ¿Es un token ya rotado? Entonces alguien está reutilizando uno robado.
        familia_usada = await redis.get(CLAVE_USADO.format(huella))
        if familia_usada:
            await _revoke_family(cast("str", familia_usada))
            raise AuthenticationError(
                "Sesión invalidada por reutilización de un token. Vuelve a iniciar sesión."
            )
        raise AuthenticationError("La sesión ha caducado. Vuelve a iniciar sesión.")

    datos = json.loads(bruto)
    user_id = uuid.UUID(datos["user_id"])
    organization_id = uuid.UUID(datos["org_id"]) if datos.get("org_id") else None
    familia = str(datos["family"])

    await set_organization_context(session, organization_id, user_id)

    if organization_id is not None:
        fila = (
            await session.execute(
                text(
                    "SELECT u.id, u.email, u.first_name, u.last_name, u.is_superadmin "
                    "FROM users u "
                    "WHERE u.id = :id AND u.is_active "
                    "  AND EXISTS (SELECT 1 FROM organization_members m "
                    "              WHERE m.user_id = u.id AND m.organization_id = :org_id)"
                ),
                {"id": user_id, "org_id": organization_id},
            )
        ).first()
        if fila is None:
            await _revoke_family(familia)
            raise AuthenticationError("El usuario ya no tiene acceso a esta organización.")
    else:
        # `tenant_users` deja leer la propia fila sin ninguna organización
        # activa (`id = app_current_user()`), ya fijado arriba.
        fila = (
            await session.execute(
                text(
                    "SELECT u.id, u.email, u.first_name, u.last_name, u.is_superadmin "
                    "FROM users u WHERE u.id = :id AND u.is_active"
                ),
                {"id": user_id},
            )
        ).first()
        if fila is None:
            await _revoke_family(familia)
            raise AuthenticationError("El usuario ya no existe o está desactivado.")

    ttl = _ttl_refresh()
    async with redis.pipeline(transaction=True) as tuberia:
        tuberia.delete(CLAVE_ACTIVO.format(huella))
        tuberia.set(CLAVE_USADO.format(huella), familia, ex=ttl)
        await tuberia.execute()

    usuario = AuthenticatedUser(
        id=fila[0], email=fila[1], first_name=fila[2], last_name=fila[3], is_superadmin=fila[4]
    )
    tokens = await issue_tokens(usuario, organization_id, family_id=familia)
    return tokens, organization_id


async def revoke_refresh_token(refresh_token: str) -> None:
    """Cierra la sesión revocando la familia completa del token."""
    redis = await require_redis()
    huella = hash_refresh_token(refresh_token)
    bruto = await redis.get(CLAVE_ACTIVO.format(huella))
    if bruto is not None:
        await _revoke_family(str(json.loads(bruto)["family"]))
        return
    familia_usada = await redis.get(CLAVE_USADO.format(huella))
    if familia_usada:
        await _revoke_family(cast("str", familia_usada))


async def _password_filtrada(password: str) -> bool:
    """Comprueba la contraseña contra HaveIBeenPwned con k-anonymity.

    Solo viaja el prefijo de 5 caracteres del hash SHA-1; la contraseña en claro nunca
    sale del proceso. **Fail-open**: si el servicio no responde, el registro continúa
    y se registra un aviso — no es un control de sesión crítico como el refresh token.
    """
    huella = hashlib.sha1(password.encode("utf-8")).hexdigest().upper()  # noqa: S324
    prefijo, sufijo = huella[:5], huella[5:]
    try:
        async with httpx.AsyncClient(timeout=3.0) as cliente:
            respuesta = await cliente.get(PWNED_PASSWORDS_URL.format(prefijo=prefijo))
            respuesta.raise_for_status()
    except httpx.HTTPError:
        logger.warning("Servicio de contraseñas filtradas no disponible; se continúa (fail-open).")
        return False
    for linea in respuesta.text.splitlines():
        candidato, _, _ = linea.partition(":")
        if candidato == sufijo:
            return True
    return False


async def register_user(
    session: AsyncSession, *, email: str, password: str, locale: Locale
) -> None:
    """Registra una cuenta y encola el correo de verificación.

    Siempre se comporta igual exista o no la cuenta ya: la respuesta al llamador no
    debe permitir averiguar qué correos están registrados. La visibilidad normal de
    `users` bajo RLS exige compartir organización con quien pregunta, algo que no
    existe todavía en el registro; por eso la búsqueda y la creación usan las
    funciones `SECURITY DEFINER` de alcance mínimo `app_find_user_by_email` y
    `app_create_unverified_user`, en vez de exponer la tabla sin contexto.

    El hash de la contraseña se calcula **siempre**, exista ya la cuenta o no: es el
    coste dominante de la petición (Argon2id es deliberadamente lento) y, si solo se
    calculara al crear la cuenta, el tiempo de respuesta delataría por sí mismo si el
    correo ya estaba registrado — el mismo motivo por el que `authenticate()` verifica
    un hash ficticio cuando el usuario no existe.
    """
    if await _password_filtrada(password):
        raise ValidationDomainError(
            "Esta contraseña aparece en filtraciones conocidas. Elige otra."
        )

    password_hash = hash_password(password)

    existente = (
        await session.execute(
            text("SELECT id FROM app_find_user_by_email(:email)"), {"email": email}
        )
    ).first()
    if existente is not None:
        return

    user_id = new_uuid7()
    try:
        await session.execute(
            text("SELECT app_create_unverified_user(:id, :email, :hash, :locale)"),
            {
                "id": user_id,
                "email": email,
                "hash": password_hash,
                "locale": locale,
            },
        )
    except IntegrityError:
        # Condición de carrera con otro registro simultáneo del mismo correo: el
        # `UNIQUE` de la base de datos es la única fuente de verdad. Misma respuesta.
        return

    await enqueue_verification_email(user_id, email, locale=locale)


async def idioma_de_cuenta(user_id: uuid.UUID) -> Locale:
    """Idioma de la cuenta (`users.locale`), para escribirle en él.

    Con la sesión de mantenimiento: quien pide el correo (recuperación,
    reenvío, `superadmin`) no suele tener contexto RLS que le deje leer la fila,
    y las funciones `SECURITY DEFINER` de búsqueda no devuelven el idioma. Solo
    lee esa columna de esa fila. Sin cuenta, el idioma por defecto.
    """
    async with maintenance_session() as session:
        valor = await session.scalar(
            text("SELECT locale FROM users WHERE id = :id"), {"id": user_id}
        )
    return normalizar_locale(valor)


async def verify_email(session: AsyncSession, *, token: str) -> uuid.UUID:
    """Verifica un token, marca el correo como verificado y devuelve el `user_id`.

    El llamador usa el id para emitir el token puente sin organización (fase 2:
    autoservicio de creación de organizaciones).
    """
    bruto = await consume_token(PROPOSITO_VERIFICACION_CORREO, token)
    if bruto is None:
        raise ValidationDomainError("El enlace de verificación no es válido o ha caducado.")
    user_id = uuid.UUID(bruto)
    await session.execute(text("SELECT app_verify_user_email(:id)"), {"id": user_id})
    return user_id


async def resend_verification(session: AsyncSession, *, email: str) -> None:
    """Reencola el correo de verificación si la cuenta existe y no está verificada.

    Misma respuesta siempre, se cumpla o no la condición: no revela qué correos
    existen ni cuáles ya están verificados.
    """
    fila = (
        await session.execute(
            text("SELECT id, email_verified_at FROM app_find_user_by_email(:email)"),
            {"email": email},
        )
    ).first()
    if fila is not None and fila[1] is None:
        await enqueue_verification_email(fila[0], email)


async def enqueue_verification_email(
    user_id: uuid.UUID, email: str, *, locale: Locale | None = None
) -> None:
    """Genera un enlace de verificación nuevo y encola su envío.

    Sin comprobaciones propias: quien llama ya sabe que la cuenta existe y no
    está verificada (registro, reenvío público, banner del propio usuario o
    `/admin/usuarios`). Cada enlace nuevo anula el anterior: solo sirve el del
    último correo recibido.

    `locale` solo hace falta en el registro, cuando la cuenta aún no se ha
    confirmado en la base de datos; el resto lo lee de la cuenta.
    """
    idioma = locale or await idioma_de_cuenta(user_id)
    token = await generate_single_token(PROPOSITO_VERIFICACION_CORREO, str(user_id), str(user_id))
    await send_verification_email.kiq(email, token, locale=idioma)


async def verification_status(
    session: AsyncSession, *, user_id: uuid.UUID
) -> tuple[str, bool] | None:
    """`(email, verificado)` de la persona, o `None` si no existe o está desactivada.

    Usa `app_find_user_by_id` (`SECURITY DEFINER`) igual que
    `require_verified_user`: una cuenta sin verificar casi nunca tiene
    organización activa, así que no hay contexto RLS desde el que leer `users`.
    """
    fila = (
        await session.execute(
            text("SELECT email, email_verified_at, is_active FROM app_find_user_by_id(:id)"),
            {"id": user_id},
        )
    ).first()
    if fila is None or not fila[2]:
        return None
    return fila[0], fila[1] is not None


async def change_email_request(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    current_email: str,
    new_email: str,
    password: str,
) -> None:
    """Solicita un cambio de correo: exige la contraseña actual y avisa al correo viejo.

    El cambio no se aplica todavía — solo tras confirmar con el token que llega al
    correo **nuevo**. Un 409 genérico si el correo ya está en uso, sin distinguir si es
    de una cuenta verificada o no, por el mismo motivo anti-enumeración que el registro.
    El aviso al correo actual se envía ya en este momento, no al confirmar: con una
    sesión robada, el dueño legítimo tiene que enterarse antes de que sea tarde.
    """
    fila = (
        await session.execute(
            text("SELECT password_hash FROM users WHERE id = :id"), {"id": user_id}
        )
    ).first()
    if fila is None or not verify_password(password, fila[0]):
        raise AuthenticationError("La contraseña actual no es correcta.")

    nuevo = new_email.strip().lower()
    if nuevo == current_email.strip().lower():
        raise ValidationDomainError("El correo nuevo es igual al actual.")

    en_uso = (
        await session.execute(
            text("SELECT id FROM app_find_user_by_email(:email)"), {"email": nuevo}
        )
    ).first()
    if en_uso is not None:
        raise ConflictError("Ese correo ya está en uso.")

    token = await generate_token(PROPOSITO_CAMBIO_CORREO, f"{user_id}:{nuevo}")
    idioma = await idioma_de_cuenta(user_id)
    await send_email_change_warning.kiq(current_email, nuevo, locale=idioma)
    await send_email_change_confirmation.kiq(nuevo, token, locale=idioma)


async def change_email_confirm(session: AsyncSession, *, token: str) -> uuid.UUID:
    """Confirma un cambio de correo pendiente y revoca las demás sesiones.

    Vuelve a comprobar la disponibilidad del correo nuevo: pudo haberlo tomado otra
    cuenta en las 24 horas de validez del token.
    """
    bruto = await consume_token(PROPOSITO_CAMBIO_CORREO, token)
    if bruto is None:
        raise ValidationDomainError("El enlace de cambio de correo no es válido o ha caducado.")
    id_bruto, _, nuevo_correo = bruto.partition(":")
    user_id = uuid.UUID(id_bruto)

    en_uso = (
        await session.execute(
            text("SELECT id FROM app_find_user_by_email(:email)"), {"email": nuevo_correo}
        )
    ).first()
    if en_uso is not None and en_uso[0] != user_id:
        raise ConflictError("Ese correo ya está en uso.")

    # Quien confirma no tiene por qué llevar una sesión con contexto de organización
    # (`app_current_user()` vacío): igual que `app_verify_user_email`, hace falta una
    # función `SECURITY DEFINER` de alcance mínimo en vez de un UPDATE bajo RLS normal.
    try:
        await session.execute(
            text("SELECT app_change_user_email(:id, :email)"),
            {"id": user_id, "email": nuevo_correo},
        )
    except IntegrityError as exc:
        # La comprobación de arriba no cierra la carrera: otra confirmación pudo
        # tomar el mismo correo entre el `SELECT` y este `UPDATE`. El `UNIQUE` de
        # `users.email` es la única fuente de verdad ante esa carrera estrecha.
        raise ConflictError("Ese correo ya está en uso.") from exc
    await revoke_all_families(user_id)
    # Igual que las sesiones web: las conexiones MCP de la persona dejan de valer.
    await mcp_service.revocar_todas_de_persona(session, user_id)
    return user_id


async def change_password(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    current_password: str,
    new_password: str,
    keep_family: str | None,
) -> None:
    """Cambia la contraseña. Exige la actual y revoca las demás sesiones."""
    fila = (
        await session.execute(
            text("SELECT password_hash FROM users WHERE id = :id"), {"id": user_id}
        )
    ).first()
    if fila is None or not verify_password(current_password, fila[0]):
        raise AuthenticationError("La contraseña actual no es correcta.")
    if await _password_filtrada(new_password):
        raise ValidationDomainError(
            "Esta contraseña aparece en filtraciones conocidas. Elige otra."
        )

    await session.execute(
        text("UPDATE users SET password_hash = :hash WHERE id = :id"),
        {"hash": hash_password(new_password), "id": user_id},
    )
    await revoke_all_families(user_id, except_family=keep_family)
    # Igual que las sesiones web: las conexiones MCP de la persona dejan de valer.
    await mcp_service.revocar_todas_de_persona(session, user_id)


async def forgot_password(session: AsyncSession, *, email: str) -> None:
    """Encola el correo de recuperación si la cuenta existe. Respuesta anti-enumeración."""
    fila = (
        await session.execute(
            text("SELECT id FROM app_find_user_by_email(:email)"), {"email": email}
        )
    ).first()
    if fila is not None:
        token = await generate_token(PROPOSITO_RECUPERAR_CONTRASENA, str(fila[0]))
        await send_password_reset_email.kiq(email, token, locale=await idioma_de_cuenta(fila[0]))


async def reset_password(session: AsyncSession, *, token: str, new_password: str) -> None:
    """Consume el token de recuperación, aplica la contraseña y revoca las sesiones.

    Fija `email_verified_at` si estaba nulo: un miembro invitado (fase 4) se crea sin
    contraseña y nunca pasa por `/auth/register`, así que recibir y usar este enlace en
    su bandeja prueba la propiedad del correo igual que `verify-email`.
    """
    bruto = await consume_token(PROPOSITO_RECUPERAR_CONTRASENA, token)
    if bruto is None:
        raise ValidationDomainError("El enlace de recuperación no es válido o ha caducado.")
    user_id = uuid.UUID(bruto)

    if await _password_filtrada(new_password):
        raise ValidationDomainError(
            "Esta contraseña aparece en filtraciones conocidas. Elige otra."
        )

    # Igual que en `change_email_confirm`: quien recupera no lleva sesión, así que el
    # UPDATE necesita la función `SECURITY DEFINER`, no RLS normal.
    await session.execute(
        text("SELECT app_set_user_password(:id, :hash)"),
        {"id": user_id, "hash": hash_password(new_password)},
    )
    await session.execute(text("SELECT app_verify_user_email(:id)"), {"id": user_id})
    await revoke_all_families(user_id)
    # Igual que las sesiones web: las conexiones MCP de la persona dejan de valer.
    await mcp_service.revocar_todas_de_persona(session, user_id)
