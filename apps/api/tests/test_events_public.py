"""Endpoints públicos de eventos, sesiones y ponentes (fase 4 del PRD)."""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient

from app.core.database import SessionMaintenance
from app.core.ratelimit import PUBLICO_POR_IP
from app.modules.events import repository
from app.modules.registrations.models import EventRegistration
from tests.conftest import OrganizacionDePrueba, crear_miembro, iniciar_sesion, iniciar_sesion_con
from tests.payments_test_helpers import (
    _crear_publicar_evento_de_pago,
    _crear_tipo,
    _preparar_evento_de_pago,
)

PUBLIC_EVENTS = "/api/v1/public/events"
EVENTOS_DE_ACME = "/api/v1/public/organizations/acme/events"
EVENTOS_DE_RIVAL = "/api/v1/public/organizations/rival/events"
PUBLIC_SPEAKERS = "/api/v1/public/speakers"
EVENTS = "/api/v1/events"

AHORA = datetime.now(UTC).replace(microsecond=0)


def _payload_evento(slug: str, **overrides: object) -> dict:
    payload = {
        "slug": slug,
        "title": f"Evento {slug}",
        "starts_at": AHORA.isoformat(),
        "ends_at": (AHORA + timedelta(days=2)).isoformat(),
        "location_mode": "in_person",
    }
    payload.update(overrides)
    return payload


async def _crear_evento(
    cliente: AsyncClient, cabeceras: dict[str, str], **overrides: object
) -> dict:
    slug = overrides.pop("slug", "iawic-2026")
    respuesta = await cliente.post(
        EVENTS, headers=cabeceras, json=_payload_evento(slug, **overrides)
    )
    assert respuesta.status_code == 201, respuesta.text
    return respuesta.json()


async def _publicar(
    cliente: AsyncClient, cabeceras: dict[str, str], event_id: str, *, visibility: str = "public"
) -> None:
    respuesta = await cliente.patch(
        f"{EVENTS}/{event_id}",
        headers=cabeceras,
        json={"status": "published", "visibility": visibility},
    )
    assert respuesta.status_code == 200, respuesta.text


async def test_el_listado_publico_solo_incluye_published_public(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    _, cabeceras = await iniciar_sesion(cliente, organizacion)
    borrador = await _crear_evento(cliente, cabeceras, slug="borrador")
    oculto = await _crear_evento(cliente, cabeceras, slug="oculto")
    await _publicar(cliente, cabeceras, oculto["id"], visibility="hidden")
    publico = await _crear_evento(cliente, cabeceras, slug="publico")
    await _publicar(cliente, cabeceras, publico["id"], visibility="public")

    listado = await cliente.get(PUBLIC_EVENTS)
    assert listado.status_code == 200
    slugs = [e["slug"] for e in listado.json()]
    assert slugs == ["publico"]
    assert borrador["slug"] not in slugs


async def test_el_listado_publico_global_oculta_los_eventos_ya_terminados(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    _, cabeceras = await iniciar_sesion(cliente, organizacion)
    # La pestaña de la página de organización exige la página pública activa.
    activar = await cliente.patch(
        "/api/v1/organizations/me",
        headers=cabeceras,
        json={"public_page_enabled": True},
    )
    assert activar.status_code == 200, activar.text

    futuro = await _crear_evento(cliente, cabeceras, slug="futuro")
    await _publicar(cliente, cabeceras, futuro["id"])
    pasado = await _crear_evento(
        cliente,
        cabeceras,
        slug="pasado",
        starts_at=(AHORA - timedelta(days=10)).isoformat(),
        ends_at=(AHORA - timedelta(days=9)).isoformat(),
    )
    await _publicar(cliente, cabeceras, pasado["id"])

    listado = await cliente.get(PUBLIC_EVENTS)
    assert listado.status_code == 200
    assert [e["slug"] for e in listado.json()] == ["futuro"]

    # El pasado no desaparece del todo: la página de organización tiene su
    # pestaña propia, y ahí sigue.
    pestana_pasada = await cliente.get(f"{EVENTOS_DE_ACME}?when=past")
    assert pestana_pasada.status_code == 200
    assert "pasado" in [e["slug"] for e in pestana_pasada.json()["items"]]


async def test_el_listado_publico_resuelve_la_portada_de_biblioteca_de_varias_organizaciones(
    cliente: AsyncClient,
    organizacion: OrganizacionDePrueba,
    otra_organizacion: OrganizacionDePrueba,
) -> None:
    """Regresión: `list_public_events_across_organizations` fija el contexto
    RLS organización a organización dentro de un bucle; resolver la portada
    de biblioteca DESPUÉS de que el bucle termine la resolvía con el
    contexto de la ÚLTIMA organización, y la portada de cualquier evento de
    otra organización salía `null` en silencio (`Media` tiene `FORCE ROW
    LEVEL SECURITY`)."""
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )

    async def _publicar_con_portada_de_biblioteca(org: OrganizacionDePrueba, slug: str) -> None:
        _, cabeceras = await iniciar_sesion(cliente, org)
        evento = await _crear_evento(cliente, cabeceras, slug=slug)
        subido = await cliente.post(
            "/api/v1/organizations/me/media",
            headers=cabeceras,
            data={"kind": "events"},
            files={"fichero": (f"{slug}.png", png, "image/png")},
        )
        assert subido.status_code == 200, subido.text
        asignada = await cliente.put(
            f"{EVENTS}/{evento['id']}/cover",
            headers=cabeceras,
            json={"media_id": subido.json()["id"]},
        )
        assert asignada.status_code == 200, asignada.text
        await _publicar(cliente, cabeceras, evento["id"])

    await _publicar_con_portada_de_biblioteca(organizacion, "portada-org-a")
    await _publicar_con_portada_de_biblioteca(otra_organizacion, "portada-org-b")

    listado = await cliente.get(PUBLIC_EVENTS)
    assert listado.status_code == 200, listado.text
    portadas = {e["slug"]: e["cover_url"] for e in listado.json()}
    assert portadas["portada-org-a"] is not None
    assert portadas["portada-org-b"] is not None


async def test_el_listado_y_el_detalle_incluyen_el_precio_desde_del_tipo_mas_barato(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, cabeceras = await iniciar_sesion(cliente, organizacion)

    gratis = await _crear_evento(cliente, cabeceras, slug="precio-gratis")
    await _publicar(cliente, cabeceras, gratis["id"])

    # `_preparar_evento_de_pago` publica con un tipo «General» a 1000 céntimos
    # (exige al menos uno vigente para publicar un evento `paid`); se añade
    # aquí un segundo tipo más barato para comprobar que gana el más barato.
    de_pago, tipo_general = await _preparar_evento_de_pago(
        cliente, organizacion, monkeypatch, "precio-pago"
    )
    await _crear_tipo(cliente, cabeceras, de_pago["id"], name="Early bird", price_cents=750)

    # A partir de aquí no se reusa `_preparar_evento_de_pago`: conecta una
    # cuenta Stripe nueva y la organización solo puede tener una activa a la
    # vez (índice único parcial en `organization_stripe_accounts`). La cuenta
    # que ya conectó la primera llamada sirve igual para el resto.
    de_pago_sin_tipos = await _crear_publicar_evento_de_pago(
        cliente, cabeceras, organizacion, "precio-pago-sin-tipos"
    )
    listado_tipos = await cliente.get(
        f"{EVENTS}/{de_pago_sin_tipos['id']}/ticket-types", headers=cabeceras
    )
    assert listado_tipos.status_code == 200, listado_tipos.text
    tipo_desactivado = listado_tipos.json()[0]
    desactivacion = await cliente.patch(
        f"{EVENTS}/{de_pago_sin_tipos['id']}/ticket-types/{tipo_desactivado['id']}",
        headers=cabeceras,
        json={"is_active": False},
    )
    assert desactivacion.status_code == 200, desactivacion.text

    # Un solo tipo de entrada: precio único, sin «Desde».
    await _crear_publicar_evento_de_pago(cliente, cabeceras, organizacion, "precio-pago-unico")

    # Dos tipos de entrada al mismo precio: sigue siendo un precio único, la
    # variación real es lo que dispara «Desde», no el número de tipos.
    de_pago_mismo_precio = await _crear_publicar_evento_de_pago(
        cliente, cabeceras, organizacion, "precio-pago-mismo-precio"
    )
    await _crear_tipo(
        cliente, cabeceras, de_pago_mismo_precio["id"], name="Estudiante", price_cents=1000
    )

    listado = await cliente.get(PUBLIC_EVENTS)
    assert listado.status_code == 200
    por_slug = {evento["slug"]: evento for evento in listado.json()}
    assert por_slug["precio-gratis"]["price_from_cents"] is None
    assert por_slug["precio-pago-sin-tipos"]["price_from_cents"] is None
    assert por_slug["precio-pago"]["price_from_cents"] == 750
    assert por_slug["precio-pago"]["price_currency"] == "eur"
    assert por_slug["precio-pago"]["price_multiple"] is True
    assert por_slug["precio-pago-unico"]["price_from_cents"] == 1000
    assert por_slug["precio-pago-unico"]["price_multiple"] is False
    assert por_slug["precio-pago-mismo-precio"]["price_from_cents"] == 1000
    assert por_slug["precio-pago-mismo-precio"]["price_multiple"] is False

    detalle = await cliente.get(f"{EVENTOS_DE_ACME}/precio-pago")
    assert detalle.status_code == 200
    assert detalle.json()["price_from_cents"] == 750
    assert detalle.json()["price_currency"] == "eur"
    assert detalle.json()["price_multiple"] is True

    detalle_unico = await cliente.get(f"{EVENTOS_DE_ACME}/precio-pago-unico")
    assert detalle_unico.status_code == 200
    assert detalle_unico.json()["price_multiple"] is False


async def test_el_detalle_de_un_evento_no_publico_da_404_uniforme(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    _, cabeceras = await iniciar_sesion(cliente, organizacion)

    await _crear_evento(cliente, cabeceras, slug="en-borrador")
    oculto = await _crear_evento(cliente, cabeceras, slug="oculto-2")
    await _publicar(cliente, cabeceras, oculto["id"], visibility="hidden")
    privado = await _crear_evento(cliente, cabeceras, slug="privado-2")
    await _publicar(cliente, cabeceras, privado["id"], visibility="private")

    for slug in ("en-borrador", "privado-2", "no-existe"):
        respuesta = await cliente.get(f"{EVENTOS_DE_ACME}/{slug}")
        assert respuesta.status_code == 404
        assert respuesta.json()["detail"] == "El evento no existe."
    # «Solo con enlace»: se abre por su URL, aunque no salga en ningún listado.
    solo_con_enlace = await cliente.get(f"{EVENTOS_DE_ACME}/oculto-2")
    assert solo_con_enlace.status_code == 200
    assert solo_con_enlace.json()["visibility"] == "hidden"


async def test_la_resolucion_publica_por_evento_no_filtra_datos_de_otra_organizacion(
    cliente: AsyncClient,
    organizacion: OrganizacionDePrueba,
    otra_organizacion: OrganizacionDePrueba,
) -> None:
    """Fase 5 del plan de organización sin dominio, requisito de seguridad
    dedicado: la función `SECURITY DEFINER` que resuelve el evento público por
    slug (fase 2) nunca devuelve datos de un evento no publicable, con casos
    de dos organizaciones distintas, cada una con su propio evento no
    publicable."""
    _, cabeceras_a = await iniciar_sesion(cliente, organizacion)
    _, cabeceras_b = await iniciar_sesion(cliente, otra_organizacion)

    borrador_a = await _crear_evento(cliente, cabeceras_a, slug="borrador-org-a")
    oculto_b = await _crear_evento(cliente, cabeceras_b, slug="oculto-org-b")
    await _publicar(cliente, cabeceras_b, oculto_b["id"], visibility="private")

    for base, slug in (
        (EVENTOS_DE_ACME, "borrador-org-a"),
        (EVENTOS_DE_RIVAL, "oculto-org-b"),
    ):
        respuesta = await cliente.get(f"{base}/{slug}")
        assert respuesta.status_code == 404
        assert respuesta.json()["detail"] == "El evento no existe."

    # Publicar el de la organización A no afecta ni revela nada de la B.
    await _publicar(cliente, cabeceras_a, borrador_a["id"])
    publico = await cliente.get(f"{EVENTOS_DE_ACME}/borrador-org-a")
    assert publico.status_code == 200
    assert publico.json()["title"] == borrador_a["title"]

    sigue_oculto = await cliente.get(f"{EVENTOS_DE_RIVAL}/oculto-org-b")
    assert sigue_oculto.status_code == 404
    assert sigue_oculto.json()["detail"] == "El evento no existe."

    # Ausencia real de datos cruzados, no solo un 404: cada organización
    # publica un evento con su propia sede, y el detalle de una nunca
    # menciona la sede de la otra (si la función `SECURITY DEFINER` filtrase
    # por el `id` equivocado, aquí se filtraría un nombre de sede ajeno).
    from unittest.mock import AsyncMock, patch

    with patch(
        "app.modules.events.geocoding.geocode_address",
        new=AsyncMock(return_value=(39.4699, -0.3763)),
    ):
        sede_a = (
            await cliente.post(
                f"{EVENTS}/{borrador_a['id']}/venues",
                headers=cabeceras_a,
                json={"name": "Sede exclusiva de la organización A", "address": "Valencia"},
            )
        ).json()
        evento_b_publico = await _crear_evento(cliente, cabeceras_b, slug="publico-org-b")
        sede_b = (
            await cliente.post(
                f"{EVENTS}/{evento_b_publico['id']}/venues",
                headers=cabeceras_b,
                json={"name": "Sede exclusiva de la organización B", "address": "Bilbao"},
            )
        ).json()
    await _publicar(cliente, cabeceras_b, evento_b_publico["id"])

    detalle_a = (await cliente.get(f"{EVENTOS_DE_ACME}/borrador-org-a")).json()
    nombres_de_sede_en_a = {sede["name"] for sede in detalle_a["venues"]}
    assert sede_a["name"] in nombres_de_sede_en_a
    assert sede_b["name"] not in nombres_de_sede_en_a

    detalle_b = (await cliente.get(f"{EVENTOS_DE_RIVAL}/publico-org-b")).json()
    nombres_de_sede_en_b = {sede["name"] for sede in detalle_b["venues"]}
    assert sede_b["name"] in nombres_de_sede_en_b
    assert sede_a["name"] not in nombres_de_sede_en_b


async def test_el_detalle_incluye_agenda_y_participantes_sin_correo(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    _, cabeceras = await iniciar_sesion(cliente, organizacion)
    ponente = await crear_miembro(organizacion, "speaker")
    evento = await _crear_evento(cliente, cabeceras, slug="con-agenda")
    sesion = (
        await cliente.post(
            f"{EVENTS}/{evento['id']}/sessions",
            headers=cabeceras,
            json={
                "session_type": "talk",
                "title": "Charla estrella",
                "starts_at": (AHORA + timedelta(hours=1)).isoformat(),
                "ends_at": (AHORA + timedelta(hours=2)).isoformat(),
            },
        )
    ).json()
    miembro_evento = (
        await cliente.post(
            f"{EVENTS}/{evento['id']}/members",
            headers=cabeceras,
            json={"organization_member_id": str(ponente.member_id)},
        )
    ).json()
    await cliente.put(
        f"{EVENTS}/{evento['id']}/sessions/{sesion['id']}/participants",
        headers=cabeceras,
        json={
            "expected_updated_at": sesion["updated_at"],
            "participants": [{"event_member_id": miembro_evento["id"], "role_key": "speaker"}],
        },
    )
    await _publicar(cliente, cabeceras, evento["id"])

    detalle = await cliente.get(f"{EVENTOS_DE_ACME}/con-agenda")
    assert detalle.status_code == 200
    cuerpo = detalle.json()
    assert len(cuerpo["sessions"]) == 1
    participante = cuerpo["sessions"][0]["participants"][0]
    assert participante["role_key"] == "speaker"
    assert participante["public_slug"] is None
    assert "email" not in participante


async def test_una_sesion_de_evento_no_publicado_da_404_aunque_se_conozca_el_id(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    _, cabeceras = await iniciar_sesion(cliente, organizacion)
    evento = await _crear_evento(cliente, cabeceras, slug="sin-publicar")
    sesion = (
        await cliente.post(
            f"{EVENTS}/{evento['id']}/sessions",
            headers=cabeceras,
            json={
                "session_type": "talk",
                "title": "Charla oculta",
                "starts_at": (AHORA + timedelta(hours=1)).isoformat(),
                "ends_at": (AHORA + timedelta(hours=2)).isoformat(),
            },
        )
    ).json()

    respuesta = await cliente.get(f"{EVENTOS_DE_ACME}/sin-publicar/sessions/{sesion['id']}")
    assert respuesta.status_code == 404


async def test_una_sesion_publicada_se_ve_anidada_bajo_su_evento(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    _, cabeceras = await iniciar_sesion(cliente, organizacion)
    evento = await _crear_evento(cliente, cabeceras, slug="con-sesion-publica")
    sesion = (
        await cliente.post(
            f"{EVENTS}/{evento['id']}/sessions",
            headers=cabeceras,
            json={
                "session_type": "talk",
                "title": "Charla visible",
                "starts_at": (AHORA + timedelta(hours=1)).isoformat(),
                "ends_at": (AHORA + timedelta(hours=2)).isoformat(),
            },
        )
    ).json()
    await _publicar(cliente, cabeceras, evento["id"])

    respuesta = await cliente.get(f"{EVENTOS_DE_ACME}/con-sesion-publica/sessions/{sesion['id']}")
    assert respuesta.status_code == 200
    cuerpo = respuesta.json()
    assert cuerpo["event_slug"] == "con-sesion-publica"
    assert cuerpo["title"] == "Charla visible"


async def test_un_ponente_sin_perfil_publico_da_404(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    respuesta = await cliente.get(f"{PUBLIC_SPEAKERS}/no-existe")
    assert respuesta.status_code == 404


async def test_el_perfil_publico_de_un_ponente_expone_la_lista_blanca_y_el_historial(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    _, cabeceras_admin = await iniciar_sesion(cliente, organizacion)
    ponente = await crear_miembro(organizacion, "speaker")

    _, cabeceras_ponente = await iniciar_sesion_con(
        cliente, organizacion, ponente.email, ponente.password
    )
    await cliente.patch(
        "/api/v1/users/me/public-profile",
        headers=cabeceras_ponente,
        json={
            "public_slug": "la-gran-ponente",
            "source_organization_member_id": str(ponente.member_id),
        },
    )

    evento = await _crear_evento(cliente, cabeceras_admin, slug="con-ponente-publico")
    sesion = (
        await cliente.post(
            f"{EVENTS}/{evento['id']}/sessions",
            headers=cabeceras_admin,
            json={
                "session_type": "talk",
                "title": "Su charla",
                "starts_at": (AHORA + timedelta(hours=1)).isoformat(),
                "ends_at": (AHORA + timedelta(hours=2)).isoformat(),
            },
        )
    ).json()
    miembro_evento = (
        await cliente.post(
            f"{EVENTS}/{evento['id']}/members",
            headers=cabeceras_admin,
            json={"organization_member_id": str(ponente.member_id)},
        )
    ).json()
    await cliente.put(
        f"{EVENTS}/{evento['id']}/sessions/{sesion['id']}/participants",
        headers=cabeceras_admin,
        json={
            "expected_updated_at": sesion["updated_at"],
            "participants": [{"event_member_id": miembro_evento["id"], "role_key": "speaker"}],
        },
    )
    await _publicar(cliente, cabeceras_admin, evento["id"])

    perfil = await cliente.get(f"{PUBLIC_SPEAKERS}/la-gran-ponente")
    assert perfil.status_code == 200
    cuerpo = perfil.json()
    assert cuerpo["public_slug"] == "la-gran-ponente"
    assert set(cuerpo["fields"].keys()) <= {
        "bio",
        "titular",
        "empresa",
        "curriculum",
        "web",
        "contacto",
    }
    assert len(cuerpo["history"]) == 1
    assert cuerpo["history"][0]["event_slug"] == "con-ponente-publico"

    # La agenda pública del evento enlaza al perfil recién activado.
    detalle = await cliente.get(f"{EVENTOS_DE_ACME}/con-ponente-publico")
    assert detalle.json()["sessions"][0]["participants"][0]["public_slug"] == "la-gran-ponente"


async def test_el_listado_publico_incluye_eventos_de_toda_la_instalacion(
    cliente: AsyncClient,
    organizacion: OrganizacionDePrueba,
    otra_organizacion: OrganizacionDePrueba,
) -> None:
    """Fase 6 (cierre) del plan de organización sin dominio: el listado
    público deja de resolver por host (ya no hay ningún host que lo haga) y
    pasa a devolver los eventos publicables de TODA la instalación, no de una
    única organización — mismo criterio que ya regía el detalle desde la
    fase 2 (resuelto por el propio evento, nunca por host)."""
    _, cabeceras_a = await iniciar_sesion(cliente, organizacion)
    evento_a = await _crear_evento(cliente, cabeceras_a, slug="evento-de-acme")
    await _publicar(cliente, cabeceras_a, evento_a["id"])

    _, cabeceras_b = await iniciar_sesion(cliente, otra_organizacion)
    evento_b = await _crear_evento(cliente, cabeceras_b, slug="evento-de-rival")
    await _publicar(cliente, cabeceras_b, evento_b["id"])

    listado = await cliente.get(PUBLIC_EVENTS)
    slugs = {evento["slug"] for evento in listado.json()}
    assert slugs == {"evento-de-acme", "evento-de-rival"}

    detalle = await cliente.get(f"{EVENTOS_DE_ACME}/evento-de-acme")
    assert detalle.status_code == 200, detalle.text
    assert detalle.json()["slug"] == "evento-de-acme"


async def _crear_inscripcion(
    organization_id: uuid.UUID, event_id: uuid.UUID, email: str, **overrides: object
) -> None:
    """Inserta una inscripción directamente en base de datos, saltándose el
    formulario público: los tests de `reserved_count` necesitan estados
    (`pending_payment` con ventana concreta, promoción de lista de espera con
    ventana concreta) que el flujo público no permite fijar a voluntad."""
    async with SessionMaintenance() as session:
        session.add(
            EventRegistration(
                organization_id=organization_id,
                event_id=event_id,
                email=email,
                full_name="Persona de prueba",
                status=overrides.pop("status", "confirmed"),
                **overrides,
            )
        )
        await session.commit()


async def _contar_reservadas(organization_id: uuid.UUID) -> dict[str, int]:
    """`reserved_count` de cada evento publicado de la organización, por slug —
    ejecuta `public_events_with_confirmed_count_query` directamente contra la
    base de datos, igual que hace `list_public_events`."""
    async with SessionMaintenance() as session:
        consulta = repository.public_events_with_confirmed_count_query(organization_id)
        filas = (await session.execute(consulta)).all()
        return {evento.slug: reservadas for evento, reservadas in filas}


async def test_reserved_count_es_cero_sin_inscripciones(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    _, cabeceras = await iniciar_sesion(cliente, organizacion)
    evento = await _crear_evento(cliente, cabeceras, slug="sin-inscripciones")
    await _publicar(cliente, cabeceras, evento["id"])

    conteos = await _contar_reservadas(organizacion.id)
    assert conteos["sin-inscripciones"] == 0


async def test_reserved_count_solo_cuenta_los_estados_que_ocupan_aforo(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    _, cabeceras = await iniciar_sesion(cliente, organizacion)
    evento = await _crear_evento(cliente, cabeceras, slug="varios-estados")
    await _publicar(cliente, cabeceras, evento["id"])
    event_id = uuid.UUID(evento["id"])
    organization_id = organizacion.id

    await _crear_inscripcion(
        organization_id, event_id, "confirmada@example.com", status="confirmed"
    )
    await _crear_inscripcion(
        organization_id,
        event_id,
        "pendiente-verificacion@example.com",
        status="pending_verification",
    )
    await _crear_inscripcion(organization_id, event_id, "rechazada@example.com", status="rejected")
    await _crear_inscripcion(organization_id, event_id, "cancelada@example.com", status="cancelled")
    await _crear_inscripcion(
        organization_id,
        event_id,
        "pago-caducado@example.com",
        status="pending_payment",
        payment_expires_at=AHORA - timedelta(minutes=5),
    )

    conteos = await _contar_reservadas(organizacion.id)
    assert conteos["varios-estados"] == 1


async def test_reserved_count_incluye_pending_payment_dentro_de_ventana(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    _, cabeceras = await iniciar_sesion(cliente, organizacion)
    evento = await _crear_evento(cliente, cabeceras, slug="pago-en-curso")
    await _publicar(cliente, cabeceras, evento["id"])
    event_id = uuid.UUID(evento["id"])

    # No usa la constante `AHORA` (congelada al importar el módulo): la suite
    # completa tarda más de 10 minutos, y un margen fijo desde la importación
    # puede quedar ya caducado frente al `func.now()` de la base de datos
    # cuando este test se ejecuta tarde en la colección.
    await _crear_inscripcion(
        organizacion.id,
        event_id,
        "comprando@example.com",
        status="pending_payment",
        payment_expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )

    conteos = await _contar_reservadas(organizacion.id)
    assert conteos["pago-en-curso"] == 1


async def test_reserved_count_incluye_promocion_de_lista_de_espera_dentro_de_ventana(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    _, cabeceras = await iniciar_sesion(cliente, organizacion)
    evento = await _crear_evento(cliente, cabeceras, slug="promocion-lista-espera")
    await _publicar(cliente, cabeceras, evento["id"])
    event_id = uuid.UUID(evento["id"])

    await _crear_inscripcion(
        organizacion.id,
        event_id,
        "promovida@example.com",
        status="waitlisted",
        waitlist_promoted_at=AHORA,
        waitlist_promotion_expires_at=AHORA + timedelta(hours=1),
    )
    await _crear_inscripcion(
        organizacion.id,
        event_id,
        "promocion-caducada@example.com",
        status="waitlisted",
        waitlist_promoted_at=AHORA - timedelta(hours=2),
        waitlist_promotion_expires_at=AHORA - timedelta(hours=1),
    )
    await _crear_inscripcion(
        organizacion.id, event_id, "en-lista-sin-promover@example.com", status="waitlisted"
    )

    conteos = await _contar_reservadas(organizacion.id)
    assert conteos["promocion-lista-espera"] == 1


async def test_reserved_count_no_mezcla_eventos_distintos(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    _, cabeceras = await iniciar_sesion(cliente, organizacion)
    evento_a = await _crear_evento(cliente, cabeceras, slug="evento-a")
    await _publicar(cliente, cabeceras, evento_a["id"])
    evento_b = await _crear_evento(
        cliente,
        cabeceras,
        slug="evento-b",
        starts_at=(AHORA + timedelta(days=5)).isoformat(),
        ends_at=(AHORA + timedelta(days=6)).isoformat(),
    )
    await _publicar(cliente, cabeceras, evento_b["id"])

    await _crear_inscripcion(
        organizacion.id, uuid.UUID(evento_a["id"]), "una@example.com", status="confirmed"
    )
    for correo in ("dos@example.com", "tres@example.com"):
        await _crear_inscripcion(
            organizacion.id, uuid.UUID(evento_b["id"]), correo, status="confirmed"
        )

    conteos = await _contar_reservadas(organizacion.id)
    assert conteos["evento-a"] == 1
    assert conteos["evento-b"] == 2


async def test_reserved_count_conserva_el_orden_por_starts_at(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    _, cabeceras = await iniciar_sesion(cliente, organizacion)
    tardio = await _crear_evento(
        cliente,
        cabeceras,
        slug="tardio",
        starts_at=(AHORA + timedelta(days=10)).isoformat(),
        ends_at=(AHORA + timedelta(days=11)).isoformat(),
    )
    await _publicar(cliente, cabeceras, tardio["id"])
    temprano = await _crear_evento(
        cliente,
        cabeceras,
        slug="temprano",
        starts_at=(AHORA + timedelta(days=1)).isoformat(),
        ends_at=(AHORA + timedelta(days=2)).isoformat(),
    )
    await _publicar(cliente, cabeceras, temprano["id"])

    async with SessionMaintenance() as session:
        filas = (
            await session.execute(
                repository.public_events_with_confirmed_count_query(organizacion.id)
            )
        ).all()
    assert [evento.slug for evento, _ in filas] == ["temprano", "tardio"]


async def test_el_detalle_publico_expone_sedes_y_venue_id_de_la_sesion(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    """Tanda 1 (solo backend): el detalle público debe llevar `venues` (con
    `latitude`/`longitude`) y `venue_id` en cada sesión, aunque todavía no haya
    ningún flujo de admin para asignar sedes a sesiones (tanda 2)."""
    from unittest.mock import AsyncMock, patch

    from sqlalchemy import text as sql_text

    _, cabeceras = await iniciar_sesion(cliente, organizacion)
    evento = await _crear_evento(cliente, cabeceras, slug="con-sedes")

    with patch(
        "app.modules.events.geocoding.geocode_address",
        new=AsyncMock(return_value=(39.4699, -0.3763)),
    ):
        sede = (
            await cliente.post(
                f"{EVENTS}/{evento['id']}/venues",
                headers=cabeceras,
                json={"name": "Las Naves", "address": "Valencia"},
            )
        ).json()

    sesion = (
        await cliente.post(
            f"{EVENTS}/{evento['id']}/sessions",
            headers=cabeceras,
            json={
                "session_type": "talk",
                "title": "Charla en Las Naves",
                "starts_at": (AHORA + timedelta(hours=1)).isoformat(),
                "ends_at": (AHORA + timedelta(hours=2)).isoformat(),
            },
        )
    ).json()

    async with SessionMaintenance() as session:
        await session.execute(
            sql_text("UPDATE event_sessions SET venue_id = :venue_id WHERE id = :session_id"),
            {"venue_id": sede["id"], "session_id": sesion["id"]},
        )
        await session.commit()

    await _publicar(cliente, cabeceras, evento["id"])

    detalle = await cliente.get(f"{EVENTOS_DE_ACME}/con-sedes")
    assert detalle.status_code == 200
    cuerpo = detalle.json()
    assert len(cuerpo["venues"]) == 1
    assert cuerpo["venues"][0]["name"] == "Las Naves"
    assert cuerpo["venues"][0]["latitude"] == 39.4699
    assert cuerpo["sessions"][0]["venue_id"] == sede["id"]


async def test_el_detalle_publico_expone_las_plazas_reservadas(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    """La ficha de evento pinta la ocupación (barra de aforo), no solo el aforo
    total: necesita `reserved_count`, con la misma regla que el listado."""
    _, cabeceras = await iniciar_sesion(cliente, organizacion)
    evento = await _crear_evento(cliente, cabeceras, slug="detalle-con-reservas", capacity=10)
    await _publicar(cliente, cabeceras, evento["id"])

    sin_reservas = await cliente.get(f"{EVENTOS_DE_ACME}/detalle-con-reservas")
    assert sin_reservas.json()["reserved_count"] == 0

    await _crear_inscripcion(organizacion.id, uuid.UUID(evento["id"]), "una@example.test")
    await _crear_inscripcion(organizacion.id, uuid.UUID(evento["id"]), "otra@example.test")

    con_reservas = await cliente.get(f"{EVENTOS_DE_ACME}/detalle-con-reservas")
    assert con_reservas.json()["reserved_count"] == 2


async def test_el_listado_publico_tiene_limite_de_peticiones_por_ip(
    cliente: AsyncClient, organizacion: OrganizacionDePrueba
) -> None:
    for _ in range(PUBLICO_POR_IP):
        respuesta = await cliente.get(PUBLIC_EVENTS)
        assert respuesta.status_code == 200

    bloqueada = await cliente.get(PUBLIC_EVENTS)
    assert bloqueada.status_code == 429
