import { HttpClient } from '@angular/common/http';
import { Injectable, computed, inject, signal } from '@angular/core';
import { firstValueFrom } from 'rxjs';

import { ApiError } from '../api/error.interceptor';
import { ApiService } from '../api/api.service';
import { ProfileField } from '../../shared/ui/dynamic-field.model';
import { IdiomaService } from '../i18n/idioma.service';
import { LocaleDeCuenta } from '../i18n/locale-de-cuenta';

export interface UsuarioAutenticado {
  readonly id: string;
  readonly email: string;
  readonly first_name: string | null;
  readonly last_name: string | null;
  readonly is_superadmin: boolean;
  /** Rol aditivo de plataforma (`soporte`): lectura del panel de plataforma
   * sin ser superadmin. Viaja en la respuesta del login (`UserSummary`,
   * migración `0042`) y en `loadCurrentUser()`: el guard del panel decide
   * con él nada más entrar, sin esperar a un `/users/me` extra. */
  readonly platform_role?: string | null;
  /** Ausente en la respuesta del login (`UserSummary`, sin organización
   * resuelta todavía en ese momento); presente en `loadCurrentUser()`
   * (`/users/me`, `CurrentUserResponse`). La organización activa de la
   * sesión — nunca la del host, que ya no determina nada. */
  readonly organization_id?: string;
  /** "Avisarme de eventos similares" — mismo motivo de ausencia que
   * `organization_id`: no viaja en `UserSummary` del login, solo en
   * `CurrentUserResponse`. */
  readonly notify_similar_events?: boolean;
  /** Idioma de la cuenta. Mismo motivo de ausencia que `organization_id`. */
  readonly locale?: LocaleDeCuenta;
  /** Permisos en la organización activa. Mismo motivo de ausencia que
   * `organization_id`: no viaja en el login, solo en `/users/me`. `undefined`
   * significa «todavía no cargados», nunca «sin permisos» (eso es `[]`). */
  readonly permissions?: readonly string[];
  /** Claves de los roles en la organización activa (p. ej. `owner`). */
  readonly roles?: readonly string[];
}

/**
 * Quien el backend deja entrar en el panel de plataforma
 * (`require_platform_staff`): superadmin, o el rol aditivo `soporte`
 * (solo lectura de lo que administra la instalación). El guard de las rutas
 * `/admin`, la visibilidad de los enlaces del nav y el puente entre paneles
 * comparten esta única definición para no divergir del backend.
 */
export function esPersonalDePlataforma(
  usuario: Pick<UsuarioAutenticado, 'is_superadmin' | 'platform_role'> | null,
): boolean {
  return !!usuario && (usuario.is_superadmin || usuario.platform_role === 'soporte');
}

/**
 * Nombre para mostrar. El registro no pide nombre, así que puede no haber ninguno
 * todavía: se recurre al correo antes que a un hueco en blanco.
 */
export function displayName(
  usuario: Pick<UsuarioAutenticado, 'email' | 'first_name' | 'last_name'>,
): string {
  const nombre = [usuario.first_name, usuario.last_name].filter(Boolean).join(' ').trim();
  return nombre || usuario.email;
}

interface RespuestaLogin {
  readonly access_token: string;
  readonly expires_in: number;
  readonly user: UsuarioAutenticado;
}

interface RespuestaRefresh {
  readonly access_token: string;
  readonly expires_in: number;
}

interface RespuestaGenerica {
  readonly message: string;
}

export interface EnlaceSocial {
  readonly kind: string;
  readonly url: string;
}

export interface OrganizacionDeLaPersona {
  readonly organization_id: string;
  readonly slug: string;
  readonly name: string;
  readonly role_name: string | null;
}

export interface MembresiaPublicable {
  readonly organization_member_id: string;
  readonly role_key: string;
  readonly role_name: string;
  /** Ficha de esa membresía: los campos que pide su rol y lo ya guardado. */
  readonly profile_fields?: readonly ProfileField[];
  readonly profile_data?: Record<string, unknown>;
  readonly updated_at?: string | null;
}

export interface EstadoDePerfilPublico {
  readonly profile: {
    readonly active: boolean;
    readonly public_slug: string | null;
    readonly source_organization_member_id: string | null;
  };
  readonly eligible_memberships: readonly MembresiaPublicable[];
}

/**
 * Clave bajo la que la sesión de suplantación sobrevive a una recarga en
 * `sessionStorage`. No es `localStorage`: muere al cerrar la pestaña y solo la
 * ve la pestaña del administrador que empezó la suplantación. El token que
 * guarda caduca solo (15 min, TTL fijado por el backend) y es revocable en
 * servidor (Redis), así que la ventana de exposición es la misma que la de
 * cualquier XSS contra esta pestaña, que ya podría llamar a `/admin/impersonate`.
 */
const CLAVE_SUPLENTACION = 'eventarium.suplantacion';

interface SesionSuplantacion {
  readonly token: string;
  readonly usuarioId: string;
  readonly nombre: string;
}

/** `exp` de un JWT **sin verificar la firma**: solo se usa para desechar una
 * sesión ya caducada antes de restaurarla; la validez real la decide el servidor. */
function expiraEnUnix(token: string): number | null {
  try {
    const payload = token.split('.')[1];
    if (payload === undefined) {
      return null;
    }
    const datos = JSON.parse(atob(payload.replaceAll('-', '+').replaceAll('_', '/'))) as {
      exp?: unknown;
    };
    return typeof datos.exp === 'number' ? datos.exp : null;
  } catch {
    return null;
  }
}

/**
 * Lee la suplantación persistida, descartando lo que esté corrupto o caducado.
 * `sessionStorage` no existe en el servidor (SSR): allí no hay nada que restaurar.
 */
function leerSuplantacion(): SesionSuplantacion | null {
  try {
    if (typeof sessionStorage === 'undefined') {
      return null;
    }
    const crudo = sessionStorage.getItem(CLAVE_SUPLENTACION);
    if (crudo === null) {
      return null;
    }
    const datos = JSON.parse(crudo) as Partial<SesionSuplantacion>;
    if (
      typeof datos.token !== 'string' ||
      typeof datos.usuarioId !== 'string' ||
      typeof datos.nombre !== 'string'
    ) {
      sessionStorage.removeItem(CLAVE_SUPLENTACION);
      return null;
    }
    const exp = expiraEnUnix(datos.token);
    if (exp !== null && exp * 1000 <= Date.now()) {
      // El interceptor no refresca durante una suplantación: restaurar un token
      // caducado dejaría la app clavada en 401 hasta que el administrador saliera.
      sessionStorage.removeItem(CLAVE_SUPLENTACION);
      return null;
    }
    return datos as SesionSuplantacion;
  } catch {
    return null;
  }
}

function guardarSuplantacion(sesion: SesionSuplantacion): void {
  try {
    if (typeof sessionStorage !== 'undefined') {
      sessionStorage.setItem(CLAVE_SUPLENTACION, JSON.stringify(sesion));
    }
  } catch {
    /* modo privado o cuota: la suplantación sigue viva en memoria */
  }
}

function olvidarSuplantacion(): void {
  try {
    if (typeof sessionStorage !== 'undefined') {
      sessionStorage.removeItem(CLAVE_SUPLENTACION);
    }
  } catch {
    /* nada que limpiar si no hay acceso al almacenamiento */
  }
}

/**
 * Sesión del panel de administración.
 *
 * El access token vive **solo en memoria**: guardarlo en `localStorage` lo dejaría al
 * alcance de cualquier XSS y sobreviviría al cierre de la pestaña. El refresh token no
 * lo ve este código en ningún momento: viaja en una cookie `HttpOnly` que gestiona el
 * backend, y por eso todas las peticiones de auth van con `withCredentials`.
 */
@Injectable({ providedIn: 'root' })
export class AuthService {
  private readonly http = inject(HttpClient);
  private readonly api = inject(ApiService);
  private readonly idioma = inject(IdiomaService);

  private readonly token = signal<string | null>(null);
  private readonly usuario = signal<UsuarioAutenticado | null>(null);
  /**
   * Se incrementa cada vez que `clear()` cierra la sesión (logout, o un
   * refresh que confirma que ya no hay nada que renovar). `refresh()` y
   * `switchOrganization()` capturan su valor antes de esperar la respuesta
   * del servidor: si cambió mientras esperaban (p. ej. la persona pulsó
   * «Cerrar sesión» y esa petición resolvió antes), el token que traen ya
   * no es aplicable y no debe resucitar una sesión que se cerró a
   * propósito.
   */
  private generacionSesion = 0;
  /**
   * Si el último `clear()` vino de un `logout()` a propósito, o de la sesión
   * muriendo sola (refresh que confirma que ya no hay nada que renovar).
   * Vive aquí y no como bandera del shell porque es `clear()` quien conoce
   * de verdad el motivo en el momento en que ocurre — una bandera puesta
   * antes de `await this.auth.logout()` puede quedar consumida por una
   * transición de `isAuthenticated()` distinta si la sesión muere por otra
   * vía mientras esa petición sigue en vuelo.
   */
  private readonly ultimoCierreDeliberado = signal(false);
  /**
   * Access token **sin organización**, emitido al verificar el correo (fase 2). Vive
   * aparte del token de sesión normal a propósito: si compartiera `token`,
   * `isAuthenticated()` daría `true` para alguien que todavía no pertenece a ninguna
   * organización, y `authGuard` le dejaría entrar en `/admin` sin que hubiera nada que
   * mostrar ahí.
   */
  private readonly bridge = signal<string | null>(null);

  /**
   * Sesión de impersonación activa: a quién se suplanta y con qué token.
   *
   * El token del administrador **no se toca**: se guarda aparte el de la
   * suplantación, que es el que viaja en las peticiones mientras dura. Así
   * «salir» es simplemente descartar este estado y volver al del admin.
   *
   * Sobrevive a la recarga de página vía `sessionStorage` (ver
   * `CLAVE_SUPLENTACION`): la entrada a la suplantación recarga la aplicación
   * entera para repintarla con la sesión del suplantado, y sin esta
   * persistencia la recarga se la habría cargado. Muere al cerrar la pestaña,
   * al salir de la suplantación y al caducar el token (se descartan los
   * caducados al restaurar).
   */
  private readonly impersonacion = signal<SesionSuplantacion | null>(leerSuplantacion());

  readonly accessToken = this.token.asReadonly();
  readonly currentUser = this.usuario.asReadonly();
  readonly isAuthenticated = computed(() => this.token() !== null);
  readonly bridgeToken = this.bridge.asReadonly();
  /** Si el cierre de sesión que hizo caer `isAuthenticated()` a `false` fue
   * a propósito (`logout()`) o la sesión muriendo sola. */
  readonly cierreFueDeliberado = this.ultimoCierreDeliberado.asReadonly();
  /** Datos de la suplantación en curso, o `null` si no la hay. */
  readonly suplantando = this.impersonacion.asReadonly();

  /**
   * Token que deben usar las peticiones: el de la suplantación si la hay, y si
   * no el de la sesión normal. El interceptor lee `accessToken`, así que este
   * es el punto donde una suplantación toma el relevo.
   */
  readonly tokenEfectivo = computed(() => this.impersonacion()?.token ?? this.token());

  /**
   * Recarga el usuario actual desde la API.
   *
   * `refresh()` solo renueva el access token con la cookie: tras una recarga completa
   * de página, `currentUser()` queda a `null` aunque la sesión siga viva, porque nada
   * ha vuelto a pedir `/users/me`. Las páginas que necesitan datos frescos del usuario
   * (p. ej. `account-page`) llaman a esto explícitamente en vez de asumir el signal.
   */
  async loadCurrentUser(): Promise<UsuarioAutenticado> {
    const token = this.tokenEfectivo();
    const enVuelo = this.cargaDeUsuarioEnVuelo;
    // Solo se comparte la petición lanzada con el mismo token: una de antes de
    // cambiar de organización traería los permisos de la otra.
    if (enVuelo !== null && enVuelo.token === token) {
      return enVuelo.promesa;
    }
    const generacionAlEmpezar = this.generacionSesion;
    const promesa = (async () => {
      try {
        const respuesta = await firstValueFrom(
          this.http.get<UsuarioAutenticado>(this.api.url('/users/me')),
        );
        // La sesión pudo cerrarse mientras tanto: no se resucita su usuario.
        if (this.generacionSesion === generacionAlEmpezar && this.tokenEfectivo() === token) {
          this.usuario.set(respuesta);
          // Los paneles siguen el idioma de la cuenta: si no coincide, recarga una vez.
          this.idioma.sincronizarConCuenta(respuesta.locale);
        }
        return respuesta;
      } finally {
        if (this.cargaDeUsuarioEnVuelo?.token === token) {
          this.cargaDeUsuarioEnVuelo = null;
        }
      }
    })();
    this.cargaDeUsuarioEnVuelo = { token, promesa };
    return promesa;
  }

  /** `/users/me` en vuelo, compartido entre quienes lo piden a la vez con el
   * mismo token (los guards de las rutas del panel y el propio panel). */
  private cargaDeUsuarioEnVuelo: {
    readonly token: string | null;
    readonly promesa: Promise<UsuarioAutenticado>;
  } | null = null;

  /** Permisos en la organización activa; `null` mientras no se han cargado. */
  readonly permisos = computed<readonly string[] | null>(() => this.usuario()?.permissions ?? null);

  /** Roles en la organización activa; `null` mientras no se han cargado. */
  readonly roles = computed<readonly string[] | null>(() => this.usuario()?.roles ?? null);

  /**
   * El usuario con sus permisos ya cargados. Tras el login, `currentUser()` es
   * el resumen de la respuesta, sin permisos: decidir con él trataría a
   * cualquiera como si no pudiera nada. Si faltan, se piden (una vez).
   */
  async asegurarUsuarioCompleto(): Promise<UsuarioAutenticado> {
    const actual = this.usuario();
    if (actual?.permissions !== undefined) {
      return actual;
    }
    return this.loadCurrentUser();
  }

  /** Vuelve a pedir el usuario cuando cambia la organización activa: los
   * permisos son otros. */
  private async recargarUsuario(): Promise<void> {
    this.usuario.update((actual) =>
      actual ? { ...actual, permissions: undefined, roles: undefined } : actual,
    );
    try {
      await this.loadCurrentUser();
    } catch {
      // Sin permisos cargados, el guard volverá a pedirlos al navegar.
    }
  }

  async login(email: string, password: string): Promise<void> {
    const respuesta = await firstValueFrom(
      this.http.post<RespuestaLogin>(
        this.api.url('/auth/login'),
        { email, password },
        { withCredentials: true },
      ),
    );
    this.token.set(respuesta.access_token);
    this.usuario.set(respuesta.user);
  }

  /**
   * Refresh en vuelo, compartido por todos los que a la vez quieren renovar
   * (guards, interceptor de 401, menú de la cabecera pública tras una recarga).
   *
   * El backend **rota** el refresh token en cada `/auth/refresh` y revoca toda la
   * familia si detecta que un token ya rotado se reutiliza. Dos refresh en
   * paralelo no serían "dos intentos", serían exactamente esa reutilización:
   * el segundo llegaría con la cookie que el primer refresh acaba de reemplazar
   * y tumbaría la sesión de una persona que solo había recargado la página.
   * Deduplicar por aquí lo hace imposible por construcción.
   */
  private refreshEnVuelo: Promise<boolean> | null = null;

  /** Renueva el access token con la cookie. Devuelve `false` si ya no hay sesión. */
  async refresh(): Promise<boolean> {
    if (this.refreshEnVuelo !== null) {
      return this.refreshEnVuelo;
    }
    const generacionAlEmpezar = this.generacionSesion;
    const renovacion = (async () => {
      try {
        const respuesta = await firstValueFrom(
          this.http.post<RespuestaRefresh>(this.api.url('/auth/refresh'), null, {
            withCredentials: true,
          }),
        );
        // La sesión pudo cerrarse (logout, u otro refresh que sí falló) mientras
        // esta petición estaba en vuelo. Aplicar ahora este token resucitaría
        // una sesión que se cerró a propósito.
        if (this.generacionSesion !== generacionAlEmpezar) {
          return false;
        }
        this.token.set(respuesta.access_token);
        return true;
      } catch (error) {
        // Solo se limpia la sesión cuando el SERVIDOR ha dicho de verdad que
        // ya no hay nada que renovar (401/403 — cookie de refresco caducada o
        // revocada). Un fallo de red, un 5xx durante un despliegue o un
        // timeout no significan "sesión muerta", significan "no se ha podido
        // comprobar" — limpiarla en esos casos expulsaría del panel a mitad
        // de un formulario sin guardar por un problema pasajero (hallazgo de
        // code-review). El resto de este método ya se comporta bien sin
        // limpiar: se queda con el token viejo, que seguirá fallando hasta
        // que un refresh posterior (transitorio ya resuelto, o el usuario
        // reintentando) tenga éxito.
        //
        // El error que llega aquí ya pasó por `errorInterceptor`, que lo
        // convierte siempre en `ApiError` antes de que este `catch` lo vea
        // (`errorInterceptor` está registrado antes que `authInterceptor` en
        // `app.config.ts`, así que es el último en tocar la respuesta). Un
        // `HttpErrorResponse` aquí nunca llegaría a cumplirse.
        if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
          this.clear();
        }
        return false;
      } finally {
        this.refreshEnVuelo = null;
      }
    })();
    this.refreshEnVuelo = renovacion;
    return renovacion;
  }

  async register(
    email: string,
    password: string,
    turnstileToken: string,
    locale: LocaleDeCuenta,
  ): Promise<void> {
    await firstValueFrom(
      this.http.post<RespuestaGenerica>(this.api.url('/auth/register'), {
        email,
        password,
        turnstile_token: turnstileToken,
        locale,
      }),
    );
  }

  async verifyEmail(token: string): Promise<void> {
    const respuesta = await firstValueFrom(
      this.http.get<RespuestaGenerica & { access_token: string }>(
        this.api.url('/auth/verify-email'),
        { params: { token } },
      ),
    );
    this.bridge.set(respuesta.access_token);
  }

  /**
   * Crea la organización con el token puente de `verifyEmail` cuando existe (alta
   * justo tras verificar el correo, sin sesión normal todavía); si no, con la sesión
   * normal ya iniciada — el backend acepta cualquiera de los dos
   * (`VerifiedUserDep` solo exige un token válido con el correo verificado, no un
   * tipo de token concreto), así que una cuenta que ya tiene una organización puede
   * dar de alta otra sin volver a verificar nada. La cabecera se fija a mano porque
   * el interceptor solo añade automáticamente el token de sesión normal, que en el
   * primer caso (justo tras verificar) todavía vale `null`.
   */
  /**
   * Crea la organización y activa la sesión completa que devuelve la propia
   * respuesta — quien llama puede venir de verificar su correo, sin ninguna
   * sesión normal todavía (fase 4 del plan de organización sin dominio: sin
   * dominio propio, no hay a qué host redirigir).
   */
  async createOrganization(datos: {
    name: string;
    slug: string;
    firstName: string;
    lastName: string;
    turnstileToken: string;
  }): Promise<{ id: string; slug: string; host: string }> {
    const token = this.bridge() ?? this.tokenEfectivo();
    if (!token) {
      throw new Error('No hay una sesión activa.');
    }
    const respuesta = await firstValueFrom(
      this.http.post<{
        id: string;
        slug: string;
        host: string;
        access_token: string;
        expires_in: number;
      }>(
        this.api.url('/organizations'),
        {
          name: datos.name,
          slug: datos.slug,
          first_name: datos.firstName,
          last_name: datos.lastName,
          turnstile_token: datos.turnstileToken,
        },
        { headers: { Authorization: `Bearer ${token}` }, withCredentials: true },
      ),
    );
    this.token.set(respuesta.access_token);
    this.bridge.set(null);
    return respuesta;
  }

  async checkSlug(slug: string): Promise<boolean> {
    const respuesta = await firstValueFrom(
      this.http.get<{ available: boolean }>(this.api.url('/organizations/check-slug'), {
        params: { slug },
      }),
    );
    return respuesta.available;
  }

  async resendVerification(email: string, turnstileToken: string): Promise<void> {
    await firstValueFrom(
      this.http.post<RespuestaGenerica>(this.api.url('/auth/resend-verification'), {
        email,
        turnstile_token: turnstileToken,
      }),
    );
  }

  async forgotPassword(email: string, turnstileToken: string): Promise<void> {
    await firstValueFrom(
      this.http.post<RespuestaGenerica>(this.api.url('/auth/forgot-password'), {
        email,
        turnstile_token: turnstileToken,
      }),
    );
  }

  async resetPassword(token: string, newPassword: string): Promise<void> {
    await firstValueFrom(
      this.http.post<RespuestaGenerica>(this.api.url('/auth/reset-password'), {
        token,
        new_password: newPassword,
      }),
    );
  }

  /** Nombre y locale. El correo tiene su propio flujo (`changeEmail`). */
  async updateMe(datos: {
    firstName?: string;
    lastName?: string;
    locale?: LocaleDeCuenta;
    notifySimilarEvents?: boolean;
  }): Promise<void> {
    const respuesta = await firstValueFrom(
      this.http.patch<UsuarioAutenticado>(this.api.url('/users/me'), {
        ...(datos.firstName !== undefined ? { first_name: datos.firstName } : {}),
        ...(datos.lastName !== undefined ? { last_name: datos.lastName } : {}),
        ...(datos.locale !== undefined ? { locale: datos.locale } : {}),
        ...(datos.notifySimilarEvents !== undefined
          ? { notify_similar_events: datos.notifySimilarEvents }
          : {}),
      }),
    );
    this.usuario.set(respuesta);
    if (datos.locale !== undefined) {
      this.idioma.sincronizarConCuenta(respuesta.locale);
    }
  }

  /** Exige la contraseña actual. El cambio no se aplica hasta confirmarlo por correo. */
  async changeEmail(newEmail: string, password: string): Promise<void> {
    await firstValueFrom(
      this.http.post(this.api.url('/users/me/change-email'), {
        new_email: newEmail,
        password,
      }),
    );
  }

  /** Sin sesión necesaria: el token prueba la propiedad del correo nuevo. */
  async confirmChangeEmail(token: string): Promise<void> {
    await firstValueFrom(this.http.post(this.api.url('/users/me/change-email/confirm'), { token }));
  }

  async changePassword(currentPassword: string, newPassword: string): Promise<void> {
    await firstValueFrom(
      this.http.post(this.api.url('/users/me/change-password'), {
        current_password: currentPassword,
        new_password: newPassword,
      }),
    );
  }

  async listSocialLinks(): Promise<EnlaceSocial[]> {
    return firstValueFrom(this.http.get<EnlaceSocial[]>(this.api.url('/users/me/social-links')));
  }

  async upsertSocialLink(kind: string, url: string): Promise<EnlaceSocial> {
    return firstValueFrom(
      this.http.put<EnlaceSocial>(this.api.url(`/users/me/social-links/${kind}`), { url }),
    );
  }

  async deleteSocialLink(kind: string): Promise<void> {
    await firstValueFrom(this.http.delete(this.api.url(`/users/me/social-links/${kind}`)));
  }

  async getPublicProfile(): Promise<EstadoDePerfilPublico> {
    return firstValueFrom(
      this.http.get<EstadoDePerfilPublico>(this.api.url('/users/me/public-profile')),
    );
  }

  /** `publicSlug: null` desactiva el perfil. Activarlo exige la membresía de origen. */
  async updatePublicProfile(
    publicSlug: string | null,
    sourceOrganizationMemberId?: string,
  ): Promise<EstadoDePerfilPublico> {
    return firstValueFrom(
      this.http.patch<EstadoDePerfilPublico>(this.api.url('/users/me/public-profile'), {
        public_slug: publicSlug,
        ...(sourceOrganizationMemberId
          ? { source_organization_member_id: sourceOrganizationMemberId }
          : {}),
      }),
    );
  }

  async checkPublicSlug(slug: string): Promise<boolean> {
    const respuesta = await firstValueFrom(
      this.http.get<{ available: boolean }>(this.api.url('/users/me/public-profile/check-slug'), {
        params: { slug },
      }),
    );
    return respuesta.available;
  }

  async listMyOrganizations(): Promise<OrganizacionDeLaPersona[]> {
    return firstValueFrom(
      this.http.get<OrganizacionDeLaPersona[]>(this.api.url('/users/me/organizations')),
    );
  }

  /**
   * Cambia la organización activa sin volver a loguearse.
   *
   * `withCredentials: true` porque el backend necesita la cookie de refresco
   * (rota el refresh token igual que un `/auth/refresh` normal, con la
   * organización de destino) — no basta con el access token de la sesión.
   * Sin dominio por organización, esto sustituye por completo al antiguo
   * enlace a `https://{host}/dashboard`.
   */
  async switchOrganization(organizationId: string): Promise<void> {
    const generacionAlEmpezar = this.generacionSesion;
    const respuesta = await firstValueFrom(
      this.http.post<RespuestaRefresh>(
        this.api.url('/auth/switch-organization'),
        { organization_id: organizationId },
        { withCredentials: true },
      ),
    );
    if (this.generacionSesion !== generacionAlEmpezar) {
      return;
    }
    this.token.set(respuesta.access_token);
    await this.recargarUsuario();
  }

  async logout(): Promise<void> {
    try {
      await firstValueFrom(
        this.http.post(this.api.url('/auth/logout'), null, { withCredentials: true }),
      );
    } finally {
      this.clear(true);
    }
  }

  /**
   * Abre una sesión de impersonación sobre otro usuario (solo lectura).
   *
   * Exige la contraseña del propio administrador y un motivo, y la organización
   * en la que se suplanta: el usuario puede pertenecer a varias y el token fija
   * una, así que hay que decir cuál. El token del administrador se conserva
   * intacto para poder salir.
   */
  async impersonar(datos: {
    userId: string;
    organizationId: string;
    reason: string;
    password: string;
    nombreVisible: string;
  }): Promise<void> {
    const respuesta = await firstValueFrom(
      this.http.post<{ access_token: string }>(this.api.url('/admin/impersonate'), {
        user_id: datos.userId,
        organization_id: datos.organizationId,
        reason: datos.reason,
        password: datos.password,
      }),
    );
    this.impersonacion.set({
      token: respuesta.access_token,
      usuarioId: datos.userId,
      nombre: datos.nombreVisible,
    });
    guardarSuplantacion({
      token: respuesta.access_token,
      usuarioId: datos.userId,
      nombre: datos.nombreVisible,
    });
  }

  /**
   * Sale de la suplantación.
   *
   * El `POST` de salida se hace **con el token de suplantación** (que es lo que
   * el interceptor pone ahora en la cabecera), y es lo que revoca la sesión en
   * el servidor. Después se descarta el estado local: el administrador vuelve a
   * su propia sesión, que nunca se había tocado.
   */
  async salirDeImpersonacion(): Promise<void> {
    if (this.impersonacion() === null) {
      return;
    }
    try {
      await firstValueFrom(this.http.post(this.api.url('/admin/impersonate/stop'), null));
    } finally {
      this.impersonacion.set(null);
      olvidarSuplantacion();
    }
  }

  /** @param deliberado si el cierre viene de `logout()` (a propósito) o de una sesión que muere sola. */
  clear(deliberado = false): void {
    this.cargaDeUsuarioEnVuelo = null;
    this.generacionSesion++;
    this.ultimoCierreDeliberado.set(deliberado);
    this.token.set(null);
    this.usuario.set(null);
    this.bridge.set(null);
    this.impersonacion.set(null);
    olvidarSuplantacion();
  }
}
