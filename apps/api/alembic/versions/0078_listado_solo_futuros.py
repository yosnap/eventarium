"""El listado público global solo muestra eventos futuros

El directorio y la portada (`GET /public/events`, vía
`app_list_public_event_organizations`) listaban también los eventos ya
terminados: en producción aparecían actividades finalizadas hace meses. El
listado de una organización ya distinguía próximos/pasados (`?when=`), pero el
global no tenía filtro de fecha.

La función pasa a exigir `ends_at >= now()` (y el filtro de eliminados que
`0060` dejaba en `{filtro}`), de modo que una organización cuyos eventos ya
pasaron ni siquiera aparece en el recorrido. El detalle de un evento pasado
sigue resolviendo (`app_resolve_public_event` no cambia): los enlaces ya
compartidos o los correos de confirmación no se rompen.

Revision ID: 0078_listado_solo_futuros
Revises: 0077_ia_plataforma
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0078_listado_solo_futuros"
down_revision: str | None = "0077_ia_plataforma"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
CREATE OR REPLACE FUNCTION app_list_public_event_organizations()
RETURNS TABLE (organization_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT DISTINCT e.organization_id
  FROM events e
  JOIN organizations o ON o.id = e.organization_id
  WHERE e.status = 'published'
    AND e.visibility = 'public'
    AND e.deleted_at IS NULL
    AND e.ends_at >= now()
    AND o.is_active
$$
"""
    )


def downgrade() -> None:
    # Vuelve a la definición de `0060`: sin filtro de fecha ni de eliminados.
    op.execute(
        """
CREATE OR REPLACE FUNCTION app_list_public_event_organizations()
RETURNS TABLE (organization_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT DISTINCT e.organization_id
  FROM events e
  JOIN organizations o ON o.id = e.organization_id
  WHERE e.status = 'published'
    AND e.visibility = 'public'
    AND o.is_active
    AND e.deleted_at IS NULL
$$
"""
    )
